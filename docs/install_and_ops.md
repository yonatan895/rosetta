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

On a first install give it `CORPUS_PVC`: its smoke stage always searches, and until
the first publish `/v1/search` answers `503 representation_unavailable`, so a run
without ingest fails at smoke (`search request failed`).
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
  (`200`, `"representation": "empty"`). `airgap:smoke` fails until the
  first publish and belongs after `airgap:ingest`.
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
acceptance (a published generation whose search finds no hits reports tracing `SKIPPED (nothing ingested — no request traced yet)`, so trace arrival is not verified; before the first publish the search is refused and smoke fails). With no manual env, smoke queries `http://openobserve:5080` and reads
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

With it on, the agent keeps every finalized answer as a quality record, and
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
z/OS, Splunk or GitLab, and turns that failed, are never in the comparison, kept or not. The report is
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

To fill the corpus claim from the bastion, go through a pod that mounts it. The agent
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
With `INGEST_DENSE_REUSE=reuse` the sample check at the start gives up after 5 minutes too, and the build
then embeds every passage again: look at the first `"action":"dense_reuse"` line (`"result":"fresh"`)
before you leave a long rebuild alone.

<a id="adding-documents"></a>
#### 4.5.1 Adding documents to the corpus

Ingest reads PDFs and, beside them, UTF-8 text documents: Markdown (`.md`)
and, when switched on, plain text (`.txt`) (`ingest/walk.py`,
[ingest §1](ingest.md#1-discovery-and-vendor-inference-walkpy)). A text
document is placed in the corpus as it is ("Text documents" below). Other
sources become PDFs first, outside ingest:

| Source | Converter | Doc id | Title | Heading path |
|---|---|---|---|---|
| Member library: macros, samples, procedures, shop JCL/REXX/HLASM/C | `python -m rosetta.tools.text_to_pdf library` | `--name` | `--title` | member name |
| Markdown guide (`HOUSE-AI-DRAFT-*.md`) | `python -m rosetta.tools.text_to_pdf markdown` | file stem | the H1 | H2, H2 > H3 |
| Word document (`.docx`, `.doc`) | `scripts/corpus/docx_to_pdf.ps1`, on Windows with Word | file stem | the Title property | Heading 1-3 |
| Word procedure document (`.docx`), migrated once to Markdown | `python -m rosetta.tools.docx_unify`, then the Markdown converter (printable Latin-1 only; otherwise the `.md` goes in as a text document) | `--doc-id` | the TITLE line | H2, H2 > H3 |
| Markdown or plain text, UTF-8, any script | none: the file is the document | file stem | the first `#` heading, else the doc id | `##`, `## > ###`; plain text: the doc id |

The Markdown converter stays for corpora that hold its PDFs. It takes Latin-1
text only; a document in another script, or a new Markdown document, goes in
as text. Documents converted earlier are not moved over.

Rules for the three converted sources:

- **The file name is the doc id.** Citations start with it. Use letters and
  digits joined by `-`, `_` or `.`, with at least two parts and no IBM form
  number, e.g. `SITE-MACLIB-SYSA-20261117`. A new export or version gets a new
  name. Ingest treats changed bytes under the same name as a new revision of
  the same document. One exception: if an IBM form number (`SA23-1385-07`)
  appears anywhere in a PDF's first four pages, ingest takes that number as
  the doc id instead of the file name, and the document is filed as that IBM
  manual. The converter's cover pages prevent this. For Word documents, run
  the check below and move such references past page 4.
- **The title has no comma and no page mark** (`p.`, `pp.`). The comma
  separates citation fields. The converter refuses such a title, and the Word
  script warns. A Word document needs its Title property set (File > Info >
  Properties). Without it, ingest takes the first line of page 1 as the title.
- **Headings make the citation path.** Word documents need the built-in
  Heading 1-3 styles. Ingest files a page under the bookmarks that start on
  it, so text continued from the previous page goes under the page's first
  heading. A repeated heading title such as "Examples" does not split its
  page. Turn on "Page break before" for Heading 1 and Heading 2 where exact
  sections matter. Headings that ingest skips by name (Notices, Index,
  Copyright, an early Contents) lose their own section. The Markdown
  converter refuses them, and library members with such names are
  bookmarked as `<NAME> (member)`.
- **Corpus layout:** `<corpus root>/<vendor>/<product>/<version>/<name>.pdf`,
  exactly four levels. For example: `site/macros/<sysname>/` for member
  libraries, `house/guidance/<date>/` for Markdown guides and `site/docs/<year>/`
  for Word documents. Product and version come from the folders. In any other
  depth they are read from the text and can change with it. Keep the vendor
  markers `ibm`, `bmc`, `ca-`, `broadcom`, `precisely` and `red-hat` out of
  folder and file names below the root: they set the vendor label.
- <a id="approved-scripts"></a>**Approved scripts** (proposed 2026-12-25): a tool makes one document for each script from its member. It says
  `ready` only when the product reads the script back whole, and never changes code. It leaves out blanks at line ends and sequence numbers in
  columns 73 to 80, and writes a comment line where the index would lose an empty one.
  1. Put the approved members into one folder, as text ("1. Export" below).
  2. Run the tool. It writes into this folder only. Where the checkout's Python packages are:
     `python3 -m rosetta.tools.approved_scripts "$MEMBERS"`. In the agent pod:

     ```bash
     tar -C "$MEMBERS" -cf - . | oc -n "$NAMESPACE" exec -i deploy/rag-agent -- \
       python3 -m rosetta.tools.approved_scripts - | tar -C "$MEMBERS" -xf -
     ```

  3. Give each script a title (the words of a request for it) and a purpose (the same in other words) in `approved-scripts.txt` in the folder.
  4. Run the tool again and do what its lines say, until every member is `ready`.
  5. Copy `ready/site` into the corpus root and run an ordinary ingest ("3. Place and ingest" below). Keep the folder for later changes.
- **Licensing:** site library contents (MACLIB, MODGEN, SAMPLIB, PROCLIB) are
  licensed with the site's z/OS, and internal documents and shop code belong to
  the site. Convert, store and ingest them inside the gap only. They never go
  into git, an issue, a release or a kit, and neither do the generated PDFs.

**Access labels** (optional, all documents). A file `access-labels.conf` in the corpus root gives the
documents of a folder a label ([rules](ingest.md#access-labels)):

```text
# label, then its folders, relative to this file
[label-one]
vendor-a/product-b
vendor-c
```

- **A label protects nothing yet.** Every user of the site still finds and reads every document in the
  index. Keep a document that not everyone may read out of the corpus.
- Without the file every document has the label `everyone`, and ingest is otherwise as before.
- Check the file with a dry run: its `access_labels` log line counts the documents of each label, 0
  included.
- When you move documents, correct the file too: ingest refuses a listed folder that is missing or holds
  no document. Remove the line of a folder whose last document you retire.
- To change a label, edit the file and run an ordinary ingest. It copies the serving generation, sets the
  labels, embeds nothing and switches; the vector store needs room for one more generation. When the log
  says `"result": "outdated"`, run the ordinary ingest once more.
- Do not delete the file to remove labels: ingest then refuses. Empty it.

**1. Export.** Download a library's members as text into one folder per
library: FTP in ASCII mode, IND$FILE or the site's usual transfer. One file
per member, named after the member (`IEFBR14` or `iefbr14.txt`). The converter
never contacts z/OS and opens no network connection.

**2. Convert.** Run it where the checkout and its Python packages are, for
example in the dev workspace pod (`PYTHONPATH=<checkout>/src python3 -m ...`)
or in a project venv inside the gap. The bastion's host `python3` has no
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

Library options:

- `--columns N` sets the record length; the default is 80. A longer line is refused.
- `--shop-names` bookmarks file names as they are, instead of validating
  them as PDS member names (1-8 of `A-Z 0-9 @ # $`, not starting with a digit).
- `--encoding` sets the input encoding; the default is UTF-8.
- `--creation-date YYYY-MM-DD` stamps a fixed date. Otherwise the PDF carries
  no date, and the same input always gives the same sha256.

Tabs are expanded to 8 columns, trailing blanks and leading or trailing blank
records are dropped. In Markdown:

- typographic quotes, dashes, ellipses and arrows become ASCII;
- fenced code, indented code and tables are kept verbatim;
- H4 and deeper headings become bold lines;
- thematic breaks (`---`) are dropped.

The converter refuses underlined (setext) headings, and also:

- characters outside printable Latin-1, which the PDF base fonts cannot carry;
- inputs over the size caps (8 MiB per member, 256 MiB per library, 20,000
  members, 50,000 pages);
- symlinks and subfolders in the member folder;
- an existing output with different bytes, unless `--replace` is given;
- lines that look like literal credentials (`PASSWORD=...`), naming only member
  and line. Remove those lines, or review them and pass `--allow-secret-like`.

Before the PDF is moved into place, the converter runs ingest's own parse and
chunk steps on it. It refuses unless the doc id, title, outline, each page's
text and each chunk's heading are as planned. The first four pages are a cover
that carries only the header, so ingest's first-pages form-number scan cannot
take a number from a comment as the doc id. Every page repeats a four-line
header and footer, which ingest removes as page chrome, so no source line
(`MACRO`, `MEND`, a numeric record) sits at a page edge where it would be
removed. A member starts a new page, and the page grows with it (up to 1,000
lines), so its citation reads `<doc id> <title>, <member>, p. PDF n`. Columns
are kept in chunk text with one exception: ingest strips the leading blanks
of the first line of each paragraph. That affects a member's first line, any
line after a blank record, and the first line of a continuation page. A
member longer than 1,000 lines is split, where possible, before a column-1
line (a label or comment) so that its continuation pages lose nothing.

**Word documents** (`docx_to_pdf.ps1`, PowerShell 5.1 on Windows with Word):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\corpus\docx_to_pdf.ps1 `
  -SourceDir D:\docs\word -OutDir D:\docs\pdf
```

It opens each document read-only and exports it with heading bookmarks,
structure tags and the document properties, which carry the Title. It warns
about:

- a missing Heading 1-3 style;
- an empty Title or one with a comma or page mark;
- a file stem that is not a usable doc id;
- an IBM form number in the text;
- a `.doc` and `.docx` with the same stem, which it skips.

It never overwrites a PDF without `-Force`. Exit codes: 1 when a file failed
or was skipped, 3 when Word is not available.

The warnings are early hints. Before placing Word PDFs in the corpus, check
them with ingest's own parser:

```bash
python3 -m rosetta.tools.text_to_pdf check /work/docs/pdf/*.pdf
```

The check prints one line per file with the doc id and bookmark count. It
exits 2 if any file has a problem: a doc id other than the file stem, a title
with a comma, a page mark or a form number, or an unusable file name. These
are reported as notices: missing bookmarks, headings that ingest skips by
name, and headings with a page mark or form number, which the citation drops.
Commas and typographic characters in headings are fine.

**Word procedure documents, migrated once** (`docx_unify`; standard library
only, local files only, no Word, no network, no model). The unified Markdown
becomes the source people edit in the site GitLab; Word stops being the source.
Per document:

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

**Files, modes and order.** extract and propose write the operator's working
files, `NAME.lines.json` and `NAME.roles.txt`: they hold the document's
text, are never corpus input, and are created owner-only (0600). render
writes `DOC-ID.md` and `DOC-ID.report.json` as any new file is created,
0666 less the umask, as the text-to-PDF converter writes its PDFs: 0644
under the usual umask 022, so the ingest Job, which runs as another user,
reads the document, and the book check reads the report beside it. Under a
umask such as 077 they are owner-only as well and ingest reports the
document unreadable and publishes nothing: convert under umask 022, or
`chmod a+r` both. Rendering again with the same content changes no byte and
gives a document and report that an earlier version wrote owner-only this
mode; a render that finds them so leaves them untouched. Each file is
written under a hidden temporary name beside it (random letters at the end,
never `.md` or `.txt`) and renamed over it, so no reader sees half a file. The order per batch: extract, propose, correct the
roles, render and check every document in `$D`; then run the
[site book check](#site-book-check) on `$D` (it skips the roles files);
then copy each `DOC-ID.md` with its `DOC-ID.report.json`, and nothing else,
to `<corpus root>/site/docs/<year>/` (ingest skips the `.json`). A roles
file in the corpus is read as a plain text document by a run that takes
`.txt` files. The book check's listing holds titles, owners and versions
for the operator alone and is written owner-only.

1. **extract** reads every text-bearing part into numbered lines with the
   author's signals: body, lists with the labels Word prints, tables, text
   boxes, content controls, footnotes and endnotes, running heads and feet,
   document properties. Pending tracked changes are carried as accepted and
   counted. Its **census** is the tool's own invariant: every text element
   and every picture of every XML part of the package (`docProps/` and
   `customXml/` aside) is either carried into the lines or counted under one
   named reason, and the two sums equal the package's total. A difference is
   a failed check that names element kinds and counts, never text.
   - *Carried:* paragraphs and runs, hyperlinks, field results, tracked
     insertions; the words before and after a field mark in the same
     paragraph (no paragraph is dropped whole for a mark: a heading that
     starts with a table of contents' end mark keeps its words); what a
     button field shows (`MACROBUTTON`, `GOTOBUTTON`: the instruction after
     its first argument); the result of an `ADDIN` field (where reference
     managers keep citations and bibliographies: Word shows it); a form
     field's shown value (a text field's result, or its default text when the
     result is empty, a drop-down list's chosen entry, a check box as
     `[check box: checked]` or `[check box: not checked]`); tables with rows and cells inside content controls or custom
     XML at any level; content controls and custom XML at block, row, cell
     and run level; every text box of a drawing or group (DrawingML or VML)
     in the order the file holds them, after the paragraph that anchors them;
     the chosen branch of alternate content; footnotes and endnotes after the
     line that refers to them; running heads and feet (the parts the document
     references); every picture, as one image marker (a group of a picture and
     a callout gives one marker and the callout's text).
   - *Counted, not carried:* deleted and moved-from tracked text, field codes
     (and anything inside another field's instruction), a table of contents'
     cached lines, the result of a field Word does not show (`XE`, `TC`,
     `SET` and the others in the table), a text form field's default when
     it has a result, the list entries not chosen, a content control's list items, date and check
     box state (its content is what it shows), the fallback copy of alternate content,
     hidden text (direct, or from a character, paragraph or table style through
     its basedOn chain; `w:vanish` toggles across style levels as ECMA-376
     17.7.3 says), comments, content-control placeholder text, page-number and
     repeated running-head fields, unreferenced notes, the glossary (building
     blocks), the SmartArt drawing copy and definitions, a leftover Title
     property.
   - *Counted and flagged for a person* (`needs_person`, reason
     `text_not_carried`): SmartArt text, imported chunks (`altChunk`), chart
     text, equations, WordArt, an element the reader does not know, a part
     nothing references, the instruction of a field that never ends (such
     a field is no field, ECMA-376 17.16.18, so what follows it is carried as
     text), a field kind not in the table (`unknown_field_text`; `DATA`, which
     17.16.5 does not define, is one), and what a
     field shows that the file does not hold or the tool cannot place
     (`field_shown_not_carried`: `AUTONUM`, `LISTNUM`, `EQ`, `SYMBOL` and
     the others the table names computed; a button whose instruction holds a
     quote, a backslash or a nested field, spans paragraphs or has a result; a
     drop-down list whose index names no entry).
   The census reason of any text inside a field comes from one table of field
   kinds (`FIELD_KINDS` in `extract.py`): result shown, table of contents,
   instruction shown, form, computed by Word, not shown; the census also
   counts values held in attributes (a simple field's instruction, form field
   defaults, entries and check boxes, content-control list items, dates and
   check boxes). Their order in the body is not well defined, so the tool does not
     place them; a person who adds their words by hand after the check sees
     them as extra words, reviewed in the merge request.
   **Numbers.** A list label is printed only when the tool can prove from
   ECMA-376 (17.9, 17.18.59) and Microsoft's implementation notes what Word
   prints. The numbering definition is resolved through list styles
   (`numStyleLink`, `styleLink`), level overrides and start overrides; an
   omitted format is decimal and an omitted start is 0; every numbered
   paragraph Word numbers advances the count, an empty one too (counted as
   `empty_numbered_items` and flagged, because the Markdown skips its number).
   Counts belong to the abstract definition, shared by every list instance
   that uses it. A start override, on any level, restarts that level and the
   deeper ones at the instance's first paragraph and is the level's start
   when it first starts for that instance. A whole level override replaces
   the level's format, text and `isLgl`; Word ignores its start and restart
   rule (MS-OI29500 2.1.292 b, 2.1.282 b), so a different value there, or a
   count mixing it with another instance, is flagged. A level restarts when
   any higher level is used, or as `lvlRestart` names (17.9.10 with MS-OI29500
   2.1.282 c, d; 0 never); a rule naming a level not higher is flagged.
   Two readings are conservative, awaiting a check in Word, and flag rather
   than print:
   - *A restart under a start override*
     (`restart_under_start_override`): when a level restarts for an instance
     after that instance first started it, the first edition (2.9.28)
     restarts at the override and the fifth (17.9.26 with 17.9.10 and
     17.9.25) at the level's own start. Where the two values differ, the
     restarted items and every item that prints that level's number after
     them are flagged, until the level starts again where they agree.
   - *A list in more than one story* (`list_in_several_stories`): 17.9
     does not say how one count runs across the main text, a header or
     footer part, the footnotes, the endnotes, the comments and each text
     box. Every item of a numbering definition used in more than one of
     them is flagged and prints no number (a bullet stays a bullet).

   | Format | Printed for | Example |
   |---|---|---|
   | `decimal` | 0 and up | 0, 1, 12 |
   | `decimalZero` | 1 and up | 01, 09, 10 |
   | `lowerLetter`, `upperLetter` | 1 to 780 | a, z, aa, zz, aaa |
   | `lowerRoman`, `upperRoman` | 1 to 3999 | iv, xl, mcmxciv |
   | `hebrew1` | 1 to 11, 15, 16, the round tens, the round hundreds to 400, and 123 | א, יא, טו, טז, כ, ק, קכג |
   | `hebrew2` | 1 to 22, and 123 | U+200F then one letter (Word adds the mark) |
   | `bullet` | always | `-` |
   | `none` | always | nothing (not a list item) |
   | a level with `isLgl` | every number of its text in decimal | 1.1 |

   Any other format or value (the other `hebrew1` values, which combine
   letters in an order the standard does not settle: its fifth-edition
   enumeration example writes 17-19 and 21 with the ones letter first,
   against its steps, ECMA-376 17.18.59; 11 is printed because the first
   edition's example writes it, 123 because the field-switch example of
   17.16.4.3 does; the other `hebrew2` values;
   an unsettled override or restart rule as above; the two conservative
   readings above; a level or definition that does not resolve)
   is carried as a `-` list item with no number of the tool's own and counted
   in `unrendered_numbering` by format name or reason; the document needs a
   person.

2. **propose** writes the roles file, one line per source line:
   `number key ROLE explicit|inferred rule | preview`. Roles: `TITLE SECTION
   PROC PRE_LABEL STEP_LABEL PRE WARN STEP SUB TEXT`, and for tables `T_STEPS
   T_LAYOUT T_DATA T_BOX`. Header, footer, property and note lines take
   `TEXT` or `TITLE`.
3. **Fill or correct the roles.** The roles file is the only input that
   carries judgement. Change a ROLE and write the rule that justifies it
   (`person`, `model`). A role outside the list, a table role on a paragraph,
   a line or key that does not exist, a line without a role or a rule, and
   titles with different text are refused. `propose --keep OLD.roles.txt`
   carries corrected roles to a new extraction by line key, so an unchanged
   line keeps its role when lines around it move. Lines with identical text
   share a key; their roles are carried only when the number of copies is
   unchanged and every copy had the same role, otherwise propose refuses and
   names the lines, so a correction never moves to another copy. A key reads
   every run of blanks and line ends as one blank, so a role a person set is
   carried across a change of blanks alone. A lines file of an earlier format
   is refused: extract the `.docx` again with this version, then propose with
   `--keep` and the earlier roles file. A roles file of the previous format
   (`docx-unify-lines/3`) is matched by the key that format gave, where the
   line's text then can be told from its text now (its blanks at the start and
   next to a line break dropped, a cell's paragraphs joined by one blank). A
   role a person set (rule `person`, `model` or one a person typed) that is
   not carried, because its line is gone or that format joined its words (at a
   page or column break, or across a symbol, an inline picture or a note
   reference), is named in the receipt (`person_roles_not_kept_at_lines`, the
   earlier roles file's line numbers) and propose exits 1, with the roles file
   written: set those roles again.
4. **render** writes `<doc id>.md` and `<doc id>.report.json`, and refuses
   unless its own word and label checks pass. With an unbalanced census it
   writes both for the person and exits 1. It overwrites a different file
   only with `--replace`.
5. **check** compares the document's words with the extraction (below).
6. **Review the structure report**: counts, rule names and line numbers only.
   It lists the title source, headings explicit and inferred, roles and the
   rules that gave them, images with and without text, image-only lines,
   tracked changes, comments, dropped text by reason, unknown elements,
   right-to-left lines, near-duplicates among the other `*.lines.json` in the
   folder (word 3-gram similarity), the census, unrendered numbering, and
   `needs_person` with its reasons, and `changed_blanks` (below). Names in it
   are closed lists: reasons; element kinds as `prefix:name` for an element
   the reader names, `prefix:other` for any other element of a known
   namespace, `other` otherwise; format names from ST_NumberFormat or
   `other`; and each role's rule as `explicit|inferred: <code>`, where the
   code is one of the rules propose writes (a rule naming a Word style is
   reported by its kind alone: `style map`, `heading_style`,
   `based_on_style`, `title_style`, `font size`), `person`, `model`, or
   `other` for any rule a person typed. A refusal names a package part only
   when Word writes that name (`word/document.xml`, `word/header2.xml`),
   otherwise "a part with a name of the package's own". The owner approves
   the outline and the flags, not the full text.
7. **Convert or wait.** A document in printable Latin-1 goes through the
   Markdown converter above. A document with Hebrew or other text outside
   Latin-1 is not converted to PDF: it goes into the corpus as a text document ("Text documents" below).
   The converter is not this tool's reader: it reads the escapes below as
   text and keeps every escape backslash (`\#`, `\\`, `\|`, a heading's
   `\#`) in the PDF's text and bookmarks, and joins a prose line's blank runs,
   the header block's three-blank separators and a JCL card's columns
   among them. It also joins the lines of a Markdown paragraph into one line,
   so on that route the cards of a sample typed in one Word paragraph, and a
   card written directly under the line before it to keep its indent, run
   into their neighbours; a card that is a paragraph of its own stays a line of
   its own, its blank runs joined. It refuses a line of dashes or equals signs
   under a prose line (an underlined heading), a heading whose blank runs a
   citation would collapse, and a title with a comma. On that route a leading
   mark the author typed reads with its backslash.

The unified form:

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

The fields come from `--kind`, `--area`, `--audience`, `--owner`,
`--status`, `--reviewed`, `--review-by`, `--migrated`, `--version`, `--english-title` and
`--english-summary`, or the settings' `header_defaults`; otherwise they read
`not stated`. Owner and Version may also come from the Word document's properties
(`header_properties`, below). Precedence, highest first: the field's option on
the render command (the one statement made for this document alone), the first
mapped document property, `header_defaults` (a family-wide fallback), `not
stated`. A property never overrides the option; it does override
`header_defaults`. Nothing in the document's body is inferred into a field,
and no output carries a clock value.

**Document properties into the header** (`header_properties` in the
settings): per field, a list of property names, tried in order; the first
property the document holds with a value the field check accepts wins. A
name is a custom property's name (compared in any case, blanks collapsed; a
carried core property such as `subject` matches by its name too) or
`core:` and one of `creator`, `lastModifiedBy`, `revision`, `version`
(read from the core properties, never carried as lines). A value the field
check refuses (over 200 characters, not printable) is passed over and counted.
The default lists are `"owner": ["Owner", "Document owner", "בעלים", "בעל המסמך"]`
and `"version": ["Version", "Document version", "גרסה", "גירסה", "core:version"]`;
a field the site file names replaces that field's list, and an empty list
turns it off. `core:creator` and `core:lastModifiedBy` name whoever made or
last saved the file and `core:revision` is Word's save counter, so none is in
the default list. The report's `header_from` says per field where its value
came from (`flag`, `property`, `settings` or `none`), with the
property's list `position`, its `kind` (`core` or `custom`) and how many
mapped properties held a value that was passed over (`unusable`); never a
name or a value. The render receipt repeats `from` per field. The lines file
holds under `core_properties`, apart from the lines, only the core values
that `header_properties` names (with the default lists, `version` alone);
`creator` and `lastModifiedBy` are people's names and are kept only when
mapped. Give extract and render the same settings file: a core property
mapped only at render is not in the lines file and reads as absent. A lines
file written by an earlier version has none, so extract again. The body adds only: `##`/`###` for sections and
procedures, `####` for labels, the list label Word prints, `-` for a bullet,
table pipes (a steps table keeps one row per paragraph), `[^n]` footnote
marks, and two image markers, `[image without text: the instruction in this
image is not available as text]` and `[image, alternative text: ...]`.

**The header block** is a contract with ingest, which stores the values of
its three field lines, its Version line and its two English lines as fields; Property, Header
and Footer lines are stored as text only. Its exact form:

- It stands right after the title line (line 1, `# <title>`) and ends at the
  first empty line; the body follows.
- Lines 2 to 7 are always written, in this order:
  - `Document: <doc id>   Kind: <kind>   Area: <area>`
  - `Audience: <who>   Owner: <owner>   Status: <status>`
  - `Reviewed: <date>   Review by: <date>   Source: <file name>, sha256 <hex>, migrated <date>`
  - `Version: <value>`
  - `English title: <value>`
  - `English summary: <value>`
- Then optional lines, in the document's order: one `Property <name>: <value>`
  per document property with text (the core `title`, `subject`,
  `description`, `keywords`, `category`, then custom properties by
  their names), one `Header: <field>` per running-head field, then one
  `Footer: <field>` per running-foot field (a field is the text between
  tabs, line ends and the paragraphs of a table cell; a field that repeats one
  already written is dropped and counted, `header_footer_repeats`).
- A field is its label, a colon, one blank and the value. Fields on one line
  are joined by exactly three blanks (U+0020). The Source value is read from
  the right: `, migrated <date>`, then `, sha256 <64 lowercase hex digits>`;
  the file name is what is left (it may hold a comma).
- No value is escaped, trimmed or otherwise changed: a value that cannot be
  written as it is, is refused. A field value (from the options or the
  settings) must be one line of printable characters (a no-break space is
  not; the direction marks LRM, RLM and ALM, U+200E, U+200F and U+061C, which
  the reader keeps, are allowed, but not alone: a value of marks only is
  empty to ingest), with no blank at either end, no run of three blanks and at most 200
  characters. `Kind` and `Status` are closed lists: `procedure`, `runbook`,
  `reference`, `form`; `current`, `superseded`, `unknown` (or `not stated`);
  adding a value is a change to the tool and to ingest. The source file name
  takes the same check and must not hold `, sha256 ` or `, migrated `. A
  property name must be printable and must not hold a colon followed by a
  blank or end in a colon.
- An empty value is written `not stated`. A date (`Reviewed`, `Review by`,
  `migrated`) is `YYYY-MM-DD`, a real calendar date, or `not stated`.
- Property, header and footer values are the document's text with every run
  of blanks written as one blank and the blanks at either end dropped
  (counted, `header_value_edge_blanks_dropped`). When collapsing changes a
  value inside it (`header_block_value_changed`), the report's
  `needs_person` names it.
- Ingest reads the block as follows (docs/ingest.md, "Header block
  fields"): the three field lines, their fields joined by exactly three
  blanks, each value with no blank at either end, not empty (a value of
  blanks, no-break spaces or direction marks only is empty), at most 512
  characters, and none but Source holding a run of three blanks; otherwise it
  stores no field for the block. The tool writes at most 200 characters a
  value. Source is also stored in its three parts, read from the right as
  above. Then, up to the first empty line, an optional `Version:` line, an
  optional `English title:` line and an optional `English summary:` line,
  once each and in that order (one over its bound, 512, 512 or 2,048
  characters, loses only its own field; a block without the Version line, as
  an earlier tool wrote it, keeps its other fields),
  and any number of lines starting `Property ` and a character that is not
  white space, `Header:` or `Footer:` (with or without a blank after the
  colon; the tool writes one), stored as text only (the tool writes property
  names with their blanks collapsed). Any other
  line there: no field for the block.
- The word check reads the block with patterns that are the exact inverse of
  this form (`_FIELD_LINES`, `_CARRIED` in `unified.py`); a line out of form
  fails the check. The block has no other line type: a new one needs a
  reader change first.

Refused, naming file and line only: a `.doc` or encrypted file (save it as
`.docx` first); a file that is not a `.docx` package, a macro document or a
template; a file over 256 MiB, an XML part over 16 MiB, XML parts over 48 MiB
together, more than 1,000,000 XML elements, nesting deeper than 200
elements, a document type declaration anywhere in a part (pictures are never
read, so they do not count); a literal credential
(the converter's pattern; review and pass `--allow-secret-like`); a doc id
outside the file-name rule above; a title a citation would change (a comma
with a blank before it, two commas with only blanks between, or one at either
end; a page mark, a form number, ` > `, a control or format character other
than LRM, RLM and ALM, no letter or digit, over 200 characters). The title is
one line: a line end in it is one blank (`line_ends_as_blank`, flagged
`lines_joined`), a character the reader removes is dropped
(`title_removed_characters`) and blank runs are written as one blank
(`title_blanks_collapsed`), each counted. A comma the citation keeps is
carried (a JCL job card as a title keeps `(ACCT),'TK',CLASS=A`); the
direction marks are stored in the title and a citation does not show them.
The Markdown converter still refuses a comma in a title (step 7).

Settings (`--settings site.json`; an unknown key is refused): `style_roles`
(Word style name to role, one entry per document family),
`infer_headings_from_bold`, `infer_headings_from_size`,
`infer_headings_from_caps`, `heading_size_ratio`, `heading_max_chars`,
`warning_labels`, `precondition_labels`, `step_labels`, `warning_openers`,
`typed_step_patterns`, `typed_substep_patterns`, `steps_table_header_words`,
`junk_titles`, `header_footer_drop_patterns`, `tracked_changes` (`accept` or
`refuse`), `near_duplicate_threshold`, `header_defaults` and
`header_properties`. Not settings:
the role list, the word check and the image markers (both define the corpus
text), and the doc id rule (ingest and citations own it).

**Site check (read-only).** On a rendered document and the files it came
from, before its first edit:

```bash
python3 -m rosetta.tools.docx_unify check /work/migrate/batch1/SITE-PROC-BACKUP-2026.md \
  --lines /work/migrate/batch1/backup.lines.json --roles /work/migrate/batch1/backup.roles.txt
```

It writes nothing and prints one receipt: `result`, `source_words`,
`document_words`, `missing`, `extra`, `lines_wrong`, the source line numbers
of missing words and of words on a wrong line and the Markdown line numbers of
extra words (the first 50 of each),
header-block lines out of form, the census (`balanced` or `unbalanced`, with
what was unaccounted or counted twice by element kind) and the label check
(`labels_checked`, `labels_mismatched`). Counts and line numbers only, never
text. Words are compared as written, whitespace-separated with their
punctuation, so a changed dataset, member or operand (`SYS1.PARMLIB(IEASYS00)`,
`RC=0`) is a changed word; a run of punctuation alone is not compared, except
as the whole of a line (a JCL `/*` or `//` card), which is compared by all its
chunks. Lines are compared too: each word aligned with its source must stand on
the Markdown line render puts its source line on (one line per line of a lines
kind or an unwrapped cell, one per heading, label or wrapped row), so a line
removed, joined, split or moved fails the check (`lines_wrong`). The check reads the escapes below
back as the ingest text reader does. The
label check reads each list label of a paragraph or a top-level table cell as
the Markdown prints it (the words the word check aligns with the source's
label; a label inside a nested table or on the title line is not read back) back against its level text, with
a decoder that shares nothing with the formatter, and compares it with the
number the extraction counted. It does not recount: a count that is wrong
the same way in the lines file and the document is not caught by the check;
the numbering rules above are tested against expectations written from the
standard. Exit 0 pass, 1 fail, 2 refused, 3 an internal
error (a fixed message, no traceback). It proves the migration lost and added
no word; later edits show as extra or missing words, and their review is the
merge request.

**Lines and the ingest text reader.** Every line render writes reads back through the ingest text reader
(docs/ingest.md, section 2, "Text documents", as the text entry into
ingest adds it) as the author's text, and no line reads as
structure the author did not write. The reader first removes U+0000-0008,
U+000B, U+000C, U+000E-001F, U+007F, U+200B-200D, U+202A-202E, U+2066-2069,
U+FEFF and a terminal escape sequence as a whole, and ends a line at U+000A,
U+000D, U+0085, U+2028 and U+2029. The tool restates both lists
(`READER_REMOVED`, `READER_LINE_ENDS` in `unified.py`, pinned by a test to
the documented ones) and decides every escape on the line as the reader sees
it, without the characters it removes, so a removed character before a mark
never hides the mark. The stored text is the author's text less those
characters.

| Line kind | Written as | Reader rule | Stored |
|---|---|---|---|
| Title | `# ` and the title on one line (line ends one blank, removed characters dropped, blanks collapsed, each counted); one `\` before a final blank-then-`\`s-then-`#`s run | heading-end escape: drops that `\` | the title |
| Section, procedure | `## ` or `### ` and the words on one line (a line end is one blank, counted), the same final-run escape; no letter or digit: refused | the same | the words |
| Label (`PRE_LABEL`, `STEP_LABEL`) | `#### ` and the words on one line (the same) | level 4 is text | the line as written |
| Body, step, precondition, warning, a layout or box cell, a note's later line | one Markdown line per line the author wrote, each with one `\` before the first kept character when, after at most three blanks, it is `#`, three backticks, `~~~`, `>`, `\|`, or a `\` before one of those or before another `\` | drops that one `\` | each line |
| Sub-step | three blanks before its first line, then the same escape, decided on the whole line; later lines as a body line | the same | each line |
| A note's first line | `[^n]: ` and the first line; later lines as a body line | text | each line |
| Table row (steps or data table) | `\| cell \| cell \|`, a `\|` in a cell as `\\|`; a cell's lines and paragraphs joined by one blank (`cell_lines_joined`) | on a row, every `\\|` is `\|` | the row |
| Header block | `Label: value`, never escaped (refused instead) | text, stored as fields | the line |

**Line ends.** A line break, a carriage return, a page or column break (also
counted in `read.page_and_column_breaks`), U+0085, U+2028 or U+2029 inside a
paragraph ends a line, and so does each paragraph of a table cell and each
line of each cell of a table nested in a cell (cell by cell, in reading order;
no ` ; ` or ` / ` is written between them). In a body,
step, precondition, warning, sub-step or note paragraph and in a layout or box
cell each line is its own Markdown line, with the same escape decision as any
other line, so a JCL sample keeps one card per line with its columns however
it was typed: one paragraph per card, one paragraph with line breaks, a table
cell, a text box, tabs, a monospaced style, or an indented in-stream card. A
kind whose form is one line (the title, a section, a procedure, a label, a row
of a steps or data table) writes each line end as one blank, counted
(`line_ends_as_blank`, `cell_lines_joined`), and `needs_person` names
`lines_joined`. Empty lines at either end of a paragraph (a page break before
a heading) are dropped and counted (`edge_line_breaks_dropped`).

**Blanks.** Every line keeps the blanks, tabs and no-break spaces inside it
and at its start (a card's columns and indent); blanks at the end of a line are
dropped and counted (`trailing_blanks_dropped`). The reader's chunker drops
the blanks a paragraph (the lines between empty lines) starts with, so a block
whose first line starts with blanks is written directly under the body, step,
precondition, warning, sub-step or cell lines before it, where the reader keeps
them. Where the form cannot keep them (the first line after a heading, a table
row, a note's opening line or an empty line, and the start of a heading, whose
words the reader starts at the first visible one) they are counted
(`leading_blanks_dropped`) and `needs_person` names it. An indent set in
Word's paragraph format, not typed as blanks, is formatting and is not
carried. The title, running heads and feet and properties collapse runs to one
blank (`title_blanks_collapsed`, `running_head_blanks_collapsed`,
`property_blanks_collapsed`).

**Between two words.** Something Word shows between two words that the lines
do not carry as text (a symbol-font character, an inline picture, a note
reference, an equation, a page number or date glyph, a placeholder, a field the
tool does not place) is written as one blank when it stands between two
characters that are not blanks (letters, digits, punctuation, Hebrew points, a
geresh: `object_between_words_as_blank`) and as nothing next to a blank, so two
words are never joined (a note reference before a full stop is written
`word .`). A floating drawing or text box (anchored, or a VML shape positioned
absolutely) stands beside the text: nothing is written for it there. A soft hyphen shows only
where Word breaks the line, so the words on either side stay one word; a
no-break hyphen is `-`; a tab is a tab. Word's accepted state of a deleted
paragraph mark joins two paragraphs; it is a pending tracked change, counted
and named in `needs_person`.

The tool's tests hold, besides the generated documents, two sets written apart
from the tool: hand-written procedure packages (12) and construct packages for
the census and numbering, whose expectations were written from the file format
before the tool ran on them. The hand-written set's figures (29 of 32
procedures, 118 of 130 steps, 11 of 12 titles) are a regression floor on
documents the prototype's rules were tuned on, not a measure on unseen
documents.

**Text documents** (`.md`, `.txt`): no converter. A UTF-8 Markdown file placed
in the corpus is ingested as it is written, in any script: Hebrew, Hebrew
mixed with English identifiers, numbers and brackets are stored in the order
they were typed ([ingest §2](ingest.md#2-parsing-and-metadata-ibm_pdfpy),
"Text documents", lists the few characters that are removed). A Word document
enters this way once it is saved or converted to Markdown.

- **Name.** The file stem is the doc id, always; the rule of "The file name
  is the doc id" above applies, and a name that breaks it, or holds an IBM
  form number, is refused. Text inside the file never changes the id.
- **Headings.** The first `#` heading is the title; `#`, `##` and `###`
  headings make the citation path, and each starts a new cited page, so a
  citation reads `<doc id> <title>, <heading path>, p. PDF n` with n the
  section's number in the file, not a printed page. Deeper headings and
  underlined headings are ordinary text. A heading named like a manual's
  front or back matter (Contents, Index, Notices, Copyright, Trademarks,
  Figures, Tables, Summary of changes) is refused: reword it. Front matter
  between a first line `---` and a closing `---` is stored as text, and a
  `#` comment in it is not a heading; any other `# comment` line is a
  heading.
- **Backslashes.** A backslash at a line start before `#`, `>`, `|`, three
  backticks, three tildes or another backslash, before `|` in a table row, or
  before a heading's closing `#` marks is removed: it is the Markdown escape the Word migration
  tool writes, and the stored line is the author's. In a hand-written file
  that backslash is lost the same way ([ingest §2](ingest.md#2-parsing-and-metadata-ibm_pdfpy),
  "Escapes").
- **Header block.** A document in the Word migration tool's unified form
  opens with its title and three header lines (`Document: ...   Kind: ...
  Area: ...`, `Audience: ...   Owner: ...   Status: ...`, `Reviewed: ...
  Review by: ...   Source: ...`). Their eight values (Kind, Area, Audience,
  Owner, Status, Reviewed, Review by, Source) are stored on every chunk as
  fields (`header_kind` ... `header_source`) as well as text, with the
  `English title` and `English summary` lines under them
  (`header_english_title`, `header_english_summary`) and the Version line's value (`header_version`) when the block holds
  them; Source is also stored in its three parts (`header_source_file`,
  `header_source_sha256`, `header_migrated`) when it reads as the tool
  writes it, its migration date `YYYY-MM-DD` or `not stated` (any other
  Source is stored whole only). Every chunk of a text document also records how it was read
  (`text_kind`: `markdown` or `plain_text`). Nothing uses them yet: no
  search, ranking, answer, citation or user interface reads them. They are
  stored now so that a later release can filter or flag documents by status,
  owner or review date without another re-embed. Keep the three lines
  exactly as the tool writes them: a block edited out of that form (a blank
  line moved in, two or four spaces instead of three, a space or tab added
  at the start or end of a value, a renamed label, an emptied value) is stored as
  text only, without fields, and the document is never refused for it. A
  re-review that changes a value is an ordinary edit: the next run stores the
  new values on every chunk
  ([ingest §2](ingest.md#2-parsing-and-metadata-ibm_pdfpy), "Header block
  fields").
- **Plain text** (`.txt`) has no headings: the title and heading are the doc
  id and every citation says page 1. Use it for listings; prefer Markdown
  for anything with sections.
- **Every `.md` the walk reaches is a document**, in any letter case of
  the suffix (`NOTES.MD` too); the walk skips only names and folders that
  start with `.`, `__MACOSX` and `lost+found`. A note whose name
  can be a doc id (two or more parts: `meeting-notes.md`,
  `README-FIRST.md`, `release-notes.md`) is ingested and becomes a citable
  document: its text reaches answers and citations, credentials included. Only
  a name that cannot be a doc id is refused, and that refusal fails the run:
  one part (`README.md`, `notes.md`), a character other than ASCII letters,
  digits, `-`, `_` and `.` (a blank, a Hebrew letter), more than 100
  characters, or an IBM form number. Move every `.md` that is not a
  document out of the corpus, or set `INGEST_TEXT_MD_ENABLED=false` to
  ingest PDFs only. `.txt` files are not
  walked unless `INGEST_TEXT_TXT_ENABLED=true`. Switching either off while
  such documents are published is a removal: retire them (4. below).
- **One document, one file.** A text file and a PDF with the same stem are
  refused before anything is written (`text_pdf_same_stem`, naming both
  files): a PDF converted earlier from the same Markdown is the same document.
  Keep one. To keep the PDF as it is, move the `.md` (or `.txt`) out of the
  corpus. To store the text instead, remove the `.pdf` and retire the PDF's
  doc id in that run. A converted PDF's doc id is its stem, the text
  document's id too, so the text file stays out of the corpus for that run
  (an id still walked cannot be retired, and an id whose file changes from the
  PDF to the text file in one run leaves the PDF's chunks as residue) and is
  placed again in the next run. Two
  text files with the same bytes under different names are refused
  (`text_same_bytes`): keep one.
- **Limits.** UTF-8 only (re-save UTF-16 or a legacy code page as UTF-8);
  `INGEST_MAX_TEXT_BYTES` (default 8 MiB) per file and
  `INGEST_MAX_TEXT_LINE_CHARS` (default 16,384) per line.
- **Credentials.** Ingest does not look for them in any document. The plan
  check below lists the lines that look like literal credentials; read those
  lines before the file is placed.
- **Corpus layout and licensing** are as above, e.g.
  `site/procedures/<year>/<name>.md`.

Check the files before placing them, where the checkout and its packages are
(as for the converter). It needs no service and prints one line per file with
counts, line numbers and states, never text:

```bash
find /work/docs/md -type f \( -iname '*.md' -o -iname '*.txt' \) \
  -exec python3 -m rosetta.tools.text_check plan {} +
```

The suffix is matched in any letter case (`-iname`), as the walk matches it:
a `NOTES.MD` is a document too. Run the plan, and the book check, from the
release that will ingest the files: each reads the header block as that
release's ingest does. An earlier release reads a block holding the
`Version:` line as `not_recognised` with `header_fields` 0, and its plan
still prints `result` `ok`.

`result` is `ok`, `review_secret_like_lines` (with the line numbers) or
`refused` with the code ingest would record. `header_block` says whether a
Markdown file's header block is recognised (`recognised`; `near_form` when
one space added, or one space or tab removed, on one line would make it so;
`not_recognised`; or `plain_text` for a `.txt` file), `header_source_form`
whether its Source is stored split into its three parts (`split`), only
whole because its migration date or another part is not as the tool writes
it (`whole`), or not at all (`none`), and `header_fields` how many
`header_` keys each chunk would carry: 0, or the eight fields, plus the three
parts of Source when it splits and one for the Version line and each English
line with a value (14 for a block in the tool's full form).
`tag_characters_dropped` counts the tag characters ingest will not store,
because a reader never sees them ([ingest](ingest.md#text-documents-text_docpy));
a count only, never the text. A migrated document that reads
`near_form` has a stray blank in its block, and one that reads
`not_recognised` a block out of the tool's form (or none): correct it before
placing the file, or it is stored without fields. Exit 0 only when every file is
`ok`. The two size limits are read from the environment the check runs in,
not from the ingest Job: export the site's `INGEST_MAX_TEXT_BYTES` and
`INGEST_MAX_TEXT_LINE_CHARS` first when they are set. A refused file in the
corpus fails the whole run and nothing is published; after removing or renaming it, the failed build's recorded inputs
no longer match, so remove that build's `publish-<alias>.json` as
[ingest §9](ingest.md#9-orchestration-run_ingestpy-inventorypy) describes and
run again. Do this only after that refusal (`publish state records staging …
for different inputs`): a rerun with unchanged inputs resumes the recorded build,
and a held build is lost with its file ([upgrade](#upgrade-across-a-rules-change)).
The file is on the `ingest-work` claim (the Job's `/work`), which is
ReadWriteOnce: delete `job/ingest` (Complete or Failed, never a running one), start a pod that mounts `ingest-work`,
remove `publish-<alias>.json` from that mount, delete the pod and run the
ingest again. The abandoned staging collection stays: `generations.sh list`
shows it as `NOT_MANAGED` (a reason such as `NO_RECEIPT`), no command of this release
removes it, and deleting it and its `__completions` companion directly in
Qdrant with the writer credentials is the only way.
A file ingest cannot read (an `UnreadableFile` error line in the Job log)
stops the run before it writes anything: make the file readable, or remove it
(with `--retire-doc` when it was published), and run again, with nothing to remove;
a build left by a release that continued past such a file needs the same
`publish-<alias>.json` removal.

<a id="site-book-check"></a>
**The site book check (read-only, before ingest).** Over a folder of unified
documents it says which are owned, versioned and current, and whether one
procedure is present twice. It reads the files with ingest's own reader and
needs no service; it is never an ingest gate:

```bash
python3 -m rosetta.tools.book_check /work/corpus/site/procedures \
  --listing /work/book-listing.jsonl [--settings /work/migrate/site.json]
```

The Word tool's roles files (names ending `.roles.txt`, in any case) are
its working files, not documents: the check skips them, so it runs on the
tool's batch folder as on the corpus folder. Ingest does not skip them, so
never give a text document such a name.

It prints one receipt of counts, never a title, name or value:
`documents`; `form` (`in_form`, `near_form`, `not_recognised`,
`plain_text`, `not_utf8`, as `text_check plan` reads the header block)
and `not_in_form`; `status` (`current`, `superseded`, `unknown`, `not
stated`, `other`); `owned` and `versioned`; `owner_from` and
`version_from`: `property` (the Word tool's report beside the document,
`DOC-ID.report.json`, says the value came from a document property),
`header` (the header states it, with no such report) or `missing`;
`in_property_line_only` (the header says `not stated` but a carried
`Property` line named in the tool's `header_properties` holds a value:
render again); `same_procedure_groups`, `documents_in_groups`,
`superseded_by_version`, `same_version`, `groups_not_ordered` and
`stated_current_but_superseded`; `possibly_same_procedure` (documents)
and `possible_links` (pairs). The listing (JSON lines, one per document:
path, doc id, title, owner, version, status, Source file, where each value
came from, its group, `same_procedure_as` and `possibly_same_procedure_as`
with what links each pair, and its `currency`) holds names and values: it
stays on the operator's machine and must be written outside the folder
checked.

Two documents are one procedure when their titles are equal (in any case,
blanks collapsed; a title taken from the file name counts as none). Each pair
in a group is linked by `title`, or by `title_and_source_file` when their
Source file names are equal too, which adds nothing to the order; equal titles
need no chain. Only such a group is ordered: the highest version is
`highest_version` and the others `superseded` (with `superseded_by`); two
holding the highest are `same_version`. A version is ordered only when it
reads as ASCII digits joined by dots (an optional leading `v`; `1.10` is
after `1.9`, `2` equals `2.0`); any other version, or none, leaves the
group `not_compared`. Two documents with equal Source file names and
different titles (or one without a title) are only possibly one procedure,
linked by `source_file` under `possibly_same_procedure_as`: a Word file
name such as `Document1.docx` is shared by unrelated files, so such a pair
is never ordered or superseded. Two procedures that share a title are put in
one group, and a procedure retitled between versions is not. Every group and
every possible pair is a finding to look at before ingest: read both
documents and decide whether one replaces the other; the check never decides
that for you. Exit 0 when every document is in the form, no title is present
twice and no two documents share a Source file name, 1 on any finding, 2 on a
refusal, 3 on an internal error (its class name only).

**The site book by hand.** When the site keeps its unified documents in a
repository: pull it into its corpus folder (or copy a clean export there),
run the book check on that folder and fix its findings, then run the
ordinary ingest (3. below). A new version written under the same document id
replaces the old file, and the next ingest stores the new revision; a new
version under a new document id leaves the old one in the corpus until it
is removed and retired (4. below).

**After ingest: is the document's text what is stored?** A read-only check,
run in the agent pod (it has the serving Qdrant address and the read-only
key). The file travels over the `oc exec` stream only and no copy is left in
the pod:

```bash
oc -n "$NAMESPACE" exec -i deploy/rag-agent -- \
  python3 -m rosetta.tools.text_check stored - --name SITE-BACKUP-PROC-1.md \
  < /work/corpus/site/procedures/2026/SITE-BACKUP-PROC-1.md
```

It prints one JSON line of ids, digests and counts. `result` is `pass` when
the stored revision is this file (`source_rev_matching` equals
`chunks_stored`), the stored chunks are the ones this release makes of it
(`chunks_expected` = `chunks_stored` = `chunk_ids_matching` =
`chunk_texts_equal`) and every line of the file is found in them
(`source_lines_not_stored` is 0). For a Hebrew document read
`right_to_left_lines` against `right_to_left_lines_stored`: equal numbers
mean every Hebrew line is stored in typing order. `not_stored` means the doc
id has no points in the collection the agent serves; `other_revision` means
the corpus file changed since the last ingest; `fail` means the stored chunks or lines differ from this file. Exit 0 on `pass`, 1 on any
other result, 2 on a refusal.

Where the file and a questions file are both on the side that runs the
command and the settings reach Qdrant with the read-only key, `stored FILE
--questions QUESTIONS.txt` (one question per line) adds lexical-leg counts.
Outside the agent pod, also export `BM25_CACHE_DIR` naming the directory of
the pinned BM25 weights; without it the sparse model is not found and the
check refuses ("the sparse model could not be loaded"). The counts:
how many of the questions' search terms occur in the document's chunks
(`query_terms_in_document` of `query_terms`,
`questions_with_no_term_in_document`). A Hebrew question shares no term with
an English-only document and the reverse. On that leg a Hebrew word matches
only the same spelling: a word with a prefix letter (`ה`, `ב`, `ל`, `ו`)
is another term than the bare word, and a word with vowel points is cut at
each point into pieces that share no term with the unpointed word.
Identifiers inside Hebrew lines match as written. It makes no model call and
says nothing about the dense leg; whether a question in one language finds a
document in the other there is the embedding model's property and is
measured with the evaluation tools ([eval.md](eval.md)).

**What the re-embed means.** The release that first takes text documents
changes the extraction rules version, so every corpus written by an earlier
release is stale as a whole, PDFs included, although no PDF's chunks, ids or
stored fields change. The new release's agent refuses the earlier
generation, so the new generation is built before that release is deployed:
[upgrade across a rules change](#upgrade-across-a-rules-change)
(`airgap:pipeline` with `INGEST_REINGEST=true`; the forced re-run of
[ingest §9](ingest.md#9-orchestration-run_ingestpy-inventorypy)). The earlier
release answers while the Job parses and embeds every document into a new
generation; with `INGEST_HOLD_BEFORE_SWITCH=true` the build stops there and a
later short run switches, so the switch happens with the operator at the
console. Answers stop from the alias switch until the new agent is Ready
(the deploy, minutes). Size the ingest window and the embedding endpoint for
the whole corpus, once. Before that run, list the text
files the walk will take, in any letter case and without the folders it
skips (the `.txt` lines matter only with `INGEST_TEXT_TXT_ENABLED=true`):

```bash
find /work/corpus \( -name '.*' -o -name __MACOSX -o -name lost+found \) -prune \
  -o -type f \( -iname '*.md' -o -iname '*.txt' \) -print
```

Move out every one that is not a document, and move out each Markdown source kept
beside the PDF converted from it, or the run stops at `text_pdf_same_stem`.
Replacing such a PDF by its text document is done after the upgrade, in two
ordinary runs as above.

**3. Place and ingest.** Copy the PDFs and text documents into their layout
folders on the corpus volume, the same way as manuals, then run the ordinary
ingest
(`sh scripts/tools/run-task.sh airgap:ingest`, above). Only new or changed
files are parsed and embedded.

**4. Retire an older export.** When `SITE-MACLIB-SYSA-20261117` replaces
`SITE-MACLIB-SYSA-20260501`, remove the old file from the corpus volume and set
`INGEST_RETIRE_DOCS=SITE-MACLIB-SYSA-20260501` in `airgap.env` for that one
ingest run, then clear it. A file missing from the walk is not a removal
instruction: without the retirement the publication refuses
([ingest §9](ingest.md#9-orchestration-run_ingestpy-inventorypy)). When an
ingest already ran without it, recover first; the whole procedure, with a
check after each step, is [retire documents and delete vectors](#retire-and-delete).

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
### 5.4 Qdrant 6/3/2 topology operations

Production topology is 3 peers on distinct workers, 6 shards / RF3 / W2 on
both corpus and control collections (decision and failure contract:
`deploy.md` §collection-policy). One unavailable peer at a time is the
supported failure; two surviving copies are degraded, not healthy. The
procedures below are the authorized operator paths — automation beyond
them (replica-repair tooling, node-addressed restore) remains open
and must not be improvised here.

#### Safe inspection (read-only, any time)

Run the placement verifier from the cluster network, in a pod labelled
`app: ingest` ([Qdrant policy](deploy.md#qdrant-networkpolicy)); it mutates nothing:

```bash
# Strict production qualification: 6/3/2 across all three direct peers.
QDRANT_URL=http://qdrant:6333 QDRANT_SHARD_NUMBER=6 \
QDRANT_REPLICATION_FACTOR=3 QDRANT_WRITE_CONSISTENCY_FACTOR=2 \
  python3 scripts/verify_placement.py --production \
    --peer-url http://qdrant-0.qdrant-headless:6333 \
    --peer-url http://qdrant-1.qdrant-headless:6333 \
    --peer-url http://qdrant-2.qdrant-headless:6333

# Pre-publication staging check: point QDRANT_COLLECTION at the staging
# physical name (no alias carries that name, so the verifier checks the
# staging corpus/control pair instead of live). Refuse cutover unless this
# reports healthy; the ingest cutover gate additionally refuses unknown or
# mismatched configured policy with the alias untouched.
```

`--allow-degraded` (never with `--production`) is for operational
continuation during a positively established single-member loss only.
Pod counts, `replication_factor` in config, or one passing search are
never qualification. A degraded-but-readable generation may keep serving
verified immutable reads; never use strict qualification as application
liveness and never publish a new generation until every shard is ACTIVE
on three distinct peers again.

#### Mutation ownership

- **Publication** is the one authorized writer path (`ingest.md`
  publication contract, single target-held lock, alias swap only after
  full verification). Superseded generations are kept, and their safety
  snapshots until an operator deletes them with the guarded snapshot-only
  command ([retained generations](ingest.md#retained-generations), named
  builds, publish lock, keep at least one); rollback is alias re-pointing by
  the operator — never automatic deletion, retirement, or garbage
  collection ([ingest.md](ingest.md#publication-contract) owns publication integrity). The only path that deletes
  a superseded data collection or a build alias is the guarded
  [data disposal](ingest.md#data-disposal) command (one named build, publish
  lock, readers stopped, tombstone first, control collection kept, recovery
  reference required); at the site it runs through
  `sh scripts/airgap/generations.sh dispose`, which refuses unless the
  deployed agent is this release's agent (the release that refuses
  tombstoned builds) on every replica, then holds the agent at 0 around the
  Job and restores it ([deploy](deploy.md#generations-job)). Nothing else,
  and no manual recipe, deletes a generation or any control collection, with
  one exception: an abandoned staging collection that `generations.sh list`
  shows as `NOT_MANAGED` with `NO_RECEIPT`, and its `__completions` companion,
  deleted by hand after an alias check
  ([retire and delete](#retire-and-delete), Path 5 step 6).
- **Existing-collection topology changes** are snapshot-gated and explicit:
  same-shard-count replication repair establishes actual copies and waits
  for ACTIVE state; a shard-count change rebuilds a distinct 6/3/2
  generation with preserved source identities and cuts over by alias.
  Never PATCH shard count in place, never delete/recreate live, never
  lower RF/W to hide a mismatch.
- **Rolling maintenance** evicts/restarts one peer at a time
  (`maxUnavailable: 1` limits voluntary disruption only) and **waits for
  full shard recovery before the next eviction**. A PDB does not see
  replica catch-up and does not cover involuntary failures. ACTIVE
  placement alone is not read convergence — observed 2026-09-21: a rejoined
  peer reports ACTIVE replicas before finishing data sync — so verify exact
  reads (not only the verifier's placement verdict) before the next
  disruption or any cutover.

#### Abort, retry, and recovery

- An interrupted clone, transfer, or build is resumed or retried, never
  repaired by deleting live data. A superseded physical survives every
  swap; an interrupted [data disposal](ingest.md#data-disposal) is
  finished by rerunning the same command, never by hand, and the agent
  refuses the build from the first stored step on. A safety snapshot survives
  until the operator deletes it with the guarded snapshot-only command
  ([retained generations](ingest.md#retained-generations)).
- **Peer replacement is not stop/wipe/start.** Observed 2026-09-21 against
  the pinned `v1.19.0-unprivileged` image: a fresh container restarted at
  the same URI while the dead peer still holds shards is refused
  (`peer URI ... already used by peer ... which still has shards, remove
  its shards first or use a different URI`) and crash-loops. Replacement
  is an explicit multi-step procedure — inspect, remove the dead peer's
  shards/membership through the supported API, join, then verify placement
  plus exact corpus/control data — whose acceptance is still open.
  Until then, the supported recovery for a lost peer with
  unrecoverable storage is a tested fresh rebuild from protected originals
  with explicitly accepted downtime (POC path); no untested
  distributed-restore or uninterrupted-HA promise is implied.
- Update publications over a distributed (multi-shard or replicated) live
  generation prepare staging by an exact points-API copy, never a collection
  snapshot (with the site key `INGEST_COPY_SERVER_SIDE`, off by default, each
  peer recovers each staging shard from its own stream of the serving shard and
  the run proves the copy per peer: `deploy.md#server-side-copy`),
  and a pre-publication layout (a physical collection squatting on the alias
  name) is refused, never migrated (`deploy.md#distributed-recovery`). The site qualification steps and the
  sizing/HA-scope decision are in `deploy.md#site-qualification` and
  `deploy.md#sizing-note`.
- Loss of publisher scratch state is not repaired by Qdrant replication:
  preserve progress/authorization/build state for deterministic resume
  (`ingest.md`), and treat a missing sidecar as explicit operator recovery,
  never as permission to publish unknown staging.

<a id="upgrade-and-recovery-runbook-issue-272"></a>
#### Upgrade and recovery runbook

Scope: the selected POC/production envelope — repeat a candidate,
refuse wrong/missing artifacts without mutation, keep a compatible prior
software/configuration set, and either restore data or deliberately rebuild
from protected originals. Live migration/retirement and uninterrupted-HA
restore are not promised here. `$KC` is `oc`/`kubectl`,
`$NS` the owned namespace; run from the checkout of the bundle being operated.
Qdrant snapshots are **node-local**: a collection snapshot taken on one peer
holds only the shards that peer stores. Admin calls use the writer key from the
`<release>-apikey` Secret (`api-key`), never the serving key; do not print it.

**0. Preconditions (read-only).**

```sh
sh scripts/tools/run-task.sh airgap:validate          # access, Secrets keys, storage class
python3 scripts/verify_placement.py --production \
  --peer-url http://qdrant-0.qdrant-headless:6333 \
  --peer-url http://qdrant-1.qdrant-headless:6333 \
  --peer-url http://qdrant-2.qdrant-headless:6333   # run in a pod labelled app: ingest
```

Stop on any not-ACTIVE shard. Check snapshot headroom first
(`deploy.md` capacity arithmetic: `retained * S` must fit the 500Gi claim) and
that no ingest Job is running (`$KC -n "$NS" get job ingest`): the writer is
quiescent before any snapshot.

**1. Snapshot every peer and make a verified off-cluster copy.** Per physical
data collection and its `<physical>__completions` pair (alias mapping recorded
first: `GET /aliases`), on each peer `qdrant-N`:

```sh
KEY=$($KC -n "$NS" get secret qdrant-apikey -o jsonpath='{.data.api-key}' | base64 -d)
for peer in 0 1 2; do
  $KC -n "$NS" port-forward "pod/qdrant-$peer" 6333:6333 >/dev/null & pf=$!
  sleep 3
  name=$(curl -fsS -X POST -H "api-key: $KEY" http://127.0.0.1:6333/collections/<physical>/snapshots \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["name"])')
  curl -fsS -H "api-key: $KEY" -o "<physical>-peer$peer.snapshot" \
    "http://127.0.0.1:6333/collections/<physical>/snapshots/$name"
  kill "$pf"
done
sha256sum <physical>-peer*.snapshot > SNAPSHOTS.sha256   # keep with the bundle SHA and aliases
```

The off-cluster copy is the point of the exercise: snapshot PVCs share the
cluster's failure domain. The artifacts contain manual text: store them like the
corpus, never in git. Unverified copies (`sha256sum -c SNAPSHOTS.sha256` fails)
are not backups.

**2. Isolated restore proof (never over the source).** Before relying on a
snapshot, restore one peer's data and `<physical>__completions` files into *new*
collection names on a scratch Qdrant, compare `points_count`, exact-query results,
sampled payloads and vectors, and the whole completions collection (every
completion record, the representation manifest and the publication record) with
the source, then delete only the scratch collections. A data-only restore is not
a recovery: without its completions pair the check must fail.
`scripts/ci/check_snapshot.py` is this check for the synthetic lifecycle lane
(`scripts/ci/check_lifecycle.sh`): it restores both snapshots as
`ci-restore-<uuid>` and `ci-restore-<uuid>__completions`, asserts equal stored
content, proves on the live service that a data-only restore is refused, and
after cleanup confirms the source pair and aliases are unchanged and that a
further query and snapshot on the source still succeed. It prints fixed messages
only, never stored text. It does not cover, and the site must still rehearse:
the off-cluster copy and its checksums, restore on a different cluster or Qdrant
peer, distributed multi-peer restore and peer replacement, the filesystem
behavior of the real snapshot storage class, and the application serving the
restored pair (the lane exercises the live pair, not the scratch copy).
A source collection is never deleted or reset to "reingest": completion markers,
representation and inventory move with publication (`ingest.md`), so recovery is
by alias re-pointing or by the publication contract, not by deleting live data.

**3. Application upgrade (candidate bundle B over A).** In a fresh workspace for
B (`bootstrap.sh`, never advance A's workspace), then:

```sh
sh scripts/tools/run-task.sh airgap:validate
sh scripts/tools/run-task.sh airgap:pipeline          # or: sh scripts/airgap/pipeline.sh --skip-load
```

<a id="upgrade-across-a-rules-change"></a>
**Upgrade across a rules change.** When B changes the extraction-rules
version (its release note says every corpus is re-embedded), B's agent refuses
A's generation at startup, so deploying B first would stall at the rollout.
The stored-layout check compares the rules the live generation records with
B's, before any cluster change: `airgap:validate` names the change and still
passes, `airgap:deploy` alone refuses (`E_RULES_CHANGED`, nothing changed),
and `airgap:pipeline` runs validate, load, **ingest, deploy**, smoke, so A
answers while the Job builds B's generation.

For a long re-embed, use two steps, so the switch happens while you are at the
console:

```sh
# B's workspace; in airgap.env: INGEST_REINGEST=true, CORPUS_PVC=<pvc>,
# INGEST_HOLD_BEFORE_SWITCH=true, and no INGEST_TIMEOUT line (or at least 86400)
sh scripts/tools/run-task.sh airgap:validate
sh scripts/tools/run-task.sh airgap:pipeline   # the build: ends HELD, nothing deployed
# later, at the console: remove INGEST_HOLD_BEFORE_SWITCH (keep INGEST_REINGEST=true)
sh scripts/tools/run-task.sh airgap:pipeline   # the short step: switch, then B's deploy
```

- **The build** parses and embeds every document into B's generation, seals and
  verifies it, and stops before the alias switch (`publish_held` in the Job
  log; the pipeline prints `HELD before the switch` and deploys nothing). The
  alias, A's generation and A's answers are untouched, for as long as you like;
  rerunning it embeds nothing.
- **Chat shares the embedding endpoint with the build.** Every question is embedded by the endpoint the build
  keeps busy, also when the build runs in another namespace that uses the same endpoint. Run it in quiet hours.
  Fewer requests at once keep chat quicker and the build longer: `INGEST_WORKERS=1` and a lower
  `EMBED_REQUEST_STREAMS`. When the endpoint refuses with 429 the build
  [waits and goes on](#ingest-endpoint-busy). A release from before 2026-12-23 takes an agent pod out of service when its
  readiness check waits longer than a second for that endpoint, so with such an A look at
  `$KC -n "$NS" get pods -l app=rag-agent` in the first minutes. For a trial in another namespace, a folder of
  20 to 30 manuals shows as much as the whole corpus.
- **What the build copies.** The build does not copy A's points into B's generation
  first: every one of them would be replaced. It reads A's point payloads once (no text, no
  vector), logs `action: rebuild_copy` with `result: skipped`, and its `publish_stage` line
  says `mode: uncopied`. Each point of B's generation is written once. Qdrant holds A's
  generation whole and B's as it grows: one generation's points at the start of the build,
  two at its end and until A is disposed of, never A's points twice. Before the build,
  dispose of what `generations.sh list` shows as disposable (builds older than A, their
  snapshots, leftovers of abandoned builds as described below); A itself stays, it serves
  and the build reads it. `result: copied` with a `reason` means A's generation holds
  points the build cannot account for without a copy (no rules version, no revision, or
  no completion marker): the build then copies A first, as earlier releases did, and
  refuses or proceeds as they did. A document A serves that is missing from the corpus
  and not retired stops the run before it embeds or writes anything
  ([refused before embedding](#refused-before-embedding)). How long the build takes at site scale is unmeasured. There is no key: the
  earlier release is the only way back to the copying build. A release from before this one
  never resumes this build: until B's generation is sealed, that release's ingest stops with
  `unrecognized publish state`, with or without `INGEST_REINGEST`, and changes nothing. Its
  message suggests removing the file: that abandons B's build. Do it only to go on with
  that release, and then also delete the unfinished generation and its `__completions`
  companion in Qdrant with the writer credentials: that release never writes into them.
  Its `INGEST_REINGEST` run refuses while they exist (`exists from an unrecorded
  unfinished build`) or, when B's build had stopped after its migration commit, builds its
  own generation by copy beside them, and they keep holding their storage
  ([ingest](ingest.md#rebuild-copy)).
- **Fewer embeddings (optional, off by default).** With `INGEST_DENSE_REUSE=reuse` in
  airgap.env for the build, a chunk whose dense input string is unchanged keeps A's stored
  dense vector and only the rest are embedded; sparse vectors are always recomputed. The
  Job's first `action: dense_reuse` line says whether this run reuses (`result: reuse`) or
  embeds everything (`result: fresh` with its `reason`), and `action: dense_reuse_done`
  gives the counts, which B's publication receipt keeps (`generations.sh list --format json`
  shows them as `dense_reuse`). The conditions, reasons and residual risk are in
  [dense reuse](ingest.md#dense-reuse) and
  [ADR-0023](adr/0023-dense-reuse-across-rules-change.md). Setting the key back to `fresh`
  reaches a build that is not yet sealed: its next run drops its markers and embeds every
  document. A build already sealed and held keeps the vectors it was built with and switches
  as built when the hold key is removed, whatever the key says. To drop a held reuse build,
  abandon it: remove the publish-state file `publish-<alias>.json` on `ingest-work` (the
  abandon step under "Change nothing under the corpus between the steps" below), which
  removes the record of the held build; the abandoned build stays in Qdrant, which
  `generations.sh list` shows as `SEALED` (`NOT_RETAINED`) and `generations.sh dispose` refuses
  (`E_NOT_DISPOSABLE`), and it holds a full collection's storage until it and its
  `__completions` companion are deleted directly in Qdrant with the writer credentials. Then
  run the `INGEST_REINGEST=true` build again with `fresh`: it embeds every
  document. The key does not touch a generation already published.
  <a id="distrusted-reuse-build"></a>**If you distrust a published generation built with
  reuse** (its receipt has `dense_reuse`), replace it with a fully embedded one, either in
  place (B serves during the rebuild) or after going back (A serves). Both ways need room
  for a third generation: from the clone to the switch Qdrant holds A, B and the new one,
  and at every step before the switch `generations.sh list` (keep 1) shows A and B protected
  (`LIVE` or `KEEP_N`), which `generations.sh dispose` refuses (`E_NOT_DISPOSABLE`), so
  neither can be disposed of first. Check the vector store's free memory and disk
  for one more generation before starting. After the switch, `generations.sh list` shows B
  `RETAINED` protected `KEEP_N` and A `disposable`.

  In place; B's reuse-built generation keeps serving until the fully embedded one switches:
  1. Run one ordinary ingest of B, with `INGEST_REINGEST` removed from airgap.env:
     `sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=<pvc>`. The Job logs
     `forced_record_cleared` and `publish` `already_live` and embeds nothing. This ends
     the `--reingest` request of B's build, which is otherwise spent ("`--reingest` asks
     once", [ingest](ingest.md#what-a-publish-run-builds)): `--reingest` right after B's
     build logs only `reingest_already_published`, embeds nothing, and B stays.
     `INGEST_DENSE_REUSE` left at `reuse` for this run is harmless: an ordinary run never
     takes a stored vector.
  2. Set `INGEST_REINGEST=true` and `INGEST_DENSE_REUSE=fresh` (or remove the key; it must
     not be `reuse` for this run) and run `airgap:ingest` again. The Job clones B into a new
     generation named as B's with `_1` added (`publish_stage` `mode: cloned`), re-embeds
     every document (`done` with every chunk upserted and `carried: 0`; no `dense_reuse`
     line) and switches (`publish` with `previous` B). `generations.sh list --format json`
     shows the live generation with no `dense_reuse` key, and B retained with its object.
  3. Remove `INGEST_REINGEST`: the next ordinary ingest logs `forced_record_cleared` and
     embeds nothing.

  After going back; A serves throughout the rebuild, and the rebuild is held until you
  switch:
  1. Check with `sh scripts/airgap/generations.sh list` that A's build is listed
     `RETAINED` (protected `KEEP_N` while it is the newest superseded build), then go back
     to A with [going back](#going-back) below, A's deploy included; the re-point prints
     `STATE re-pointed: alias mainframe_manuals -> <A's generation> (was <B's generation>,
     kept)`. B's `airgap:pipeline` and `airgap:deploy` then stop at the forward refusal
     (`E_RULES_CHANGED`) and build nothing.
  2. In B's workspace set `INGEST_REINGEST=true`, `INGEST_DENSE_REUSE=fresh` (or remove the
     key) and `INGEST_HOLD_BEFORE_SWITCH=true`, and run `airgap:ingest`. The Job builds
     B's name with `_1` added without copying A's points (`publish_stage` `mode: uncopied`,
     or `cloned` after `rebuild_copy` `result: copied`: "What the build copies" above),
     re-embeds every document
     (`done` with every chunk upserted and `carried: 0`), seals it and logs `publish_held`;
     the alias stays on A and the list shows the new generation `SEALED`. The refusal you
     read in step 1 says an ingest with `INGEST_REINGEST` while B is not live re-embeds the
     whole corpus into a third generation: here that third, fully embedded generation is
     exactly what is wanted, which is why this one path keeps the key.
  3. Switch: remove `INGEST_HOLD_BEFORE_SWITCH` (keep `INGEST_REINGEST=true` and `fresh`)
     and run `airgap:ingest` again. It embeds nothing and switches to the sealed generation
     (`publish` with `previous` A and `staging_mode: sealed`).
     Within seconds of this switch (once A's agent reads the alias again) and until step 4,
     A's agent refuses the generation it reads (it is of B's rules): A's pods answer the
     fixed `representation_unavailable` 503 and a restarted A pod does not start. Run step 4
     at once.
  4. Run `airgap:deploy` from B's workspace.
  5. Remove `INGEST_REINGEST`: the next ordinary ingest logs `forced_record_cleared` and
     `publish` `already_live` and embeds nothing; the live receipt has no `dense_reuse`.

  On this path, from the held state, the short step (`airgap:pipeline` without the hold
  key) and `airgap:deploy` refuse (`E_RULES_CHANGED`) and change nothing, and a re-point
  to the held generation is refused (`E_REPOINT_NOT_PUBLISHED`) with a message that points
  to the ingest without the hold key, which is step 3. The refusal's advice to point the
  alias forward to B is not followed here, because B is the reuse-built generation this
  path keeps from serving. Keep the hold key in step 2. No entry refuses step 2's ingest
  without it: `airgap:ingest` with `INGEST_REINGEST=true` while A serves is the run the
  refusal in step 1 warns of, and it re-embeds the whole corpus into a third generation.
  Without the hold that run also switches the alias to the new generation as soon as it is
  sealed (`publish` with `previous` A), while A's release is still deployed: within seconds and until
  B's `airgap:deploy`, A's pods answer the fixed 503 and a restarted A pod does not start,
  as after step 3, but at whatever time the embed ends.
- **Change nothing under the corpus between the steps.** The build records the
  corpus it was built from; a changed corpus is refused by the short step
  ("publish state records staging … for different inputs") with the alias
  untouched. Put the same files back and run the short step, or start a new
  build: removing the state file on `ingest-work` abandons the held build. The
  abandoned build stays in Qdrant: `generations.sh list` shows it as `SEALED`
  (`NOT_RETAINED`), `generations.sh dispose` refuses it (`E_NOT_DISPOSABLE`), no
  command of this release removes it, and it holds a full collection's storage until
  it and its `__completions` companion are deleted directly in Qdrant with the writer
  credentials.
- **A during the hold:** query A and restart A's agent as usual. Do not add,
  retire or re-embed documents with A: its ingest refuses (`publish state
  records staging … for different inputs`), because B's build writes its
  publish-state file on `ingest-work` before its first embed. A's message
  suggests removing that file: do not. Removing it abandons the held build, which
  stays in Qdrant as described above (the short step then re-embeds everything into another
  generation), and A's
  ingest still refuses, now on B's inventory records.
- **An ordinary ingest of B while A serves** (`airgap:ingest` from B's workspace) is
  refused (`extraction-rules mismatch`) before any write: no publish-state file, no copy
  of A's generation, so A's own ingest still runs. Earlier releases refused it only after
  writing both; such a leftover (A's ingest then refuses with `publish state records
  staging … for different inputs`) is consumed by the upgrade run of the release that
  left it: with `INGEST_REINGEST=true` it resumes the recorded copy, re-embeds every
  document into it, publishes it and clears the state file, with no further copy.
- **Never run A's ingest after the switch.** Run from A's workspace while B's generation
  is live, A's `airgap:ingest` copies B's live generation in full and writes a
  publish-state file before it refuses (`extraction-rules mismatch`); A's code is not
  changed by this release. B's ingest then refuses until that file is removed from
  `ingest-work`, as its message says. The copy stays and holds one generation's storage:
  `generations.sh list` shows it as `NOT_MANAGED`, `dispose` refuses it
  (`E_UNKNOWN_BUILD`), and no command of this release removes it. Deleting its two
  collections (the copy and its `__completions` companion) directly in Qdrant with the
  writer credentials is the only way, and it is outside the tooling's checks.
- **The short step** embeds nothing and parses nothing. It reads every corpus
  file once (to prove the corpus is the one built), checks the sealed
  generation's content seal and every document's completion again (a full read
  of the new generation's points), takes the safety snapshot of A's generation,
  switches the alias, and then runs B's deploy. It is much shorter than the
  build, but it reads the whole new generation and snapshots the old one, so it
  is not instant; its length at site scale is unmeasured.
- **One command** (the same lines without `INGEST_HOLD_BEFORE_SWITCH`) builds,
  switches and deploys in one run. It suits a short re-embed with the operator
  at hand: a deploy that fails after an unattended switch leaves no answers
  until someone acts.

Both forms:

- **Before the run:** take step 1's snapshot, and clear the corpus of the
  `.md` files that are not documents ([what the re-embed means](#adding-documents)):
  a refused file fails the run after hours, and fixing the corpus then
  starts the build again.
- **The operator's word:** without `INGEST_REINGEST=true` and `CORPUS_PVC`, with an
  `INGEST_TIMEOUT` below 86400 (the ingest Job's own deadline; unset follows it), or with
  `--skip-ingest`, the pipeline refuses before the ingest (`E_RULES_CHANGED`,
  naming what is missing) and A keeps answering. A shorter wait would let the
  launcher give up while the Job runs on (and, without the hold, switches with
  no deploy behind it); for the same reason run the pipeline from a session
  that survives a disconnect.
- **Minutes without answers:** from the switch until B's first agent pod is
  Ready. Within about 5 s of the switch A's pods answer every question with
  the fixed 503 `representation_unavailable` (Open WebUI: "The documentation
  index is not available right now. Retry later.").
- **A failed Job:** the launcher returns as soon as the Job is Failed (its
  retry spent or its deadline passed), the pipeline stops with
  `E_REEMBED_NOT_DEPLOYED` and skips the deploy, the alias has not moved and A
  keeps answering. Rerun the pipeline after fixing the cause; the same corpus
  and settings resume the build.
- **A failed or killed run after the switch** (`E_DEPLOY_AFTER_SWITCH`, or a
  session lost between the switch and the deploy): no agent answers until B's
  deploy succeeds. Run the same pipeline again, with the same `airgap.env`: the
  deploy passes the rules check now and runs, and the ingest after it finds
  this re-embed published and only re-checks it (`reingest_already_published`
  in the Job log), embedding and building nothing. That holds while the
  `ingest-work` volume is kept: the record of the published re-embed lives on
  it, and with the volume replaced or the record removed the rerun re-embeds
  the whole corpus into another generation and switches to it. Or go back.
  Nothing goes back by itself.
- **Afterwards:** remove `INGEST_REINGEST` from `airgap.env` (the pipeline
  prints the reminder), then `sh scripts/airgap/prove.sh`. The next ordinary
  ingest ends this re-embed (it clears the record of it on `ingest-work`) and
  embeds only added and changed documents. While `INGEST_REINGEST` stays set
  after the re-embed published, an ingest of the same corpus re-checks and
  embeds nothing (while `ingest-work`, which holds that record, is kept), and
  one with a changed corpus refuses (`INGEST_REINGEST
  (--reingest) is still set, and the re-embed it asked for is published …`),
  before any write. To re-embed everything again on purpose later, run one
  ordinary ingest first, then the one with `INGEST_REINGEST=true`.
- **With `splunk_search`, a GitLab read or a z/OS tool listed:** when the gateways and the bridge are
  Ready, run `oc -n "$NAMESPACE" rollout restart deploy/rag-agent`, and check that the log line
  `tool_research_catalogue` has `tools` equal to `listed`. The agent reads their tool lists only at its start.
- **Do not move a manual to another folder before or during the re-embed:** its labels make another
  revision, and the build refuses to finish after embedding everything. Retire it and add it again afterwards.
- **With `DENSE_QUANTIZATION` set** ([dense quantization](deploy.md#dense-quantization)):
  the re-embed creates B's generation in the key's form, one build with no second
  generation for the form; a held candidate is already in that form (the hold logs
  `action: dense_quantization` with `candidate` and its form). A key changed between the
  build and the short step does not stop the switch: the short step switches to the held
  candidate in its own form and logs both forms first, and the next ingest builds the
  key's form by clone and carry (a third generation, nothing embedded). That third
  generation is one more full copy on claims sized for two, and A is then no longer the
  newest superseded build, so the keep rule stops protecting it: to avoid both, set the
  key back to the candidate's form before the next ingest. After a re-point
  (going back, or the forward retry below) to a generation whose form is not the key's,
  set `DENSE_QUANTIZATION` to that generation's form before the next ingest of this
  release, or that run builds and publishes the key's form again; an earlier release
  without the key never reads it.
- **Two generations are kept.** A's generation stays in Qdrant with its own
  contract, protected by the keep rule as the newest superseded build
  (`generations.sh list` marks it `KEEP_N`): the claims hold two full copies
  until it is disposed of ([retained generations](deploy.md#generations-job)).
- **Safety snapshots:** each run that reaches the switch takes one snapshot of
  A's data collection (A's full size) before switching, so every attempt
  interrupted between the snapshot and the switch leaves one more.
  `sh scripts/airgap/generations.sh list` shows them under A's build with
  their sizes on every peer. `generations.sh dispose-snapshots --build-id <A's
  build id>` removes all data snapshots of A, never all but the newest, and it
  refuses while A is the newest superseded build (`KEEP_N`, also with
  `--allow-below-keep`): they stay until A is no longer kept, so size the
  snapshot volume for them.
- <a id="going-back"></a>**Going back** (the pipeline prints this line with A's generation): with no
  ingest Job running, from B's workspace,
  `sh scripts/airgap/retire_legacy.sh --rollback --confirm mainframe_manuals --to <A's generation>`
  (one atomic alias call, only to a generation that served under the alias:
  published, with its build aliases and a readable manifest; through the agent
  pod, or with `--qdrant-url` and a port-forward), then `airgap:deploy` from
  A's workspace. A held or interrupted build that never switched is refused
  (`E_REPOINT_NOT_PUBLISHED`, nothing changed): switch to it with the short
  step instead. In that order: A's
  agent refuses B's generation, so deploying A first stalls its rollout. A's
  pods still running after a failed deploy answer again within seconds of
  the re-point; B's pods answer the fixed 503 from the re-point until A's
  deploy replaces them; B's generation is kept. After going back, A's
  ordinary ingest refuses (`fails verification … operator intervention
  required`) and changes nothing, because the inventory on `ingest-work`
  holds B's records: add documents again after re-upgrading.
- <a id="retrying-after-going-back"></a>**Retrying the upgrade after going back:** B's generation is kept, so point
  the alias forward again, with nothing embedded:
  `sh scripts/airgap/retire_legacy.sh --rollback --confirm mainframe_manuals --to <B's generation>`,
  then `airgap:deploy` from B's workspace; B's next ordinary ingest embeds only
  added and changed documents. While A is live, B's `airgap:deploy` refusal
  (`E_RULES_CHANGED`) names this re-point and every kept generation of B's rules that
  served under the alias (more than one after a `DENSE_QUANTIZATION` change: pick with
  `generations.sh list`); `airgap:pipeline` stops at that same refusal, before its
  ingest stage, and builds nothing, also with `INGEST_REINGEST` still set. Remove
  `INGEST_REINGEST` from `airgap.env` all the same: `airgap:ingest` run directly with
  it while A is live re-embeds the whole corpus into a third generation.
- **Rehearsed** by `tests/test_integration_sim.py` (`sim` job), the previous
  release's code and this checkout against one store, every step above but
  the cluster scripts: `test_upgrade_across_a_rules_change_serves_until_the_switch_and_goes_back`
  (one command) and
  `test_a_held_re_embed_switches_in_a_short_step_and_a_failed_deploy_goes_back`
  (two steps, with a rerun after the switch, the refused re-point to the held
  build, going back, the forward retry and one added document), and
  `test_an_upgrade_with_the_dense_quantization_key_set_builds_once_and_a_key_change_only_carries`
  (`DENSE_QUANTIZATION` set before a held upgrade, changed before the short step and
  twice after it with `INGEST_REINGEST` still set). The publication
  side is pinned in `tests/test_ingest_publish.py`; the scripts' order and refusals in
  `tests/test_airgap_pipeline_sh.py` and `tests/test_airgap_deploy_sh.py`.

<a id="upgrade-without-reingest"></a>
**Upgrade without re-ingest.** When B keeps A's representation (same
`RULES_VERSION_PIN`, embedding model, revision and dimensions, sparse model and
weights: the release notes say so), B serves A's published data as is. The
publication record binds a random build id and a fingerprint of those inputs,
not the release commit. Do not run `airgap:pipeline` for this upgrade: with
`CORPUS_PVC` set it always runs the ingest stage (`--skip-ingest` exists only on
`scripts/airgap/pipeline.sh`). From B's workspace, with A's `airgap.env` values
except `IMAGE_SHA`: leave it empty (B's checkout supplies it) or set B's sha.
`airgap:validate` refuses any other value (`IMAGE_SHA=… does not match packed
MANIFEST sha`) before any change.

```sh
sh scripts/tools/run-task.sh airgap:validate   # go/no-go line below
sh scripts/tools/run-task.sh airgap:load
sh scripts/tools/run-task.sh airgap:deploy
sh scripts/airgap/prove.sh   # last line: "PROVED ..." under its receipt, or "NOT PROVED: stopped at <check>"
```

- **Go/no-go:** `airgap:validate` must exit 0 and print `==> Stored layout:
  <alias> is an alias with a build-bound publication`. Any non-zero exit stops
  the upgrade; validate changed nothing. The line proves the alias and its
  build binding only. That B's representation equals A's rests on the release
  notes, and the agent checks it again at startup, after deploy.
- **After the deploy:** `prove.sh` is the one command for the registry and
  running digests, the agent's completed rollout, the served code, the agent
  pod template against Helm's record, the gateway probe (as `airgap:pipeline`
  runs it) and the smoke ([deploy.md](deploy.md#prove)). It takes its settings
  from `airgap.env`, needs the namespace login that ran the deploy (it starts
  processes in the agent pods and reads Helm's record, which Helm keeps in
  Secrets) and changes nothing. Go on its last line: `PROVED <commit> <release
  identity> code=<tree hash>` stands under the receipt lines to copy out, the
  last two of which say what was not checked and what is left to a person;
  `NOT PROVED: stopped at <check>` follows that check's own message. A rollout
  that is still in progress is not proved: wait for it and run prove again.
  Left to a person, each with its command:

  - Unexpected workloads: `oc -n "$NAMESPACE" get deployments,statefulsets,daemonsets,jobs,cronjobs -o name`, against the workloads this release renders.
  - The Open WebUI pod identity: before the deploy and again after it, `oc -n "$NAMESPACE" get pods -l app=rag-openwebui -o jsonpath='{range .items[*]}{.metadata.name} {.metadata.uid}{"\n"}{end}'`.
  - Sign-in: in a browser, at the Open WebUI Route (no command).
  - A saved chat: in the same browser session (no command).
  - A rating: in the same browser session (no command).
  - The eval session: the commands of [the site eval](eval.md#at-a-site).

- **Names in the model picker:** when the deploy prints a line that starts `Notice: Open WebUI keeps the model
  names`, look at the picker as an ordinary user. If it does not show Rosetta – Low, Rosetta – Medium and Rosetta – High, an admin
  [renames the three once by hand](deploy.md#owui-model-rows); until then they work under their earlier names.
- **Docs Pipe mount lag:** the Open WebUI pod does not roll when the Pipe
  changes, and the kubelet refreshes the mounted Pipe about once a minute. A
  deploy that ends with `FAIL: docs Pipe provisioning refused: mounted docs Pipe
  does not match the repository file` has finished everything except the
  Pipe install: wait about a minute, then re-run `airgap:deploy`. Current releases
  wait up to 180 s automatically and, if the mount is
  still stale, end with `the Open WebUI pod still mounts docs Pipe or
  shared-prompt files that differ from this release` (older releases
  said `a docs Pipe or installer that differs`); the remedy is the same. The
  wait covers the docs Pipe, the shared prompts and both installers. A
  rollback to 2cd8f67d does not wait.
- **Before deploy:** take step 1's snapshot (the only protection against a
  forced re-ingest if data is ever damaged), keep A's workspace and
  `airgap.env` for step 4, and confirm A's image tags are still in the
  registry (registry tag expiry would break step 4). When B moves Open WebUI
  to a new pin, its first start migrates the Open WebUI database one way:
  run the Open WebUI [copy-out](deploy.md#owui-copy-out) right before B's
  `airgap:deploy`.
<a id="upgrade-1274-defaults"></a>
- **Behaviour changes from the answer-quality defaults.** No
  re-ingest. Each change is one `airgap.env` line to keep the old behaviour,
  with no new release ([deploy.md](deploy.md#default-changes-1274) owns the
  details):

  | Setting | New default | Keep the old behaviour |
  |---|---|---|
  | Follow-up anchoring: an identifier-free follow-up is also searched as the previous user message | on | `CHAT_FOLLOWUP_ANCHOR_ENABLED=false` |
  | Characters kept of each prior chat message, as far as the window has room | 60000 (was 4000, and 1000 before that; [deploy.md](deploy.md#default-change-earlier-messages)) | `CHAT_MAX_PRIOR_TURN_CHARS=4000` |
  | Prompt count source | `auto` | `LLM_TOKEN_COUNT_SOURCE=tokenize` |
  | Open WebUI ratings | on wherever the feedback store is on (`FEEDBACK_ENABLED=true`; the store stays opt-in) | `OPENWEBUI_RATINGS_ENABLED=false` |
  | Prompt window (`LLM_MAX_MODEL_LEN`) | 262144 (was 32768) | the served window, e.g. `LLM_MAX_MODEL_LEN=32768` |
  | Hits per answer retrieval | 16 (was 8) | `ANSWER_HIT_LIMIT=8` |
  | Chunks kept per manual (every retrieval, `/v1/search` included) | 5 (was 3) | `RETRIEVE_MAX_CHUNKS_PER_DOC=3` |
  | Coding mode: a request to write, fix, review, convert or explain JCL, REXX, HLASM or (Metal) C takes the complex path and the coding prompt | on | `ANSWER_CODING_MODE_ENABLED=false` (restores the prompts and complexity; the new `c`/`hlasm`/`asm`/`metalc`/`assembler`/`clist` fence handling stays) |
  | Candidate selection: one extra lowest-effort reasoning call per non-identifier answer picks the packed hits from a 40-hit retrieval | on | `ANSWER_SELECT_ENABLED=false` ([deploy.md](deploy.md#default-changes-1368)) |
  | Neighbour expansion: reading-order neighbours of the packed hits (within two pages, at most 16) join the prompt | on | `ANSWER_EXPAND_ENABLED=false` |
  | Pasted images in Open WebUI: Rosetta is declared not image-capable, so a pasted image is refused up front instead of dropped silently (one new Open WebUI variable, `DEFAULT_MODEL_METADATA`) | off | none (the silent drop was the defect); turn images on with `CHAT_IMAGES_ENABLED=true` only after `probe_gateway.py --probe-image` passes ([deploy.md](deploy.md#owui-chat-images)) |

  - **Window:** the 262144 default assumes the reasoning model serves at
    least a 256k window. A site whose model serves less must set
    `LLM_MAX_MODEL_LEN` to its served window (the server's
    `--max-model-len`) before deploying, or answers that fill the larger
    budget are refused by the server.
  - `CHAT_CONDENSE_ENABLED` is retired: remove it from `airgap.env`. Any
    non-empty value is refused; anchoring replaced condensation.
  - **Quota:** where the gateway does not serve `/tokenize`, `auto` adds
    about one short gateway call per answer (a 1-token completion that counts
    the prompt). Confirm the reasoning key's rate limit and quota allow it
    before the upgrade, or keep `LLM_TOKEN_COUNT_SOURCE=tokenize`. Step 0 of
    the [site eval](eval.md#at-a-site) (`probe_gateway.py --probe-count`)
    shows which source this gateway uses.
- **Keep the `ingest-work` PVC.** It holds the ingest inventory; a later
  ingest against the live generation without it refuses ("fails verification
  … operator intervention required").
- Qdrant should not restart when its image and values are unchanged; the agent
  rolls to B's image.
- Rehearsal (2026-11-15, Kind, 2cd8f67d to 419625a5, upgrade, rollback and
  re-upgrade): validate 1 s, load 17 s, deploy about 30 s. Alias, points,
  publication record, claims and the Qdrant pod were unchanged at every
  step, and no ingest Job ran.

Deploy refuses before any cluster change when the chart or any registry image is
not the packed one (`deploy.md` image identity), then checks the running
`imageID`s. The agent's startup refuses an incompatible or pending existing
representation by design; that is a staged recovery (step 5), not a rerun.
Repeating the same candidate is supported and must leave identical digests.

**4. Rollback (compatible software/config only).** Run the previous approved
bundle A from its own workspace and its own `airgap.env`
(`airgap:deploy`, same namespace). The deploy itself never rolls data back
and never edits PVCs (`deploy.md` lifecycle notes). Rollback is valid only if
the data representation A expects is the one the target holds; otherwise use
step 5. Never combine A's assets with B's checkout. The one exception is a
manual operator step: when B's Open WebUI migrated its database, run the Open
WebUI [restore](deploy.md#owui-restore) before A's `airgap:deploy`; A's Open
WebUI cannot start on B's database.

**5. Data recovery or rebuild (explicit, downtime recorded).**

- Alias-published generation intact: re-point the serving alias to the
  retained previous generation (`ingest.md` publication contract); verify with
  exact queries and the agent `/healthz`. Retired generations and safety
  snapshots stay until the operator accepts. First run the read-only
  [generations listing](ingest.md#retained-generations): **never re-point
  to a build it shows as `retiring` or `retired`** (a `retiring` build is
  mid-disposal and its references already read 404; a `retired` one has no
  data). Pick a `retained` build instead; when a disposal is left
  `retiring`, finish it by rerunning the same command
  ([data disposal](ingest.md#data-disposal)) rather than moving the alias,
  and when no `retained` build is left, rebuild from the protected originals
  (next item). The agent's serving gate does not check tombstones yet
  (planned with administrative rollback); no disposal step moves the
  serving alias, so only a manual re-point can reach that case.
- Lost/corrupt storage on one peer: no improvised stop/wipe/start (see above).
  The supported path today is a fresh rebuild from protected originals with
  accepted downtime: provision clean claims, `airgap:pipeline` with
  `CORPUS_PVC`, then step 0 verifier and step 6 acceptance. Peer replacement and
  distributed snapshot restore stay open.

**6. Acceptance after any of the above.**

```sh
python3 scripts/verify_placement.py --production --peer-url ...   # 6/3/2, three peers
sh scripts/airgap/prove.sh   # from the workspace of the release now serving
```

A release whose checkout has no `prove.sh` runs `sh scripts/tools/run-task.sh
airgap:smoke` instead. Then exact reads on every peer (not only the verifier
verdict), the documented user-experience checks, and record downtime, the
`PROVED` line with its receipt (commit, release identity, registry digests,
agent pods, code tree hash, Helm revision, seconds, what was not checked;
without `prove.sh`: the bundle SHA and the `==> registry image verified`
lines) and snapshot checksums in the approved venue.

**Qdrant version upgrade.** Follow
[qdrant-version-upgrade](../.agents/skills/qdrant-version-upgrade/SKILL.md):
storage compatibility holds for one minor version, so step one minor at a time
(latest patch of each), SDK first, snapshot first (step 1), at most one peer
unavailable at a time (RF3 permits a rolling upgrade; wait for full shard
recovery between peers), and confirm every peer reports the target version.
There is no supported downgrade of data written by a newer minor: rollback of
the Qdrant image alone is not a recovery plan; restore the pre-upgrade snapshot
into a clean cluster instead. The vendored chart/image pin changes only in a
dedicated pin-bump PR.

**PVC expansion.** Preconditions: the StorageClass sets
`allowVolumeExpansion: true` and the backing storage has the capacity. Patch
each claim (`$KC -n "$NS" patch pvc qdrant-storage-qdrant-N -p '{"spec":{"resources":{"requests":{"storage":"<new>"}}}}'`
and `qdrant-snapshots-qdrant-N` likewise), wait for `FileSystemResizePending` to clear
(a pod restart may be needed), then align `persistence.size` /
`snapshotPersistence.size` for the next upgrade. The StatefulSet
`volumeClaimTemplates` are immutable, so the template change needs
`$KC -n "$NS" delete statefulset qdrant --cascade=orphan` before the next
`helm upgrade` (pods and claims are kept). Claims are never shrunk.

**Not exercised by this repository.** Everything above is documented procedure
plus the hermetic checks named in it; no OpenShift or site run of the
snapshot, off-cluster copy, restore, rollback, Qdrant minor upgrade or PVC
expansion has been recorded for it. Each needs a live rehearsal in the
approved venue (site) before the corresponding operation is enabled.

<a id="upgrade-from-a-legacy-flat-collection-issue-1070"></a>
#### Upgrade from a legacy flat collection

Release d53595e stored the corpus as a plain collection `mainframe_manuals`
(plus `mainframe_manuals__completions`) with no alias. This release serves and
ingests only an alias-published, build-bound corpus, so that layout cannot be
upgraded in place, and this release cannot migrate it (below). Rule (`scripts/airgap/legacy_layout.py check`, aliases read first;
Qdrant 1.19 reports an alias name as an existing collection):

| Stored state | Preflight |
|---|---|
| No Qdrant StatefulSet and no Qdrant Helm release record (fresh install) | pass |
| A Qdrant Helm release record without its StatefulSet | refuse `E_LAYOUT_UNVERIFIED` |
| No alias and no collection `mainframe_manuals` | pass (`empty`) |
| Alias `mainframe_manuals` -> T, and `T__completions` holds a build-bound publication record | pass (`ok`) |
| No alias, but a collection `mainframe_manuals` | refuse `E_LEGACY_COLLECTION`, naming the last release with the migration |
| Alias -> T without a build-bound publication record | refuse `E_UNBOUND_PUBLICATION` |
| Alias -> `mainframe_manuals_d53595e_keep` (after a rollback) | refuse `E_ROLLED_BACK`, naming the last release with the migration |
| Alias -> T bound, but `T__completions` holds no readable representation manifest | refuse `E_NO_CONTRACT` |
| Alias -> T bound, built under other extraction rules than this release's (`rules_changed`) | validate names it and passes; deploy refuses `E_RULES_CHANGED`; the pipeline builds first, except after going back, where both name the forward re-point to this release's kept generation and build nothing ([upgrade across a rules change](#upgrade-across-a-rules-change)) |
| StatefulSet present but no running `rag-agent` pod can read the store, or any read fails | refuse `E_LAYOUT_UNVERIFIED` |

`airgap:validate` (with cluster access) and `airgap:deploy` apply it before
any change (the namespace, Route deletes and both Helm upgrades come after
it), so `airgap:pipeline` stops at stage 1. The check runs inside the running
agent pod (the Qdrant image has no shell client or Python) with that pod's
read-only key, and prints only the state code (for `rules_changed` also the live
generation's name and rules version).

**The migration is retired.** The stages that moved this layout to an
alias-published generation (`retire_legacy.sh --stage copy`, `--stage retire`,
`--space-verified`, `--no-keep-ok`, and `--rollback` without `--to`, which
pointed the alias at the kept copy `mainframe_manuals_d53595e_keep`) are
retired by [ADR-0021](adr/0021-retire-flat-collection-migration.md). Each
refuses before any cluster call, and the preflight refuses the plain
collection and the rolled-back state, with one fixed remedy: the last release
with the flat-collection migration is 5bdf0ece; run it from that release's
workspace by its runbook, then upgrade from there. A direct upgrade is
supported from release 2cd8f67d or later, whose stored corpus is an
alias-published generation. Going back across a rules change,
`retire_legacy.sh --rollback --confirm mainframe_manuals --to <generation>`,
stays ([upgrade across a rules change](#upgrade-across-a-rules-change)).

The preflight cases are in `tests/test_airgap_deploy_sh.py`,
`tests/test_airgap_validate_sh.py` and `tests/test_airgap_pipeline_sh.py`;
the refusals and the re-point are in `tests/test_airgap_retire_legacy_sh.py`.

#### Ownership and linkage

Live acceptance of Qdrant topology/placement and recovery, measured capacity
and cross-environment delivery are still open; the procedures above are not
site-rehearsed.
Publication and data integrity are owned by [ingest.md](ingest.md#publication-contract).
Site qualification (peer→pod→worker layout, failure domains, storage
headroom, measured failover/resync/restore) is recorded in the approved
venue with private details kept out of git; three loopback containers
prove distributed software behavior only.

<a id="retire-and-delete"></a>
### 5.5 Retire documents and delete vectors

This is the operator procedure for taking documents out of search, and for
removing their stored vectors. The rules behind it are owned elsewhere: the
retirement rules in [ingest §9](ingest.md#9-orchestration-run_ingestpy-inventorypy)
("Corpus deletions are NOT swept"), the kept generations in
[retained generations](ingest.md#retained-generations), the delete of one
generation in [data disposal](ingest.md#data-disposal), and the site launcher
in [deploy](deploy.md#generations-job).

Two outcomes are different, and each step says which one it reaches:

- **Not served:** no search, answer or source listing returns the document.
  Paths 1 to 3 reach this. There is no outage.
- **Not stored:** no Qdrant file on the cluster holds the document's text.
  Path 5 reaches this, and it takes more runs than Path 1.

**Choose the path:**

| You want to | Path |
|---|---|
| Stop serving a whole document | 1 |
| Stop serving one revision; a newer revision of the same document id comes from another folder or other labels | 2 |
| Replace a document by a changed file at the same path, or by a PDF reissued at the same path under a new form number | 3 (an ordinary run, no key) |
| Free the storage of old generations and their snapshots | 4 |
| The document must be gone from storage too | 1 or 2, then 5 |

Never just delete a file from the corpus volume and run ingest: the run
refuses (see refusals below) and you must recover first.

#### The checks

Run these from the bastion. They use the agent's own API inside the agent pod,
as `airgap:smoke` does; they read only.

**Check S (sources).** Lists the documents of the serving build: id, revision
and stored chunk count. Give a document id to list only that document, or
nothing to list all.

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

**Check Q (search).** Searches for a few words that only this document
contains and counts the hits that come from it. Use words, not a whole
paragraph, and keep them out of tickets.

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

`airgap:smoke` is not a substitute: it prints only a hit count, and any
query has hits in a non-empty corpus.

**Check G (generations).** `sh scripts/airgap/generations.sh list` prints every
build with its phase (`LIVE`, `RETAINED`, `RETIRED`, `SEALED`,
`NOT_MANAGED`), point count and snapshots.

A check right after a switch can still see the old build for up to
`REPRESENTATION_CACHE_TTL_S` (5 s by default). Wait that long first.

<a id="retire-index-build"></a>
**The index build in every run that writes.** With `INGEST_DEFER_OPTIMIZERS` on
(the default; [deferred optimizers](deploy.md#deferred-optimizers)), a run that
writes a new generation turns that generation's Qdrant optimizers off before its
first write and logs `"action":"optimizers"` with `"result":"deferred"`. After
its writes it turns them back on and waits, in the stage `index_build`, until the
indexes are built; nothing is held or switched before that. The wait ends with a
line `"action":"index_build"` with `"ready":true` and `waited_s`. On a large corpus
it can take up to two hours, with an `"action":"index_build"` line with
`"result":"waiting"` once a minute: the run is not hung. A run that only finds its
build already live (`already_live`) and the run that goes on after a hold write
nothing and log neither line.

#### Path 1: stop serving a whole document

1. **Record the state before.** Run Check S with no id and keep the output.
   Run Check Q for the document. Expected: a `SOURCE` line for it, and
   `FROM <doc> N` with N above 0.
2. **Move the file out of the corpus volume.** Do not run ingest yet.
3. **Set the retirement for one run.** In `airgap.env`:
   `INGEST_RETIRE_DOCS=<doc id>` (a comma or a newline between several).
   Run `sh scripts/tools/run-task.sh airgap:ingest`. Expected in
   `oc -n "$NAMESPACE" logs job/ingest`: a line with `"action":"publish_retire"`
   and `"removed":{"<doc id>":1}`, then a line with `"action":"publish"` naming the
   new `physical`, the `previous` one and a `safety_snapshot`. Before the
   `publish` line come the `optimizers` and `index_build` lines
   ([index build](#retire-index-build)). The Job
   completes. When nothing else changed, no document is read or embedded again.
4. **Remove `INGEST_RETIRE_DOCS` from `airgap.env`.** Left set, the next run
   refuses with `has no approved history`.
5. **Check.** Check S for the document: `TOTAL 0`. Check S with no id: every
   other document has the same revision and chunk count as in step 1. Check Q:
   `FROM <doc> 0`.
6. **Run the next ordinary ingest** (`airgap:ingest` with no key). Expected: a
   `"action":"publish"` line with `"result":"already_live"`; nothing is written.

**Warning: a file put back comes back.** When the file of a retired document
returns to the corpus folder (a restored backup, a folder copied again), the
next ordinary ingest reads it and serves it again; nothing is refused. The run
that makes that generation live logs one `WARNING` line with
`"action":"retired_document_returned"` (fields `path`, `doc_id`, `alias` and
`physical`) per such document, and its `"action":"publish"` line carries
`retired_returned` with the count when it is not zero. A run that stops before
the switch says nothing, and the done line does not carry the count. Limits
(the publication rules of the [ingest guide](ingest.md) state them): a retired revision whose document still serves
another revision is not a return, and without the progress log's retired records
nothing is reported. Keep the file out of every copy of the corpus, search each
ingest log for `retired_document_returned`, and run Check S for the document
after any restore.

**Take-back.** Before the switch: add `INGEST_HOLD_BEFORE_SWITCH=true` in step 3.
The run builds and verifies the new generation, logs `"action":"publish_held"` and
does not switch; Check S still lists the document. To go on, remove the hold
key (keep the retirement) and run again: the log then has one
`"action":"publish"` line with `"staging_mode":"sealed"` and no `publish_retire`
line (the removal ran in the held run); continue at step 4. To abandon, remove `publish-<alias>.json` (see recovery below), put the
file back and run an ordinary ingest: nothing changes. The held build stays,
listed as `SEALED` by Check G, and no command of this release removes it. It
holds the text of every document it was built with (a copy of the serving
generation; for a [rules-change rebuild](#retire-in-a-rules-change-rebuild), every
document that run read), so Path 5 cannot finish for any of those documents
while it exists. After the switch: put
the file back and run an ordinary ingest with no key; the document is read and
embedded again and served as before. Do not go back by re-pointing the alias
with `retire_legacy.sh --rollback`: the document is served again, but every
ordinary ingest then refuses it as residue, and a new retirement refuses with
`has no approved history`; only re-pointing forward to the retiring generation
clears it.

**Not removed by this path:** the previous generation and its safety
snapshot (both still hold the document, and both are rollback points), the
build control records (the document id, title, revision and checksum, never its
text), the inventory record (now `retired`), and the document's text inside
the new generation's own Qdrant files (Path 5).

#### Path 2: stop serving one revision

Use this when a document id was published from one folder (or with one set of
labels) and a newer revision of it now comes from another. Two revisions of one
document id cannot be in the corpus at the same time: the run refuses with
`revision collision` before any write.

1. Run Check S for the document. Copy the old revision exactly: the text after the
   document id on its `SOURCE` line, for example `ibm|z/os|3.1|<sha256>`.
2. Move the old file out and place the new file in its folder.
3. Set `INGEST_RETIRE_DOCS=<doc id>@<old revision>` and run `airgap:ingest`.
   Quote the value in `airgap.env` when the revision has spaces. Expected: as in
   Path 1 step 3; the new revision is read and embedded.
4. Remove the key. Check S for the document: one `SOURCE` line, the new revision.
   (Check Q cannot tell two revisions of one id apart.) Then run the next
   ordinary ingest as in Path 1 step 6.

A wrong revision refuses with `names unapproved revision(s) [...]: approved
revisions are [...]`; the message lists the right one. When the ingest inventory
on `ingest-work` was lost, also set `INGEST_AUTHORIZE_FROM_CATALOG=true` for that run
(the log then has `"action":"retire_authorized_from_catalog"`; rules in
[ingest §9](ingest.md#9-orchestration-run_ingestpy-inventorypy)).

**Take-back.** Swap the files back (the old file in its old folder, the new
one out) and retire the new revision in one run: `INGEST_RETIRE_DOCS=<doc
id>@<new revision>`, the revision copied from Check S. Check S then shows the
old revision again. Putting both files in the corpus refuses with `revision
collision`. What is not removed: as in Path 1.

#### Path 3: replace a document in place

A changed file at the same path, or a PDF at the same path that now prints a
new form number, needs no key: run an ordinary ingest. The old revision (or the
old document id) is removed in the same run. Check S shows only the new one.
What is not removed: as in Path 1.

<a id="retire-in-a-rules-change-rebuild"></a>
#### Retire in a rules-change rebuild

After an upgrade across a rules change
([upgrade across a rules change](#upgrade-across-a-rules-change)), every document is
read and embedded again in one forced rebuild (`INGEST_REINGEST=true`). That
rebuild copies no point of the serving generation
([what the rebuild copies](ingest.md#rebuild-copy)). To retire a document at the
same time, move its file out and set `INGEST_RETIRE_DOCS` in the same run.

- **Before the upgrade**, run Check S and Check Q with the release still running:
  after the upgrade the agent does not start until the rebuild has switched (it
  refuses the old generation with `agent refuses a reembed_required collection`).
- **Expected in the Job log:** `"action":"rebuild_copy"` with `"result":"skipped"`,
  `"action":"publish_stage"` with `"mode":"uncopied"`, `"action":"publish_retire"`
  with `"removed":{"<doc id>":1}`, and the `"action":"publish"` line with
  `"staging_mode":"uncopied"`, with the `optimizers` line after `publish_stage` and
  the `index_build` lines before `publish` ([index build](#retire-index-build)).
  Then do Path 1 steps 4 to 6.
- **The new generation never holds the retired text.** Path 5 needs one more
  generation after it, not two.
- **A file missing, moved or relabelled and not retired** refuses before the rebuild embeds or
  writes anything ([refused before embedding](#refused-before-embedding)): correct it and run
  again. The check at the end stays, and a build that an earlier release left refused by it is
  still recorded: it refuses with
  `representation migration incomplete: 1 completion marker(s) remain under another
  contract (e.g. <doc id>@<revision>)`, not with `unmarked residue`. Search keeps
  serving the old generation. The refused staging holds only the documents the run
  read. The refusal comes before the index build: the staging is left with its
  optimizers off and the state file holds `uncopied` and `deferred_optimizers`. Recover as below. To put the file
  back, restore it and run the rebuild again. To retire the document instead, also
  delete the refused staging and its `__completions` companion by hand first (Path 5
  step 6), then run the rebuild with the retirement: without that delete the rerun
  refuses again with `staging '<name>' exists from an unrecorded unfinished build:
  refusing to reuse or overwrite it` (with the state file left in place: `for
  different retirements`).
- **Hold and go on:** with `INGEST_HOLD_BEFORE_SWITCH=true` the rebuild logs
  `"action":"publish_held"`. Run it again without the hold key (keep
  `INGEST_REINGEST` and the retirement): one `"action":"publish"` line with
  `"staging_mode":"sealed"`.
- **Hold and abandon:** remove `publish-<alias>.json`, put the file back and run the
  rebuild again with `INGEST_REINGEST=true` and no retirement. An ordinary run
  refuses with `extraction-rules mismatch`. The held build stays `SEALED`; its data
  holds the documents that run read, not the retired one.
- **Going back to the earlier release** over a rebuild that stopped or was refused
  before its seal: that release refuses the state file with `unrecognized publish
  state`, and its Check G says `sidecar unreadable`. Finish the rebuild with this
  release, or abandon it: remove the state file, then delete the staging by hand
  (Path 5 step 6). A held rebuild is past its seal, so that refusal is over; the
  earlier release, whose rules differ, then refuses its state file with `for
  different inputs` (the table below), and [going back](#going-back) has the rest.

#### Refusals and recovery

Each refusal fails the ingest Job. The last line of the Job log is the fixed
message. Search keeps serving the same build.

| Last log line contains | Meaning | Do |
|---|---|---|
| `refused_before_embedding: this run could not be published, so nothing was embedded or written: ...` | The run could already tell at its start that its end would refuse | [Refused before embedding](#refused-before-embedding) |
| `unmarked residue detected ... refusing cutover without an explicit approved removal ... alias untouched` | A published document is missing from the folder and no retirement names it | Recover (below), then either put the file back or retire it |
| `publish state records staging '...' for different retirements` or `for different inputs` | An earlier refused run is recorded, and this run's inputs differ | Recover (below) |
| `--retire-doc '<doc>' has no approved history` | Unknown id, already retired, or the key was left set | Check the id with Check S; clear the key |
| `retired document(s) [...] still present in the walked corpus` | The file is still in the folder, perhaps read under a new number by this release | Move the file out; if only its number changed, drop the flag: the rebuild replaces the document |
| `names unapproved revision(s)` | Wrong revision | Use the revision the message lists |
| `INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS` (before the Job starts) | The catalog key without a retirement | Set both or neither |
| `the new generation's indexes were not built in time; nothing was deleted and the alias did not move: run the ingest again` (after `"action":"index_build"` with `"ready":false`) | The index build passed its two-hour bound | Run the same ingest again, keys unchanged, state file in place: it waits again and reads or embeds nothing again |
| `representation migration incomplete: N completion marker(s) remain under another contract (e.g. <doc>@<revision>)` | A [rules-change rebuild](#retire-in-a-rules-change-rebuild) found a served document that is missing from the folder and not retired | Recover (below), then put the file back and run the rebuild again. To retire it in the same rebuild instead, also delete the refused staging and its `__completions` companion by hand (Path 5 step 6) before the rerun, which otherwise refuses with `staging '...' exists from an unrecorded unfinished build` |

The residue, index-build and rebuild refusals write a staging generation and
record it; the others refuse before anything is written. None changes the
serving build.

**A run that stopped while it wrote** (killed, or refused before its index build,
such as the rebuild refusal above) leaves the staging with its optimizers off and
the state file holding `deferred_optimizers` (the file is then version 3). Run
the same ingest again with the state file in place: it logs
`"action":"publish_resume"`, turns the optimizers back on in `index_build` and
goes on; the value leaves the state file at the end of `index_build`. Until then an
earlier release refuses the state file with `unrecognized publish state`; a held
candidate is past its index build and does not block it.

<a id="refused-before-embedding"></a>
**Refused before embedding.** Before its first embedding request and before its first write the
ingest looks for what would make its end refuse. It then stops with `refused_before_embedding`.
Search keeps serving the same build. The Job log holds one `"action":"refused_before_embedding"`
line per reason, above the last line; read them with `$KC -n "$NS" logs job/ingest`. Each names the
document or file, and `do` says what to change. Correct all of them, then run the same ingest again.

| `reason` | Meaning | Do |
|---|---|---|
| `not_in_folder` | A served document (`doc_id`, `source_rev`, and `stored_from` where the inventory knows the file) has no file with its bytes in the folder | Put the file back, or retire the document in this run with the `INGEST_RETIRE_DOCS` line the text gives |
| `other_labels` | The file is in the folder (`path`), but now reads as another revision (`source_rev_now`): it was moved to a folder that gives it another vendor, product or version, or these labels were changed | Move it back or give the old labels. To keep the new place, retire the stored revision in this run with the line the text gives: the run stores the document under its new labels |
| `file_refused` | A file cannot be opened, has a name that cannot be a document id, or is over a bound (`error_type`, `error`) | A file that could not be read (no `error`): run the same ingest again first, a file share can fail for a moment. Otherwise correct or replace the file, change the bound, or take the file out of the folder |
| `settings` | The collection distribution values do not fit together or name too few peers | [Collection policy](deploy.md#collection-policy) |

**Check the folder first.** When ten or more served documents, or more than half of them, are not in the
folder as stored, the last line and the `do` of each say `first check that the document folder is
mounted and complete`. Do that before anything else, and retire nothing while files are missing by accident:
a retired document is no longer found.

The text gives `INGEST_RETIRE_DOCS='<document id>@<revision>'` as `airgap.env` takes it: keep the single
quotes, the revision holds `|`. The value holds one entry per document, separated by commas: with several
lines, join their entries inside one pair of quotes. For a revision with letters outside ASCII, copy the
document id and the revision from Check S, since the log shows such letters as codes. A revision with a comma, a
quote, a backslash (a label with `|` has one), `*` or `?` cannot be retired by itself: the text then gives the
whole document, with every file of it out of the folder for that run. Where `do` also names
`INGEST_AUTHORIZE_FROM_CATALOG=true`, the inventory does not know the revision and the run needs both keys.
Clear both after the run.

When `do` ends with `An unfinished build is recorded: abandon it first`, an earlier run had begun a
build: remove it as described next. For a rules-change rebuild that is run again with a retirement,
also delete the unfinished generation and its `__completions` companion by hand (Path 5 step 6).

A run that passes can still be refused at its end, for what only the build shows: a document without
text, a bound on passages, a copy of a shard that is not active.

**Recover after a refused run.** Remove the recorded build: delete
`job/ingest` (once it is Failed), start a pod that mounts the `ingest-work` claim, delete
`publish-<alias>.json` from it, delete the pod
([adding documents](#adding-documents) has the same steps), then run again with
the files and keys you want. The refused staging stays: Check G lists it as
`NOT_MANAGED` with `NO_RECEIPT`. It holds a full copy of the corpus, the
missing document included (after a rules-change rebuild: only the documents
that run read), and Path 5 removes it.

#### Path 4: free the storage of old generations

Each publish keeps the generation it replaced and a safety snapshot of it.
Disposal deletes one named old build at a time. It never waits for a running Job: while
`job/ingest` or an earlier `job/generations` has not finished, `generations.sh`
refuses before any change; run it again once that Job has ended.

1. Check G. Pick a `RETAINED` build that the line does not mark
   `protected`. The newest retained build is always protected (`KEEP_N`,
   keep at least 1).
2. Snapshots only (no outage): `sh scripts/airgap/generations.sh dispose-snapshots
   --build-id <uuid>` prints the plan; add `--execute` (and `--recovery-ref
   <ticket>`). Expected: `DONE deleted N data snapshot(s) ... 0 data snapshots of the
   named builds remain`. The build stays a rollback point.
3. The whole build: `sh scripts/airgap/generations.sh dispose --build-id <uuid>`
   prints the plan and `PLAN DIGEST <digest>`. Then run it again with
   `--execute --plan-digest <digest> --recovery-ref <ticket>`. **Outage:** the
   agent is held at 0 replicas while the Job runs and is restored after it
   ([launcher](deploy.md#data-disposal-launcher)). Expected: lines `S1` to `S5`,
   then `DONE build <uuid> is retired: <collection>, its data build alias and its
   snapshots are gone; <collection>__completions, its control alias and the
   tombstone are kept`. A rerun prints `ALREADY RETIRED ... nothing to do`.
4. Check G: the build is `RETIRED` with a `TOMBSTONE retired` line, no points
   and no snapshots. Check S and Check Q work as before: the agent is back.
5. Run the next ordinary ingest: `already_live`, nothing written.

Refusals (the Job log line starts `FAIL:` and ends `nothing changed`, or
`nothing deleted` for `dispose-snapshots`):
`E_NOT_DISPOSABLE: <uuid> (KEEP_N)` for the newest retained build, also with
`--allow-below-keep`; `(LIVE)` for the serving build; `(NOT_RETAINED)` for a
`SEALED` held build. The other codes are in [data disposal](ingest.md#data-disposal).

**Take-back.** Before `--execute`: nothing has changed. After it: none. The
deleted build cannot come back from the cluster, and going back to it refuses
with `E_REPOINT_TARGET: the build aliases of <collection> name another
collection; nothing changed`. An interrupted disposal is finished by running
the same `--execute` command again; after one that was killed outright, first remove its
[change lock](deploy.md#change-lock) with the command that the refusal shows.

**Not removed by this path:** the build's control collection (completion
markers and the source catalog: document ids, titles, revisions, checksums,
counts; never text), its control snapshots, the tombstone and the audit
records beside the inventory.

#### Path 5: gone from storage too

A retirement builds the new generation as a copy of the serving one and then
deletes the document's points from the copy. Qdrant keeps the deleted text in
that generation's own files (its write-ahead log and payload pages), and in any
snapshot taken of it, although no search reaches it. Every older generation
still holds the document as points. So the text is gone from storage only when
the retiring generation and every generation built before it are disposed of.
With keep 1 the newest retained build cannot be disposed of, so two more
generations must be built after the retirement. A retirement in a
[rules-change rebuild](#retire-in-a-rules-change-rebuild) is the exception: that
rebuild copies no point of the serving generation, so its new generation never
holds the retired text and one more generation is enough.

The generations built in this path must be copied through the points API, which
copies only the points that exist. A server-side copy (`INGEST_COPY_SERVER_SIDE=true`)
copies each shard as Qdrant stores it, deleted text included
([server-side copy](ingest.md#server-side-copy)), so it carries the retired text
into the new generation.

1. Finish Path 1 or 2. Write down the `BUILD` line of Check S from Path 1
   step 5: that is the retiring build.
2. Remove `INGEST_COPY_SERVER_SIDE` from `airgap.env` (or set it to `false`) for
   every run of this path. Put it back afterwards if the site uses it.
3. Build a generation: an ordinary ingest with any other corpus change, or a run
   with `INGEST_REINGEST=true` (a full re-embed; on unchanged rules it starts from
   a copy of the serving generation like an ordinary run, `"staging_mode":"cloned"`).
   An unchanged corpus builds nothing.
4. If step 3 used `INGEST_REINGEST`, run one ordinary ingest without it
   (`--reingest` builds again only after that). Then build one more generation as
   in step 3. Remove the key afterwards.
5. Check G. Dispose of every `RETAINED` build that is not protected (Path 4,
   step 3), one at a time. Only the live build and the newest retained build stay;
   both were built in steps 3 and 4.
6. Delete the abandoned staging collections. This is the one manual delete in
   this guide, and no command of this release does it. Do it only when no ingest
   Job runs and Check G's first line says `sidecar absent`. Take the name from a
   line of Check G that reads `NOT_MANAGED <name> NO_RECEIPT`, never from
   anywhere else. Run, from the bastion (the key is read from the Secret, never
   typed or printed):

   ```sh
   KEY=$(oc -n "$NAMESPACE" get secret <release>-apikey -o jsonpath='{.data.api-key}' | base64 -d)
   oc -n "$NAMESPACE" port-forward svc/<release> 16333:6333 >/dev/null & pf=$!
   sleep 3
   NAME=<name>
   curl -fsS -H "api-key: $KEY" http://127.0.0.1:16333/aliases | python3 -c '
import json, sys
name = sys.argv[1]
hits = [a["alias_name"] for a in json.load(sys.stdin)["result"]["aliases"]
        if a["collection_name"] in (name, name + "__completions")]
print("STOP aliased by: " + " ".join(hits) if hits else "SAFE " + name)
sys.exit(1 if hits else 0)' "$NAME" &&
   for c in "$NAME" "$NAME"__completions; do
     curl -fsS -X DELETE -H "api-key: $KEY" "http://127.0.0.1:16333/collections/$c?wait=true"; echo
   done
   kill "$pf"
   ```

   The alias check runs first. **Safe:** it prints `SAFE <name>`, then each delete
   prints a line with `"result":true`. **Stop:** it prints `STOP aliased by:` and
   the alias names, and nothing is deleted. An alias means the collection is a
   live, retained or held build: never delete it by hand. Report it instead.
   A staging left with its optimizers off is listed and checked the same way (a
   plain `NOT_MANAGED <name> NO_RECEIPT` line; nothing shows the optimizers). The
   recorded staging of a stopped run also prints `SAFE`, because it has no alias
   yet: the rule `sidecar absent` is what keeps it from being deleted.
   Anything other than `SAFE` (a traceback after a wrong key or an unreachable
   Qdrant, or no output at all) also means stop: nothing was deleted; fix the
   cause and run the block again.
   Repeat for each `NOT_MANAGED ... NO_RECEIPT` line. Then run the next
   ordinary ingest: `already_live`.
7. **Finish condition.** Check G must show the retiring build (step 1) and every
   build that finished before it as `RETIRED`, and no `SEALED` and no
   `NOT_MANAGED` line. A retiring build whose `"action":"publish"` line said
   `"staging_mode":"uncopied"` (a rules-change rebuild) may stay; every build that
   finished before it must be `RETIRED`. Anything else means the text is still stored: "not
   stored" is not reached. A `SEALED` line cannot be cleared: no command of this
   release removes a held build that was abandoned (Path 1 take-back).

Measured on a disposable two-peer Qdrant (two shards, two replicas) with
generated documents: with `INGEST_COPY_SERVER_SIDE=true`, the generation built
after the retirement held the retired text in its own files on both peers,
with 0 points of the document. With the key removed in steps 3 and 4, after
step 7 no data collection or snapshot on either peer held the retired text,
and the next ordinary ingest was `already_live`. The same held on a single
peer. Its id and title stay in the control collections (below).

**Still holds the document after Path 5:** a `SEALED` build left by an abandoned
held run (no command removes it); the control records (ids, titles,
checksums); the ingest inventory; Open WebUI chat history and the answer
feedback store (answers that quoted it,
[ADR-0005](adr/0005-answer-feedback-data-boundary.md)); the contextual gist cache
beside the inventory when `CONTEXTUAL_EMBED_ENABLED` was on (append-only,
[ingest §6](ingest.md#6-contextual-prefixes-contextpy)); and any backup or copy of
the corpus volume. Logs hold ids and counts, not text.

#### Evidence

Unit and real-Qdrant tests pin the steps:
`tests/test_ingest_publish.py` (`test_a_removed_text_document_needs_the_retirement_path_and_leaves_the_pdf_alone`,
`test_retirement_only_build_carries_the_retained_documents`,
`test_retire_refusals_mutate_nothing`,
`test_retire_revision_a_while_retaining_and_walking_revision_b_succeeds`,
`test_authorize_from_catalog_retires_a_published_revision_after_inventory_loss`),
`tests/test_integration_sim.py` (`test_revision_scoped_retirement_on_real_server`,
`test_data_disposal_lifecycle_on_real_server`, `test_retained_snapshot_disposal_on_real_server`),
and the launcher against stub `oc` in `tests/test_airgap_generations_sh.py` and
`tests/test_airgap_ingest_sh.py`. No CI lane runs the site launchers on a
cluster.

The steps above were first run through the module commands the site Jobs run,
on a disposable Qdrant with generated documents, at commit `f4069c75`. At commit
`67215718` (the forced rebuild across a rules change copies no point of the
serving generation) these were run again, from a generation built by
`f4069c75`: the rules-change rebuild with a retirement, with a file missing and
not retired, with hold then go on and with hold then abandon; the refusals and
recovery of a refused rebuild, the earlier release over its state file, the hand
delete of its staging (`SAFE`, `STOP`, an unreachable Qdrant); a forced rebuild
on unchanged rules; Path 5 after a rebuild retirement; a retired file put back
(`retired_document_returned`); Check S and Check Q; and the next ordinary run
after each. At commit `5fc9e2cc` (a writing run defers the new generation's
optimizers and waits in `index_build`) these were run again: a first publish;
Path 1 and its next ordinary run; hold then go on; the residue refusal and its
recovery; a run killed with the optimizers off, resumed with its state file, and
with the state file removed, its staging deleted by hand (`SAFE`; the serving
build `STOP`); the index-build refusal, with a lab harness that shortened the
two-hour bound and reported the collection never built, and its rerun, which
embedded nothing; the earlier release over each state file; and the
rules-change rebuild with a retirement and with a file missing. Path 1's other
refusals, Paths 2 to 4, and Path 5 after an ordinary retirement rest on the
`f4069c75` runs.
