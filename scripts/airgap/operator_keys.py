#!/usr/bin/env python3
"""Single-source registry of air-gap operator configuration keys.

Strictly stdlib-only (`python3 -I`-safe): runs on the air-gap bastion without
third-party packages or `rosetta` imports.

Owns the canonical key metadata for every operator key and generates/checks:
- `OPERATOR_ENV_KEYS` in `scripts/airgap/common.sh`
- `TASK_OP_KEYS` and `TASK_<KEY>` bridge lines in `taskfiles/airgap.yml`
- key coverage and section headers in `airgap.env.example`
- key coverage in `tests/fixtures/extension-surface.json`

This file stays the one registry of operator keys; scripts/airgap/tunables.py is where a
new tunable is declared, and each declaration becomes an entry of this one registry
(OPERATOR_KEYS below). `--write` rewrites what a tunable entry generates: the key list in
common.sh, the airgap.env.example block and the chart schema subtree; and the names of the
tools of tool research wherever a file outside Python holds them. The Task bridge
does not carry tunables, so `--write` never touches taskfiles/.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import textwrap
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

try:
    from scripts.airgap import limits_file as _limits_file
    from scripts.airgap import model_config as _model_config
    from scripts.airgap import presets as _presets
    from scripts.airgap import tunables as _tunables
    from scripts.airgap.env_file import ci_only_example_keys
    from scripts.airgap.model_config import RETIRED_KEYS
except ModuleNotFoundError:
    # Run as a file (`python3 -I`): search sibling after stdlib.
    sys.path.append(str(Path(__file__).resolve().parent))
    import limits_file as _limits_file  # type: ignore[no-redef]
    import model_config as _model_config  # type: ignore[no-redef]
    import presets as _presets  # type: ignore[no-redef]
    import tunables as _tunables  # type: ignore[no-redef]
    from env_file import ci_only_example_keys  # type: ignore[no-redef]
    from model_config import RETIRED_KEYS  # type: ignore[no-redef]

# The preflight bounds tables (model_config) that must carry the registry range.
PREFLIGHT_BOUNDS_TABLES = (
    "REASONING_INTEGER_FIELDS", "REQUEST_INTEGER_FIELDS", "INGEST_INTEGER_FIELDS",
    "INGEST_SECONDS_FIELDS", "EMBEDDING_INTEGER_FIELDS", "SITE_EVAL_INTEGER_FIELDS",
    "SITE_EVAL_SECONDS_FIELDS",
)

KeyType = Literal["bool", "int", "float", "enum", "str", "path", "secret-ref"]
KEY_TYPES: tuple[KeyType, ...] = ("bool", "int", "float", "enum", "str", "path", "secret-ref")

VALID_SURFACES: frozenset[str] = frozenset({
    "shell_snapshot",  # scripts/airgap/common.sh OPERATOR_ENV_KEYS
    "task_bridge",     # taskfiles/airgap.yml TASK_OP_KEYS + TASK_<KEY>
    "example",         # airgap.env.example
    "preflight",       # scripts/airgap/validate.sh / common.sh / model_config.py / stage scripts
    "mapper",          # scripts/airgap/map_values.py (with helm_path)
    "chart_env",       # charts/rosetta/templates/*.yaml (with chart_env var names)
    "qdrant_helm",     # charts/qdrant-*.tgz --set-string in deploy.sh / model_config.py --qdrant-sizing
    "tunable",         # scripts/airgap/tunables.py: refusal, chart values, schema and pod env from the entry
})

# Why a key exists (the birth rule; --check refuses an entry without one):
#   site-fact  a fact only the site knows (registry, namespace, endpoints, models, names)
#   interlock  a guard or a security choice the site makes on purpose
#   switch     turns a whole subsystem on or off
#   capacity   sizing, timing and ceilings
#   rollout    a behaviour shipped off (or on) until evidence settles it; the key then goes
#   compat     keeps an older behaviour alive until nothing needs it; the key then goes
#   derived    follows another key when unset; set only where the site differs
# A rollout or compat key also names the evidence that ends it (exit_evidence) and the date
# from which the first release cut reviews it (review_by, YYYY-MM-DD). Nothing is born dead or
# a duplicate: before a new key, say why an existing key, a derived value or a fixed rule
# cannot do the job.
LIFECYCLES: tuple[str, ...] = ("site-fact", "interlock", "switch", "capacity", "rollout", "compat", "derived")
ENDING_LIFECYCLES: tuple[str, ...] = ("rollout", "compat")
# The derived keys that exist; no key is born derived (derive the value from its source key instead).
DERIVED_KEYS: tuple[str, ...] = ("QDRANT_IMAGE", "SERVICEMONITOR_ENABLED", "OPENWEBUI_RATINGS_ENABLED", "ZOS_READ_AUDIT_SECRET_KEY", "ZOS_FTP_HOST_IP", "TOOL_RESEARCH_AUDIT_SECRET_KEY")
_REVIEW_BY = re.compile(r"20[0-9]{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])")


@dataclass(frozen=True)
class OperatorKey:
    name: str
    section: str
    key_type: KeyType
    default: str | int | float | bool | None
    description: str
    surfaces: frozenset[str]
    helm_path: str | None = None
    chart_env: tuple[str, ...] = ()
    min_value: int | float | None = None
    max_value: int | float | None = None
    allowed_values: tuple[str, ...] = ()
    required: bool = False
    deprecated: str | None = None
    ci_rehearsal_only: bool = False
    sensitive: bool = False
    # One of the keys every site sets: listed first in airgap.env.example and `airgap:config show`.
    site_sets: bool = False
    # The key's field in models.yaml (models_file.py), dotted below the model's id. Only a key
    # whose right value follows from the served reasoning model has one (its name, window, output
    # limits, efforts, request form, images, or how much text is packed into its window); never a
    # secret, an address, a platform limit or an ingest key.
    model_field: str = ""
    # The field's form where it is not one value: a list of `model_items`, or a free mapping.
    model_form: Literal["", "list", "mapping"] = ""
    model_items: tuple[str, ...] = ()
    # The birth rule (LIFECYCLES above); empty fails --check, which names what is missing.
    lifecycle: str = ""
    exit_evidence: str = ""
    review_by: str = ""
    # What must hold for the key to act at all, as the code that uses it decides; None: its section's
    # (SECTION_ACTS_WITH). Terms separated by blanks are all needed; the first that fails is the reason shown, so
    # the switch of the whole feature comes first. Of the forms in one term, joined by "|", one is enough:
    #   KEY        on, or set
    #   KEY=a/b    one of these words, or a list that holds one
    #   KEY!a/b    none of these words
    #   KEY>N      above a number, or above a sum of keys (KEY>KEY+KEY)
    acts_with: str | None = None


_BASE = frozenset({"shell_snapshot", "task_bridge"})
_EX = _BASE | frozenset({"example"})
_EX_PRE = _EX | frozenset({"preflight"})
_EX_MAP = _EX_PRE | frozenset({"mapper"})
_EX_CHART = _EX_MAP | frozenset({"chart_env"})
_EX_QDRANT = _EX_PRE | frozenset({"qdrant_helm"})

_SEC_REGISTRY = "Internal registry (push from air-gap, pulled in-cluster)"
_SEC_ANCHORS = "Release trust anchors (docs/deploy.md section 4)"
_SEC_CLUSTER = "Target namespace / cluster"
_SEC_IMAGES = "Images (pack side pins these; see images.txt for the Qdrant pin)"
_SEC_INFERENCE = "Platform inference through LiteLLM (this repo does not host models)"
_SEC_RERANK = "Optional cross-encoder reranker (default off)"
_SEC_GW_KEY = "Gateway API key (LiteLLM, all model legs)"
_SEC_CONTEXT = "Optional ingest: contextual retrieval prefixes (default off)"
_SEC_TRACING = "Tracing (ON by default)"
_SEC_CHAT = "Chat and retrieval behavior"
_SEC_METRICS = "Optional metrics (default off)"
_SEC_NETPOL = "Agent and Qdrant ingress NetworkPolicies (default ON)"
_SEC_FEEDBACK = "Answer-feedback service (ADR-0005, default OFF)"
_SEC_OWUI = "Open WebUI docs front end (ADR-0007, default ON)"
_SEC_TEAM = "Team tools: Splunk gateway (ADR-0015)"
_SEC_TEAM_GITLAB = "Team tools: GitLab gateway (ADR-0014)"
_SEC_ZOS = "Read-only z/OS dataset reads for the Docs chat (pilot; ADR-0012, default OFF)"
_SEC_TOOL_RESEARCH = "Tool-directed research for the Docs chat (ADR-0017, default OFF)"
_SEC_SITE_EVAL = "Scheduled site evaluation (default OFF)"
_SEC_INGEST = "Optional ingest (sh scripts/tools/run-task.sh airgap:ingest)"
_SEC_POLICY = "Collection distribution policy"
_SEC_FORBID = "Forbid list (scripts refuse these)"
_SEC_GW_CA = "Gateway TLS trust bundle"
_SEC_CLI = "CLI / stage controls"
_SEC_PACK = "Bundle packing and transfer"
_SEC_SMOKE = "Smoke and trace verification"

SECTIONS: tuple[str, ...] = (
    _SEC_REGISTRY,
    _SEC_ANCHORS,
    _SEC_CLUSTER,
    _SEC_IMAGES,
    _SEC_INFERENCE,
    _SEC_RERANK,
    _SEC_GW_KEY,
    _SEC_CONTEXT,
    _SEC_TRACING,
    _SEC_CHAT,
    _SEC_METRICS,
    _SEC_NETPOL,
    _SEC_FEEDBACK,
    _SEC_OWUI,
    _SEC_TEAM,
    _SEC_TEAM_GITLAB,
    _SEC_ZOS,
    _SEC_TOOL_RESEARCH,
    _SEC_SITE_EVAL,
    _SEC_INGEST,
    _SEC_POLICY,
    _SEC_FORBID,
    _SEC_GW_CA,
    _SEC_CLI,
    _SEC_PACK,
    _SEC_SMOKE,
    _tunables.SECTION,
)

OPERATOR_KEYS: tuple[OperatorKey, ...] = (
    # --- Internal registry ---
    OperatorKey(
        "INTERNAL_REGISTRY", _SEC_REGISTRY, "str", None,
        "Internal container registry host[/path] pushed by load and pulled in-cluster.",
        _EX_MAP | frozenset({"qdrant_helm"}),
        helm_path="images.agent.repository", required=True,
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "SKOPEO_ARGS", _SEC_REGISTRY, "str", "",
        "Optional extra skopeo flags (e.g. --dest-cert-dir, --dest-authfile, --tmpdir).",
        _EX_PRE,
        lifecycle="site-fact",
    ),
    OperatorKey(
        "INSECURE_REGISTRY", _SEC_REGISTRY, "bool", False,
        "Allow insecure TLS on skopeo copy (--src/dest-tls-verify=false).",
        _EX_PRE,
        lifecycle="interlock",
    ),

    # --- Release trust anchors ---
    OperatorKey(
        "SNEAKERNET_TRUSTED_PUB", _SEC_ANCHORS, "path", "",
        "Plain public-key file outside checkout/bundle verifying upstream release bundles.",
        _EX_PRE,
        site_sets=True, lifecycle="interlock",
    ),
    OperatorKey(
        "SNEAKERNET_GAP_TRUSTED_PUB", _SEC_ANCHORS, "path", "",
        "Plain public-key file outside checkout/bundle verifying gap release bundles.",
        _EX_PRE,
        lifecycle="interlock",
    ),

    # --- Target namespace / cluster ---
    OperatorKey(
        "NAMESPACE", _SEC_CLUSTER, "str", "mainframe-rag",
        "Target OpenShift/Kubernetes namespace (DNS-1123 label, max 63 chars).",
        _EX_PRE, required=True,
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "QDRANT_RELEASE", _SEC_CLUSTER, "str", "qdrant",
        "Qdrant Helm release name, Service name, and apikey Secret prefix.",
        _EX_MAP, helm_path="qdrantRelease",
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "STORAGE_CLASS", _SEC_CLUSTER, "str", None,
        "RWO block StorageClass for Qdrant, OpenObserve, ingest-work, feedback and Open WebUI (NFS refused).",
        _EX_MAP | frozenset({"qdrant_helm"}),
        helm_path="storage.className", required=True,
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "SNAPSHOT_STORAGE_CLASS", _SEC_CLUSTER, "str", "",
        "Optional RWO block StorageClass for Qdrant snapshots (defaults to STORAGE_CLASS; NFS refused).",
        _EX_QDRANT,
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "PULL_SECRET", _SEC_CLUSTER, "secret-ref", "",
        "Optional Kubernetes imagePullSecret name if the namespace cannot pull anonymously.",
        _EX_MAP | frozenset({"qdrant_helm"}), helm_path="pullSecret.name",
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "QDRANT_EXTRA_VALUES", _SEC_CLUSTER, "path", "",
        "CI-rehearsal-only extra Helm -f values file for Qdrant (requires CI_REHEARSAL=1).",
        _EX_PRE, ci_rehearsal_only=True,
        lifecycle="interlock",
    ),
    # A fact of the namespace that every deploy must repeat, so it is not carried by the task command line.
    OperatorKey(
        "QDRANT_OPERATOR_SECRET_ENABLED", _SEC_CLUSTER, "bool", False,
        "The operator, not the Qdrant chart, owns the key Secret (scripts/airgap/qdrant_keys.sh).",
        frozenset({"shell_snapshot", "example", "preflight", "qdrant_helm"}),
        lifecycle="switch",
    ),
    # Likewise a fact of the namespace: which deploy tool writes it.
    OperatorKey(
        "ARGOCD_PROJECT", _SEC_CLUSTER, "str", "",
        "The platform's Argo CD project; set, Argo CD applies the release instead of Helm (ADR-0016).",
        frozenset({"shell_snapshot", "example", "preflight"}),
        lifecycle="rollout",
        exit_evidence="every namespace deploys through Argo CD (the Helm path goes), or none uses its view after a few releases (this key goes)",
        review_by="2027-06-01",
    ),
    OperatorKey(
        "QDRANT_DATA_SIZE", _SEC_CLUSTER, "str", "500Gi",
        "Site sizing override for Qdrant data PVC (Ki/Mi/Gi/Ti; immutable after StatefulSet creation).",
        _EX_QDRANT,
        lifecycle="site-fact",
    ),
    OperatorKey(
        "QDRANT_SNAPSHOT_SIZE", _SEC_CLUSTER, "str", "500Gi",
        "Site sizing override for Qdrant snapshot PVC (Ki/Mi/Gi/Ti; immutable after StatefulSet creation).",
        _EX_QDRANT,
        lifecycle="site-fact",
    ),
    OperatorKey(
        "QDRANT_CPU_REQUEST", _SEC_CLUSTER, "str", "4",
        "Site sizing override for Qdrant container CPU request.",
        _EX_QDRANT,
        lifecycle="capacity",
    ),
    OperatorKey(
        "QDRANT_MEMORY_REQUEST", _SEC_CLUSTER, "str", "16Gi",
        "Site sizing override for Qdrant container memory request.",
        _EX_QDRANT,
        lifecycle="capacity",
    ),
    OperatorKey(
        "QDRANT_CPU_LIMIT", _SEC_CLUSTER, "str", "8",
        "Site sizing override for Qdrant container CPU limit (must be >= request).",
        _EX_QDRANT,
        lifecycle="capacity",
    ),
    OperatorKey(
        "QDRANT_MEMORY_LIMIT", _SEC_CLUSTER, "str", "32Gi",
        "Site sizing override for Qdrant container memory limit (must be >= request).",
        _EX_QDRANT,
        lifecycle="capacity",
    ),
    OperatorKey(
        "INGEST_CPU_REQUEST", _SEC_CLUSTER, "str", "4",
        "Site sizing override for ingest Job CPU request.",
        _EX_MAP, helm_path="ingest.resources.requests.cpu",
        lifecycle="capacity",
    ),
    OperatorKey(
        "INGEST_MEMORY_REQUEST", _SEC_CLUSTER, "str", "8Gi",
        "Site sizing override for ingest Job memory request.",
        _EX_MAP, helm_path="ingest.resources.requests.memory",
        lifecycle="capacity",
    ),
    OperatorKey(
        "INGEST_CPU_LIMIT", _SEC_CLUSTER, "str", "16",
        "Site sizing override for ingest Job CPU limit (must be >= request).",
        _EX_MAP, helm_path="ingest.resources.limits.cpu",
        lifecycle="capacity",
    ),
    OperatorKey(
        "INGEST_MEMORY_LIMIT", _SEC_CLUSTER, "str", "32Gi",
        "Site sizing override for ingest Job memory limit (must be >= request).",
        _EX_MAP, helm_path="ingest.resources.limits.memory",
        lifecycle="capacity",
    ),
    OperatorKey(
        "AGENT_CPU_REQUEST", _SEC_CLUSTER, "str", "250m",
        "Site sizing override for the agent container CPU request.",
        _EX_MAP, helm_path="resources.agent.requests.cpu",
        lifecycle="capacity",
    ),
    OperatorKey(
        "AGENT_MEMORY_REQUEST", _SEC_CLUSTER, "str", "512Mi",
        "Site sizing override for the agent container memory request.",
        _EX_MAP, helm_path="resources.agent.requests.memory",
        lifecycle="capacity",
    ),
    OperatorKey(
        "AGENT_CPU_LIMIT", _SEC_CLUSTER, "str", "2",
        "Site sizing override for the agent container CPU limit (must be >= request).",
        _EX_MAP, helm_path="resources.agent.limits.cpu",
        lifecycle="capacity",
    ),
    OperatorKey(
        "AGENT_MEMORY_LIMIT", _SEC_CLUSTER, "str", "2Gi",
        "Site sizing override for the agent container memory limit (must be >= request).",
        _EX_MAP, helm_path="resources.agent.limits.memory",
        lifecycle="capacity",
    ),

    # --- Images ---
    OperatorKey(
        "IMAGE_SHA", _SEC_IMAGES, "str", "",
        "Full 40-hex packed git SHA used as agent/ingest image tag (defaults to git rev-parse HEAD).",
        _EX_CHART, helm_path="images.agent.tag", chart_env=("IMAGE_SHA",),
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "QDRANT_IMAGE", _SEC_IMAGES, "str", "docker.io/qdrant/qdrant:v1.19.2-unprivileged",
        "Pinned unprivileged Qdrant image reference (must match images.txt).",
        _EX_QDRANT,
        site_sets=True, lifecycle="derived",
    ),

    # --- Platform inference through LiteLLM ---
    OperatorKey(
        "GATEWAY_BASE_URL", _SEC_INFERENCE, "str", "",
        "Shared LiteLLM/vLLM OpenAI-compatible API base URL ending in /v1.",
        _EX_PRE,
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "EMBED_BASE_URL", _SEC_INFERENCE, "str", "",
        "Embedding endpoint base URL (defaults to GATEWAY_BASE_URL).",
        _EX_CHART, helm_path="models.embedding.baseUrl", chart_env=("EMBED_BASE_URL",),
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "EMBED_MODEL", _SEC_INFERENCE, "str", None,
        "Platform embedding model alias served at EMBED_BASE_URL.",
        _EX_CHART, helm_path="models.embedding.model", chart_env=("EMBED_MODEL",), required=True,
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "DENSE_DIM", _SEC_INFERENCE, "int", None,
        "Dense embedding vector dimension matching EMBED_MODEL output.",
        _EX_CHART, helm_path="models.embedding.dimension", chart_env=("DENSE_DIM",),
        min_value=1, required=True,
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "EMBED_MODEL_REVISION", _SEC_INFERENCE, "str", None,
        "Non-blank immutable embedding model/config revision attesting deployed weights.",
        _EX_CHART, helm_path="models.embedding.revision", chart_env=("EMBED_MODEL_REVISION",), required=True,
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "EMBED_MAX_INPUT_CHARS", _SEC_INFERENCE, "int", 0,
        "Largest dense embed input in characters, refused before the call by the agent and ingest (1000..1000000; unset = unbounded).",
        _EX_CHART, helm_path="models.embedding.maxInputChars",
        chart_env=("EMBED_MAX_INPUT_CHARS",), min_value=1000, max_value=1000000,
        lifecycle="site-fact",
    ),
    OperatorKey(
        "LLM_BASE_URL", _SEC_INFERENCE, "str", "",
        "Reasoning LLM endpoint base URL (defaults to GATEWAY_BASE_URL).",
        _EX_CHART, helm_path="models.reasoning.baseUrl", chart_env=("LLM_BASE_URL",),
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "LLM_MODEL_REASONING", _SEC_INFERENCE, "str", "",
        "Designated reasoning model alias (empty keeps answers/chat disabled).",
        _EX_CHART, helm_path="models.reasoning.model", chart_env=("LLM_MODEL_REASONING",),
        site_sets=True, model_field="model", lifecycle="site-fact",
    ),
    OperatorKey(
        "LLM_MODELS_FILE", _SEC_INFERENCE, "str", "",
        "Name of the models*.yaml file beside the operator file that holds the model settings.",
        frozenset({"shell_snapshot", "example", "preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "SETTINGS_PRESET", _SEC_CHAT, "enum", "",
        "One line for a list of measured search and reading settings (docs/deploy.md#settings-preset). A key that you set yourself wins; unset keeps the shipped settings.",
        frozenset({"shell_snapshot", "example", "preflight"}), allowed_values=tuple(_presets.PRESETS),
        lifecycle="switch",
    ),
    OperatorKey(
        "LIMITS_FILE", _SEC_CHAT, "str", "",
        "Name of the limits*.yaml file beside the operator file that changes limits which have no key here (docs/deploy.md#limits-file).",
        frozenset({"shell_snapshot", "example", "preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "GATEWAY_PROBE_MAX_TOKENS", _SEC_INFERENCE, "int", 16,
        "Max tokens used by pipeline.sh gateway readiness probe (1..4096).",
        _EX_PRE, min_value=1, max_value=4096,
        lifecycle="capacity",
    ),
    OperatorKey(
        "LLM_MAX_MODEL_LEN", _SEC_INFERENCE, "int", 262144,
        "Served reasoning model context window in tokens (512..1048576).",
        _EX_CHART, helm_path="models.reasoning.maxModelLen", chart_env=("LLM_MAX_MODEL_LEN",),
        min_value=512, max_value=1048576,
        model_field="window", lifecycle="site-fact",
    ),
    OperatorKey(
        "LLM_RESERVED_OUTPUT_TOKENS", _SEC_INFERENCE, "int", 2560,
        "Output token budget reserved for final answers (128..65536).",
        _EX_CHART, helm_path="models.reasoning.reservedOutputTokens",
        chart_env=("LLM_RESERVED_OUTPUT_TOKENS",), min_value=128, max_value=65536,
        model_field="output.reserve", lifecycle="capacity",
    ),
    OperatorKey(
        "LLM_THINKING_RESERVE_TOKENS_SIMPLE", _SEC_INFERENCE, "int", 8192,
        "Thinking-token reserve for simple prompts (0..65536).",
        _EX_CHART, helm_path="models.reasoning.thinkingReserveTokensSimple",
        chart_env=("LLM_THINKING_RESERVE_TOKENS_SIMPLE",), min_value=0, max_value=65536,
        model_field="reasoning.reserve.simple", lifecycle="capacity",
    ),
    OperatorKey(
        "LLM_THINKING_RESERVE_TOKENS_COMPLEX", _SEC_INFERENCE, "int", 8192,
        "Thinking-token reserve for complex prompts (0..65536).",
        _EX_CHART, helm_path="models.reasoning.thinkingReserveTokensComplex",
        chart_env=("LLM_THINKING_RESERVE_TOKENS_COMPLEX",), min_value=0, max_value=65536,
        model_field="reasoning.reserve.complex", lifecycle="capacity",
    ),
    OperatorKey(
        "LLM_REASONING_EFFORT_SIMPLE", _SEC_INFERENCE, "enum", "medium",
        "Reasoning effort for simple prompts (must be listed in LLM_REASONING_EFFORTS).",
        _EX_CHART, helm_path="models.reasoning.reasoningEffortSimple",
        chart_env=("LLM_REASONING_EFFORT_SIMPLE",), allowed_values=("low", "medium", "high", "xhigh"),
        model_field="reasoning.standard.simple", acts_with="LLM_EFFORT_TRANSPORT=top_level/chat_template", lifecycle="capacity",
    ),
    OperatorKey(
        "LLM_REASONING_EFFORT_COMPLEX", _SEC_INFERENCE, "enum", "medium",
        "Reasoning effort for complex prompts (must be listed in LLM_REASONING_EFFORTS).",
        _EX_CHART, helm_path="models.reasoning.reasoningEffortComplex",
        chart_env=("LLM_REASONING_EFFORT_COMPLEX",), allowed_values=("low", "medium", "high", "xhigh"),
        model_field="reasoning.standard.complex", acts_with="LLM_EFFORT_TRANSPORT=top_level/chat_template", lifecycle="capacity",
    ),
    OperatorKey(
        "LLM_REASONING_EFFORTS", _SEC_INFERENCE, "str", "low,medium,xhigh",
        "Comma-separated ascending subset of low/medium/high/xhigh accepted by the served template.",
        _EX_CHART, helm_path="models.reasoning.reasoningEfforts",
        chart_env=("LLM_REASONING_EFFORTS",),
        model_field="reasoning.efforts", model_form="list", model_items=("low", "medium", "high", "xhigh"), lifecycle="site-fact",
    ),
    OperatorKey(
        "LLM_STREAM", _SEC_INFERENCE, "bool", False,
        "Enable streaming responses from the reasoning LLM.",
        _EX_CHART, helm_path="models.reasoning.stream", chart_env=("LLM_STREAM",),
        lifecycle="switch",
    ),
    OperatorKey(
        "LLM_EXTRA_BODY", _SEC_INFERENCE, "str", "",
        "Optional JSON object merged into every chat completion request (max 4096 chars).",
        _EX_CHART, helm_path="models.reasoning.extraBody", chart_env=("LLM_EXTRA_BODY",),
        model_field="request.extra_body", model_form="mapping", lifecycle="site-fact",
    ),
    OperatorKey(
        "LLM_EFFORT_TRANSPORT", _SEC_INFERENCE, "enum", "top_level",
        "Where reasoning_effort is placed in chat requests (top_level, chat_template, or none).",
        _EX_CHART, helm_path="models.reasoning.effortTransport",
        chart_env=("LLM_EFFORT_TRANSPORT",), allowed_values=("top_level", "chat_template", "none"),
        model_field="request.effort_transport", lifecycle="site-fact",
    ),
    OperatorKey(
        "LLM_TOKEN_COUNT_SOURCE", _SEC_INFERENCE, "enum", "auto",
        "Source for prompt token counting (auto, tokenize, completion_usage, or estimate).",
        _EX_CHART, helm_path="models.reasoning.tokenCountSource",
        chart_env=("LLM_TOKEN_COUNT_SOURCE",), allowed_values=("tokenize", "completion_usage", "auto", "estimate"),
        model_field="request.token_count", lifecycle="site-fact",
    ),
    OperatorKey(
        "REQUEST_DEADLINE_S", _SEC_INFERENCE, "int", 270,
        "Total per-request agent deadline in seconds (0 disables; nonzero must be < ROUTE_TIMEOUT_S, 300 s unset).",
        _EX_CHART, helm_path="requestDeadlineSeconds", chart_env=("REQUEST_DEADLINE_S",),
        min_value=0, max_value=3600,
        lifecycle="capacity",
    ),
    OperatorKey(
        "REQUEST_MAX_CONCURRENT", _SEC_INFERENCE, "int", 4,
        "Max concurrent answer/chat requests per agent replica (0..1000; 0 = unlimited).",
        _EX_CHART, helm_path="requestMaxConcurrent", chart_env=("REQUEST_MAX_CONCURRENT",),
        min_value=0, max_value=1000,
        lifecycle="capacity",
    ),
    OperatorKey(
        "REQUEST_QUEUE_MAX", _SEC_INFERENCE, "int", 4,
        "Max queued answer/chat requests per agent replica (0..1000).",
        _EX_CHART, helm_path="requestQueueMax", chart_env=("REQUEST_QUEUE_MAX",),
        min_value=0, max_value=1000,
        acts_with="REQUEST_MAX_CONCURRENT>0|LLM_MAX_CONCURRENT", lifecycle="capacity",
    ),
    OperatorKey(
        "REQUEST_QUEUE_WAIT_S", _SEC_INFERENCE, "float", 30.0,
        "Max seconds a queued request may wait before 503 (0..300; > 0 while concurrency > 0).",
        _EX_CHART, helm_path="requestQueueWaitSeconds", chart_env=("REQUEST_QUEUE_WAIT_S",),
        min_value=0.0, max_value=300.0,
        lifecycle="capacity",
    ),
    OperatorKey(
        "ROUTE_TIMEOUT_S", _SEC_INFERENCE, "int", 300,
        "Open WebUI Route timeout in seconds (1..3600; above the request deadline; the proxy's 600 s follows above 600).",
        _EX_MAP, helm_path="route.timeoutSeconds",
        min_value=1, max_value=3600,
        lifecycle="capacity",
    ),
    OperatorKey(
        "REQUEST_MAX_BODY_BYTES", _SEC_INFERENCE, "int", 25165824,
        "Largest request body in bytes per agent replica; larger is refused with 413 before parsing (1 MiB..256 MiB).",
        _EX_CHART, helm_path="requestMaxBodyBytes", chart_env=("REQUEST_MAX_BODY_BYTES",),
        min_value=1048576, max_value=268435456,
        lifecycle="interlock",
    ),
    OperatorKey(
        "REQUEST_BODY_BUDGET_BYTES", _SEC_INFERENCE, "int", 134217728,
        "Sum of request bodies in flight per agent replica; excess waits, then 503 (1 MiB..4 GiB; >= REQUEST_MAX_BODY_BYTES).",
        _EX_CHART, helm_path="requestBodyBudgetBytes", chart_env=("REQUEST_BODY_BUDGET_BYTES",),
        min_value=1048576, max_value=4294967296,
        lifecycle="interlock",
    ),

    # --- Optional cross-encoder reranker ---
    OperatorKey(
        "RERANK_ENABLED", _SEC_RERANK, "bool", False,
        "Enable cross-encoder reranking over retrieved candidates.",
        _EX_CHART, helm_path="models.rerank.enabled", chart_env=("RERANK_ENABLED",),
        lifecycle="switch",
    ),
    OperatorKey(
        "RERANK_BASE_URL", _SEC_RERANK, "str", "",
        "Reranker endpoint base URL (defaults to GATEWAY_BASE_URL, then EMBED_BASE_URL fallback).",
        _EX_CHART, helm_path="models.rerank.baseUrl", chart_env=("RERANK_BASE_URL",),
        acts_with="", lifecycle="site-fact",
    ),
    OperatorKey(
        "RERANK_MODEL", _SEC_RERANK, "str", "BAAI/bge-reranker-v2-m3",
        "Cross-encoder reranker model identifier.",
        _EX_CHART, helm_path="models.rerank.model", chart_env=("RERANK_MODEL",),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "RERANK_ENDPOINT_ORDER", _SEC_RERANK, "enum", "score_first",
        "Endpoint probe order for reranking (score_first or rerank_first).",
        _EX_CHART, helm_path="models.rerank.endpointOrder", chart_env=("RERANK_ENDPOINT_ORDER",),
        allowed_values=("score_first", "rerank_first"),
        lifecycle="site-fact",
    ),

    # --- Gateway API key ---
    OperatorKey(
        "GATEWAY_API_KEY_SECRET", _SEC_GW_KEY, "secret-ref", "",
        "Operator-created Kubernetes Secret name holding LiteLLM gateway virtual keys.",
        _EX_MAP, helm_path="gateway.apiKeySecretName",
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "GATEWAY_API_KEY_SECRET_KEY", _SEC_GW_KEY, "secret-ref", "",
        "Shared data-key name inside GATEWAY_API_KEY_SECRET (empty keeps legacy per-leg keys).",
        _EX_MAP, helm_path="gateway.apiKeySecretKey",
        lifecycle="compat",
        exit_evidence="the site states its gateway Secret layout (per-leg keys or one shared key)",
        review_by="2027-02-01",
    ),

    # --- Optional ingest: contextual retrieval prefixes ---
    OperatorKey(
        "CONTEXTUAL_EMBED_ENABLED", _SEC_CONTEXT, "bool", False,
        "Generate per-chunk contextual retrieval prefixes during ingest (changes dense vectors).",
        _EX_CHART, helm_path="ingest.contextualEnabled", chart_env=("CONTEXTUAL_EMBED_ENABLED",),
        lifecycle="switch",
    ),
    OperatorKey(
        "CONTEXT_LLM_BASE_URL", _SEC_CONTEXT, "str", "",
        "Base URL for contextual prefix LLM (defaults to GATEWAY_BASE_URL).",
        _EX_CHART, helm_path="ingest.contextLlmBaseUrl", chart_env=("CONTEXT_LLM_BASE_URL",),
        acts_with="", lifecycle="site-fact",
    ),
    OperatorKey(
        "CONTEXT_LLM_MODEL", _SEC_CONTEXT, "str", "",
        "Model alias for contextual prefix generation (required when CONTEXTUAL_EMBED_ENABLED=true).",
        _EX_CHART, helm_path="ingest.contextLlmModel", chart_env=("CONTEXT_LLM_MODEL",),
        acts_with="", lifecycle="site-fact",
    ),

    # --- Tracing ---
    OperatorKey(
        "OTEL_EXPORTER_OTLP_ENDPOINT", _SEC_TRACING, "str", "",
        "OTLP trace collector URL, empty for bundled OpenObserve, or off/none/false/0 to disable.",
        _EX_CHART, helm_path="tracing.endpoint", chart_env=("OTEL_EXPORTER_OTLP_ENDPOINT",),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENOBSERVE_RUN_AS_ID", _SEC_TRACING, "int", None,
        "Non-root UID/GID/fsGroup for bundled OpenObserve on plain Kubernetes (Kind only; 1..65535).",
        _EX_MAP, helm_path="openobserve.runAsId", min_value=1, max_value=65535,
        lifecycle="interlock",
    ),
    OperatorKey(
        "OPENOBSERVE_RETENTION_DAYS", _SEC_TRACING, "int", 14,
        "Days the bundled OpenObserve keeps traces and metrics; older ones are deleted (3..3650).",
        frozenset({"shell_snapshot", "example", "preflight", "mapper"}),
        helm_path="openobserve.retentionDays", min_value=3, max_value=3650,
        lifecycle="capacity",
    ),
    OperatorKey(
        "OTEL_DEPLOYMENT_ENVIRONMENT", _SEC_TRACING, "str", "",
        "OpenTelemetry deployment.environment resource attribute on emitted spans.",
        _EX_CHART, helm_path="tracing.deploymentEnvironment",
        chart_env=("OTEL_DEPLOYMENT_ENVIRONMENT",),
        site_sets=True, acts_with="OTEL_EXPORTER_OTLP_ENDPOINT!off/none/false/0", lifecycle="site-fact",
    ),
    OperatorKey(
        "OTEL_SERVICE_NAME", _SEC_TRACING, "str", "",
        "Optional OpenTelemetry service.name override (empty keeps per-process defaults).",
        _EX_CHART, helm_path="tracing.serviceName", chart_env=("OTEL_SERVICE_NAME",),
        acts_with="OTEL_EXPORTER_OTLP_ENDPOINT!off/none/false/0", lifecycle="site-fact",
    ),

    # --- Chat and retrieval behavior ---
    OperatorKey(
        "CHAT_MAX_TURNS", _SEC_CHAT, "int", 10,
        "Maximum prior chat messages kept in prompt history (1..200).",
        _EX_CHART, helm_path="models.reasoning.chatMaxTurns",
        chart_env=("CHAT_MAX_TURNS",), min_value=1, max_value=200,
        model_field="history.turns", lifecycle="capacity",
    ),
    OperatorKey(
        "CHAT_MAX_PRIOR_TURN_CHARS", _SEC_CHAT, "int", 60000,
        "Maximum characters kept per prior chat message (200..200000).",
        _EX_CHART, helm_path="models.reasoning.chatMaxPriorTurnChars",
        chart_env=("CHAT_MAX_PRIOR_TURN_CHARS",), min_value=200, max_value=200000,
        model_field="history.turn_chars", lifecycle="capacity",
    ),
    OperatorKey(
        "ANSWER_HIT_LIMIT", _SEC_CHAT, "int", 16,
        "Retrieved hits packed per answer/chat request (1..100).",
        _EX_CHART, helm_path="models.reasoning.answerHitLimit",
        chart_env=("ANSWER_HIT_LIMIT",), min_value=1, max_value=100,
        model_field="evidence.hits", lifecycle="capacity",
    ),
    OperatorKey(
        "RETRIEVE_MAX_CHUNKS_PER_DOC", _SEC_CHAT, "int", 5,
        "Maximum chunks kept per manual across all retrieval endpoints (1..100).",
        _EX_CHART, helm_path="models.reasoning.retrieveMaxChunksPerDoc",
        chart_env=("RETRIEVE_MAX_CHUNKS_PER_DOC",), min_value=1, max_value=100,
        model_field="evidence.per_manual", lifecycle="capacity",
    ),
    OperatorKey(
        "ANSWER_SELECT_ENABLED", _SEC_CHAT, "bool", True,
        "Candidate selection: one lowest-effort reasoning call picks the packed hits from a wider retrieval.",
        _EX_CHART, helm_path="models.reasoning.answerSelectEnabled",
        chart_env=("ANSWER_SELECT_ENABLED",),
        acts_with="ANSWER_SELECT_CANDIDATES>ANSWER_HIT_LIMIT", lifecycle="rollout",
        exit_evidence="the site night's control arm with it off shows no gain over on",
        review_by="2027-02-01",
    ),
    OperatorKey(
        "ANSWER_EXPAND_ENABLED", _SEC_CHAT, "bool", True,
        "Neighbour expansion: append reading-order neighbours of packed hits (within two pages).",
        _EX_CHART, helm_path="models.reasoning.answerExpandEnabled",
        chart_env=("ANSWER_EXPAND_ENABLED",),
        lifecycle="rollout",
        exit_evidence="the site night's control arm with it off shows no gain over on",
        review_by="2027-02-01",
    ),
    OperatorKey(
        "CHAT_FOLLOWUP_ANCHOR_ENABLED", _SEC_CHAT, "bool", True,
        "Anchor identifier-free follow-ups with previous user message.",
        _EX_CHART, helm_path="models.reasoning.followupAnchorEnabled",
        chart_env=("CHAT_FOLLOWUP_ANCHOR_ENABLED",),
        lifecycle="rollout",
        exit_evidence="a site chat evaluation with it on, and the latest-user hazard kept on a case that does not need it off",
        review_by="2027-02-01",
    ),
    OperatorKey(
        "ANSWER_CODING_MODE_ENABLED", _SEC_CHAT, "bool", True,
        "Route mainframe coding requests (JCL/REXX/HLASM/C) to the complex coding prompt.",
        _EX_CHART, helm_path="models.reasoning.codingModeEnabled",
        chart_env=("ANSWER_CODING_MODE_ENABLED",),
        lifecycle="rollout",
        exit_evidence="a coding-off arm result at the site (the key joins the night's arms first)",
        review_by="2027-02-01",
    ),
    OperatorKey(
        "ANSWER_SPL_MODE_ENABLED", _SEC_CHAT, "bool", False,
        "Route Splunk SPL requests and pasted Splunk results over z/OS data to the complex SPL prompt.",
        _EX_CHART, helm_path="models.reasoning.splModeEnabled",
        chart_env=("ANSWER_SPL_MODE_ENABLED",),
        lifecycle="rollout",
        exit_evidence="site SPL evaluation rows with it on and the maintainer's default decision",
        review_by="2027-02-01",
    ),
    OperatorKey(
        "CHAT_IMAGES_ENABLED", _SEC_CHAT, "bool", False,
        "Enable pasted images in Open WebUI temporary chats (requires --probe-image pass).",
        _EX_CHART, helm_path="models.reasoning.chatImagesEnabled",
        chart_env=("CHAT_IMAGES_ENABLED",),
        model_field="images.enabled", lifecycle="switch",
    ),
    OperatorKey(
        "RESEARCH_MODE_ENABLED", _SEC_CHAT, "bool", False,
        "Research mode (ADR-0013): follow-up manual searches for a question at the answer level High.",
        _EX_CHART, helm_path="models.reasoning.researchModeEnabled",
        chart_env=("RESEARCH_MODE_ENABLED",),
        lifecycle="switch",
    ),
    OperatorKey(
        "LLM_IMAGE_TOKEN_RESERVE", _SEC_CHAT, "int", 6144,
        "Prompt tokens reserved per pasted chat image (256..65536).",
        _EX_CHART, helm_path="models.reasoning.imageTokenReserve",
        chart_env=("LLM_IMAGE_TOKEN_RESERVE",), min_value=256, max_value=65536,
        model_field="images.token_reserve", acts_with="CHAT_IMAGES_ENABLED", lifecycle="capacity",
    ),
    OperatorKey(
        "CHAT_IMAGE_MAX_BYTES", _SEC_CHAT, "int", 5242880,
        "Decoded bytes per pasted image at the agent (1024..20971520; browser and Pipe caps stay 5 MiB).",
        _EX_CHART, helm_path="models.reasoning.chatImageMaxBytes",
        chart_env=("CHAT_IMAGE_MAX_BYTES",), min_value=1024, max_value=20971520,
        acts_with="CHAT_IMAGES_ENABLED", lifecycle="interlock",
    ),
    OperatorKey(
        "CHAT_IMAGE_MAX_COUNT", _SEC_CHAT, "int", 3,
        "Pasted images per message at the agent (1..8; browser and Pipe caps stay 3).",
        _EX_CHART, helm_path="models.reasoning.chatImageMaxCount",
        chart_env=("CHAT_IMAGE_MAX_COUNT",), min_value=1, max_value=8,
        acts_with="CHAT_IMAGES_ENABLED", lifecycle="interlock",
    ),
    OperatorKey(
        "CHAT_IMAGE_MAX_PIXELS", _SEC_CHAT, "int", 4194304,
        "Pixels per pasted image at the agent (4096..33554432; the browser downscales to 2048 px).",
        _EX_CHART, helm_path="models.reasoning.chatImageMaxPixels",
        chart_env=("CHAT_IMAGE_MAX_PIXELS",), min_value=4096, max_value=33554432,
        acts_with="CHAT_IMAGES_ENABLED", lifecycle="interlock",
    ),

    # --- Optional metrics ---
    OperatorKey(
        "METRICS_ENABLED", _SEC_METRICS, "bool", False,
        "Serve Prometheus /metrics on agent and enable UWM ServiceMonitor by default.",
        _EX_CHART, helm_path="metrics.enabled", chart_env=("METRICS_ENABLED",),
        lifecycle="switch",
    ),
    OperatorKey(
        "SERVICEMONITOR_ENABLED", _SEC_METRICS, "bool", None,
        "Decouple ServiceMonitor rendering from METRICS_ENABLED (unset follows METRICS_ENABLED).",
        _EX_MAP, helm_path="metrics.serviceMonitor.enabled",
        lifecycle="derived",
    ),

    # --- Agent and Qdrant ingress NetworkPolicies ---
    OperatorKey(
        "AGENT_NETWORK_POLICY", _SEC_NETPOL, "bool", True,
        "Render the rag-agent-ingress (agent HTTP 8080 from approved namespaces) and rag-qdrant-ingress "
        "(Qdrant ports from their clients and peers) NetworkPolicies, and admit to OpenObserve only this namespace.",
        _EX_MAP, helm_path="networkPolicy.enabled",
        lifecycle="interlock",
    ),
    OperatorKey(
        "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES", _SEC_NETPOL, "str", "",
        "Comma-separated DNS-1123 namespace names additionally allowed to reach agent port 8080.",
        _EX_MAP, helm_path="networkPolicy.allowedNamespaces",
        lifecycle="site-fact",
    ),

    # --- Answer-feedback service ---
    OperatorKey(
        "FEEDBACK_ENABLED", _SEC_FEEDBACK, "bool", False,
        "Deploy the rag-feedback StatefulSet for answer feedback (requires AGENT_NETWORK_POLICY=true).",
        _EX_CHART, helm_path="feedback.enabled", chart_env=("FEEDBACK_ENABLED",),
        lifecycle="switch",
    ),
    OperatorKey(
        "FEEDBACK_SECRET", _SEC_FEEDBACK, "secret-ref", "",
        "Operator-created Kubernetes Secret name with data key service-token for rag-feedback.",
        _EX_MAP, helm_path="feedback.secretName",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "FEEDBACK_STORAGE_SIZE", _SEC_FEEDBACK, "str", "10Gi",
        "RWO PVC size for rag-feedback-data (Mi/Gi/Ti).",
        _EX_MAP, helm_path="feedback.storageSize",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "FEEDBACK_RETENTION_DAYS", _SEC_FEEDBACK, "int", 180,
        "Days before expired feedback records are purged (1..3650).",
        _EX_CHART, helm_path="feedback.retentionDays", chart_env=("FEEDBACK_RETENTION_DAYS",),
        min_value=1, max_value=3650,
        lifecycle="interlock",
    ),

    # --- Open WebUI docs front end ---
    OperatorKey(
        "OPENWEBUI_ENABLED", _SEC_OWUI, "bool", True,
        "Deploy the Open WebUI docs front end (default on per ADR-0008; false opts out).",
        _EX_MAP, helm_path="openwebui.enabled",
        lifecycle="switch",
    ),
    OperatorKey(
        "OPENWEBUI_SECRET", _SEC_OWUI, "secret-ref", "",
        "Operator-created Kubernetes Secret name with webui-secret-key and oidc-client-secret.",
        _EX_MAP, helm_path="openwebui.secretName",
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_HOST", _SEC_OWUI, "str", "",
        "Lowercase DNS hostname for the rag-openwebui reencrypt Route (no scheme/path).",
        _EX_MAP, helm_path="openwebui.host",
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_PROVIDER_URL", _SEC_OWUI, "str", "",
        "HTTPS OIDC discovery URL ending in /.well-known/openid-configuration.",
        _EX_CHART, helm_path="openwebui.oidc.providerUrl", chart_env=("OPENID_PROVIDER_URL",),
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_CLIENT_ID", _SEC_OWUI, "str", "",
        "OIDC client identifier registered with the site identity provider.",
        _EX_CHART, helm_path="openwebui.oidc.clientId", chart_env=("OAUTH_CLIENT_ID",),
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_GROUP_CLAIM", _SEC_OWUI, "str", "groups",
        "ID-token claim carrying group names.",
        _EX_CHART, helm_path="openwebui.oidc.groupClaim", chart_env=("OAUTH_GROUP_CLAIM",),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_ROLES_CLAIM", _SEC_OWUI, "str", "roles",
        "ID-token claim carrying role names.",
        _EX_CHART, helm_path="openwebui.oidc.rolesClaim", chart_env=("OAUTH_ROLES_CLAIM",),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_ALLOWED_ROLES", _SEC_OWUI, "str", "",
        "Comma-separated roles allowed to sign in to Open WebUI (must not contain * or signed-in).",
        _EX_CHART, helm_path="openwebui.oidc.allowedRoles", chart_env=("OAUTH_ALLOWED_ROLES",),
        site_sets=True, lifecycle="interlock",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_ADMIN_ROLES", _SEC_OWUI, "str", "",
        "Comma-separated roles granted Open WebUI admin access (must not contain * or signed-in).",
        _EX_CHART, helm_path="openwebui.oidc.adminRoles", chart_env=("OAUTH_ADMIN_ROLES",),
        site_sets=True, lifecycle="interlock",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_SCOPES", _SEC_OWUI, "str", "openid email profile groups offline_access",
        "Space-separated OIDC scopes requested at sign-in (must include openid).",
        _EX_CHART, helm_path="openwebui.oidc.scopes", chart_env=("OAUTH_SCOPES",),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_EMAIL_CLAIM", _SEC_OWUI, "str", "email",
        "ID-token claim carrying the user email address.",
        _EX_CHART, helm_path="openwebui.oidc.emailClaim", chart_env=("OAUTH_EMAIL_CLAIM",),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_USERNAME_CLAIM", _SEC_OWUI, "str", "name",
        "ID-token claim carrying the user display name.",
        _EX_CHART, helm_path="openwebui.oidc.usernameClaim", chart_env=("OAUTH_USERNAME_CLAIM",),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_IDP_EGRESS_CIDRS", _SEC_OWUI, "str", "",
        "Comma-separated IPv4 CIDRs permitted in rag-openwebui egress NetworkPolicy for the IdP.",
        _EX_MAP, helm_path="openwebui.idpEgress.cidrs",
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_IDP_EGRESS_PORT", _SEC_OWUI, "int", 443,
        "TCP port for Open WebUI IdP back-channel egress (1..65535).",
        _EX_MAP, helm_path="openwebui.idpEgress.port", min_value=1, max_value=65535,
        lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_IDP_CA_FILE", _SEC_OWUI, "path", "",
        "Optional PEM CA certificate bundle path for an enterprise IdP TLS certificate.",
        _EX_MAP, helm_path="openwebui.oidc.caBundle",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_RETENTION_DAYS", _SEC_OWUI, "int", 30,
        "Chat retention window enforced by the Open WebUI purge sidecar (1..3650).",
        _EX_MAP, helm_path="openwebui.retentionDays", min_value=1, max_value=3650,
        lifecycle="interlock",
    ),
    OperatorKey(
        "OPENWEBUI_RATINGS_ENABLED", _SEC_OWUI, "bool", None,
        "Enable thumbs up/down answer ratings in Open WebUI (unset follows FEEDBACK_ENABLED).",
        _EX_MAP, helm_path="openwebui.ratings.enabled",
        lifecycle="derived",
    ),
    OperatorKey(
        "OPENWEBUI_STORAGE_SIZE", _SEC_OWUI, "str", "10Gi",
        "RWO PVC size for rag-openwebui-data (Mi/Gi/Ti).",
        _EX_MAP, helm_path="openwebui.storageSize",
        lifecycle="site-fact",
    ),

    # --- Team tools: Splunk gateway (default OFF) ---
    OperatorKey(
        "TEAM_MODEL_EGRESS_CIDRS", _SEC_TEAM, "str", "",
        "Comma-separated IPv4 CIDRs of the LiteLLM endpoint for Open WebUI's Team model: set, the Team model is on and "
        "Open WebUI calls the gateways itself; empty, only the agent calls them (then tool research must list a tool of each).",
        _EX_MAP, helm_path="teamTools.model.egress.cidrs",
        acts_with="SPLUNK_GATEWAY_ENABLED|GITLAB_GATEWAY_ENABLED", lifecycle="site-fact",
    ),
    OperatorKey(
        "TEAM_MODEL_EGRESS_PORT", _SEC_TEAM, "int", 443,
        "TCP port of the LiteLLM endpoint for Open WebUI's team model egress (1..65535).",
        _EX_MAP, helm_path="teamTools.model.egress.port", min_value=1, max_value=65535,
        acts_with="SPLUNK_GATEWAY_ENABLED|GITLAB_GATEWAY_ENABLED TEAM_MODEL_EGRESS_CIDRS", lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_ENABLED", _SEC_TEAM, "bool", False,
        "Deploy the Splunk gateway as an Open WebUI team tool (requires OPENWEBUI_ENABLED=true).",
        _EX_MAP, helm_path="teamTools.splunk.enabled",
        lifecycle="switch",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_AUTH_MODE", _SEC_TEAM, "enum", "oidc",
        "How Open WebUI callers authenticate to the gateway: oidc (user tokens) or bearer (ADR-0015 B2).",
        _EX_MAP, helm_path="teamTools.splunk.authMode", allowed_values=("oidc", "bearer"),
        lifecycle="interlock",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_SECRET", _SEC_TEAM, "secret-ref", "",
        "Operator-created Secret name: splunk-mcp-token, bearer-secret (bearer), token-exchange-client-secret (optional).",
        _EX_MAP, helm_path="teamTools.splunk.secretName",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CONFIG_FILE", _SEC_TEAM, "path", "",
        "Site gateway configuration JSON file (never committed); its content becomes the gateway ConfigMap.",
        _EX_MAP, helm_path="teamTools.splunk.config",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CA_FILE", _SEC_TEAM, "path", "",
        "PEM file of the CA that issued the Splunk management-port certificate (never committed).",
        _EX_MAP, helm_path="teamTools.splunk.caBundle",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_EGRESS_CIDRS", _SEC_TEAM, "str", "",
        "Comma-separated IPv4 CIDRs of the Splunk management port for the gateway egress (required when enabled).",
        _EX_MAP, helm_path="teamTools.splunk.splunkEgress.cidrs",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_EGRESS_PORT", _SEC_TEAM, "int", 8089,
        "TCP port of the Splunk management port for the gateway egress (1..65535).",
        _EX_MAP, helm_path="teamTools.splunk.splunkEgress.port", min_value=1, max_value=65535,
        lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_IDP_EGRESS_CIDRS", _SEC_TEAM, "str", "",
        "Comma-separated IPv4 CIDRs of the IdP (JWKS, token exchange) for the gateway egress (required in oidc mode).",
        _EX_MAP, helm_path="teamTools.splunk.idpEgress.cidrs",
        acts_with="SPLUNK_GATEWAY_ENABLED SPLUNK_GATEWAY_AUTH_MODE=oidc", lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_IDP_EGRESS_PORT", _SEC_TEAM, "int", 443,
        "TCP port of the IdP for the gateway egress in oidc mode (1..65535).",
        _EX_MAP, helm_path="teamTools.splunk.idpEgress.port", min_value=1, max_value=65535,
        acts_with="SPLUNK_GATEWAY_ENABLED SPLUNK_GATEWAY_AUTH_MODE=oidc", lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CPU_REQUEST", _SEC_TEAM, "str", "50m",
        "Site sizing override for the gateway container CPU request.",
        _EX_MAP, helm_path="teamTools.splunk.resources.requests.cpu",
        lifecycle="capacity",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_MEMORY_REQUEST", _SEC_TEAM, "str", "128Mi",
        "Site sizing override for the gateway container memory request.",
        _EX_MAP, helm_path="teamTools.splunk.resources.requests.memory",
        lifecycle="capacity",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CPU_LIMIT", _SEC_TEAM, "str", "500m",
        "Site sizing override for the gateway container CPU limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.splunk.resources.limits.cpu",
        lifecycle="capacity",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_MEMORY_LIMIT", _SEC_TEAM, "str", "512Mi",
        "Site sizing override for the gateway container memory limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.splunk.resources.limits.memory",
        lifecycle="capacity",
    ),

    # --- Team tools: GitLab gateway (default OFF; shares the Team model keys above) ---
    OperatorKey(
        "GITLAB_GATEWAY_ENABLED", _SEC_TEAM_GITLAB, "bool", False,
        "Deploy the read-only GitLab gateway as an Open WebUI team tool (requires OPENWEBUI_ENABLED=true).",
        _EX_MAP, helm_path="teamTools.gitlab.enabled",
        lifecycle="switch",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_AUTH_MODE", _SEC_TEAM_GITLAB, "enum", "oidc",
        "How Open WebUI callers authenticate to the gateway: oidc (user tokens) or bearer (ADR-0014 B1).",
        _EX_MAP, helm_path="teamTools.gitlab.authMode", allowed_values=("oidc", "bearer"),
        lifecycle="interlock",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_SECRET", _SEC_TEAM_GITLAB, "secret-ref", "",
        "Operator-created Secret name: gitlab-token, bearer-secret (bearer), token-exchange-client-secret (optional).",
        _EX_MAP, helm_path="teamTools.gitlab.secretName",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CONFIG_FILE", _SEC_TEAM_GITLAB, "path", "",
        "Site gateway configuration JSON file (never committed); its content becomes the gateway ConfigMap.",
        _EX_MAP, helm_path="teamTools.gitlab.config",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CA_FILE", _SEC_TEAM_GITLAB, "path", "",
        "PEM file of the CA that issued the GitLab HTTPS certificate (never committed).",
        _EX_MAP, helm_path="teamTools.gitlab.caBundle",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_EGRESS_CIDRS", _SEC_TEAM_GITLAB, "str", "",
        "Comma-separated IPv4 CIDRs of the GitLab HTTPS endpoint for the gateway egress (required when enabled).",
        _EX_MAP, helm_path="teamTools.gitlab.gitlabEgress.cidrs",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_EGRESS_PORT", _SEC_TEAM_GITLAB, "int", 443,
        "TCP port of the GitLab HTTPS endpoint for the gateway egress (1..65535).",
        _EX_MAP, helm_path="teamTools.gitlab.gitlabEgress.port", min_value=1, max_value=65535,
        lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_IDP_EGRESS_CIDRS", _SEC_TEAM_GITLAB, "str", "",
        "Comma-separated IPv4 CIDRs of the IdP (JWKS, token exchange) for the gateway egress (required in oidc mode).",
        _EX_MAP, helm_path="teamTools.gitlab.idpEgress.cidrs",
        acts_with="GITLAB_GATEWAY_ENABLED GITLAB_GATEWAY_AUTH_MODE=oidc", lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_IDP_EGRESS_PORT", _SEC_TEAM_GITLAB, "int", 443,
        "TCP port of the IdP for the gateway egress in oidc mode (1..65535).",
        _EX_MAP, helm_path="teamTools.gitlab.idpEgress.port", min_value=1, max_value=65535,
        acts_with="GITLAB_GATEWAY_ENABLED GITLAB_GATEWAY_AUTH_MODE=oidc", lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CPU_REQUEST", _SEC_TEAM_GITLAB, "str", "50m",
        "Site sizing override for the gateway container CPU request.",
        _EX_MAP, helm_path="teamTools.gitlab.resources.requests.cpu",
        lifecycle="capacity",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_MEMORY_REQUEST", _SEC_TEAM_GITLAB, "str", "128Mi",
        "Site sizing override for the gateway container memory request.",
        _EX_MAP, helm_path="teamTools.gitlab.resources.requests.memory",
        lifecycle="capacity",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CPU_LIMIT", _SEC_TEAM_GITLAB, "str", "500m",
        "Site sizing override for the gateway container CPU limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.gitlab.resources.limits.cpu",
        lifecycle="capacity",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_MEMORY_LIMIT", _SEC_TEAM_GITLAB, "str", "512Mi",
        "Site sizing override for the gateway container memory limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.gitlab.resources.limits.memory",
        lifecycle="capacity",
    ),

    # --- Read-only z/OS dataset reads (pilot, default OFF) ---
    OperatorKey(
        "ZOS_READ_ENABLED", _SEC_ZOS, "bool", False,
        "Deploy the read-only z/OS FTP bridge rag-mcp-ftp and wire the agent's Docs-path reads (ADR-0012).",
        _EX_MAP, helm_path="zosRead.enabled",
        lifecycle="switch",
    ),
    OperatorKey(
        "ZOS_READ_DRY_RUN", _SEC_ZOS, "bool", False,
        "The agent plans z/OS reads and logs them but never calls the bridge (ADR-0012 D8 dry run).",
        _EX_MAP, helm_path="zosRead.dryRun",
        lifecycle="interlock",
    ),
    OperatorKey(
        "ZOS_SYSTEMS_FILE", _SEC_ZOS, "str", "",
        "Name of the systems*.yaml file beside the operator file: several z/OS systems, one connector per service user (docs/deploy.md#systems-file).",
        frozenset({"shell_snapshot", "example", "preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_READ_SECRET", _SEC_ZOS, "secret-ref", "",
        "Operator-created Secret name: ftp-user and ftp-password (the dedicated READ-only ID).",
        _EX_MAP, helm_path="zosRead.secretName",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_BRIDGE_TOKEN_SECRET", _SEC_ZOS, "secret-ref", "",
        "Operator-created Secret with data key bridge-token (the bearer the agent presents to the bridge), separate from ZOS_READ_SECRET.",
        _EX_MAP, helm_path="zosRead.bridgeToken.secretName",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_READ_PIPE_SECRET", _SEC_ZOS, "secret-ref", "",
        "Operator-created Secret with data key pipe-secret (the docs Pipe's secret; the agent reads only for requests carrying it), read by the agent and Open WebUI.",
        _EX_MAP, helm_path="zosRead.pipeSecret.secretName",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_READ_AUDIT_SECRET", _SEC_ZOS, "secret-ref", "",
        "Operator-created Secret holding the docs Pipe's z/OS audit-tag key (required with Open WebUI on).",
        _EX_MAP, helm_path="zosRead.auditKey.secretName",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_READ_AUDIT_SECRET_KEY", _SEC_ZOS, "str", "audit-key",
        "Data key of the audit-tag key in ZOS_READ_AUDIT_SECRET (at least 32 random bytes).",
        _EX_MAP, helm_path="zosRead.auditKey.key",
        lifecycle="derived",
    ),
    OperatorKey(
        "ZOS_READ_DATASET_ALLOWLIST", _SEC_ZOS, "str", "",
        "Comma-separated exact dataset or PDS(MEMBER) names the bridge may read (this or ZOS_READ_LIBRARY_ALLOWLIST is required when enabled), or the word security-product: no list, the site's security product alone decides.",
        _EX_MAP, helm_path="zosRead.datasetAllowlist",
        lifecycle="interlock",
    ),
    OperatorKey(
        "ZOS_READ_LIBRARY_ALLOWLIST", _SEC_ZOS, "str", "",
        "Comma-separated exact library (partitioned dataset) names; each admits a read of any one named member, never the bare library or a wildcard, and with member_list enabled one bounded listing of its members (ADR-0012 D2 as amended).",
        _EX_MAP, helm_path="zosRead.libraryAllowlist",
        lifecycle="interlock",
    ),
    OperatorKey(
        "SITE_MAP_FILE", _SEC_ZOS, "str", "",
        "Name of the site-map*.yaml file beside the operator file: the site's systems, symbols and library kinds in search order, for the tool-research planner (docs/deploy.md#site-map). A hint where to look; it permits nothing.",
        frozenset({"shell_snapshot", "example", "preflight"}),
        acts_with="", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_READ_ENABLED_TOOLS", _SEC_ZOS, "str", "dataset_read",
        "Bridge tools, a subset of dataset_read, job_status, jes_spool_read (ADR-0012 D7), member_list (needs ZOS_READ_LIBRARY_ALLOWLIST), dataset_list (finds data set names by a pattern whose first qualifier is written out) and dataset_lines (finds the lines of one long data set that hold a text).",
        _EX_MAP, helm_path="zosRead.enabledTools",
        lifecycle="interlock",
    ),
    OperatorKey(
        "ZOS_READ_DATASET_ATTRIBUTES", _SEC_ZOS, "bool", False,
        "The bridge reads a data set's directory entry before each dataset_read, returns its record format, lengths and organisation, and refuses an undefined-format or not-on-disk data set before reading it. An entry in a form it does not know refuses the read too.",
        _EX_MAP, helm_path="zosRead.datasetAttributes",
        lifecycle="rollout",
        exit_evidence="a site probe that records the directory-entry reply shape",
        review_by="2027-02-01",
    ),
    OperatorKey(
        "ZOS_READ_JES_JOBNAME_PREFIXES", _SEC_ZOS, "str", "",
        "Comma-separated JES jobname prefixes for the opt-in JES tools, or the word security-product: no list, the site's security product alone decides.",
        _EX_MAP, helm_path="zosRead.jesJobnamePrefixes",
        acts_with=f"ZOS_READ_ENABLED ZOS_READ_ENABLED_TOOLS={'/'.join(_tunables.tool_names.JOB_TOOLS)}", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_READ_JES_OWNER_PREFIXES", _SEC_ZOS, "str", "",
        "Comma-separated JES owner prefixes for the opt-in JES tools.",
        _EX_MAP, helm_path="zosRead.jesOwnerPrefixes",
        acts_with=f"ZOS_READ_ENABLED ZOS_READ_ENABLED_TOOLS={'/'.join(_tunables.tool_names.JOB_TOOLS)}", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_HOST", _SEC_ZOS, "str", "",
        "z/OS FTP host name or IPv4 address the bridge connects to (required when enabled).",
        _EX_MAP, helm_path="zosRead.ftp.host",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_HOST_IP", _SEC_ZOS, "str", "",
        "The one IPv4 address of the z/OS host for the bridge egress rule (defaults to an IPv4 ZOS_FTP_HOST).",
        _EX_MAP, helm_path="zosRead.ftp.hostIp",
        lifecycle="derived",
    ),
    OperatorKey(
        "ZOS_FTP_PORT", _SEC_ZOS, "int", 21,
        "z/OS FTP control port (1..65535).",
        _EX_MAP, helm_path="zosRead.ftp.port", min_value=1, max_value=65535,
        lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_PASSIVE_PORTS", _SEC_ZOS, "str", "",
        "FIRST-LAST, the server's FTP.DATA PASSIVEDATAPORTS for the bridge egress (required when enabled).",
        _EX_MAP, helm_path="zosRead.ftp.passivePorts",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_TRANSPORT_MODE", _SEC_ZOS, "enum", "",
        "Pinned transport, ftps (verified, fail closed) or plain (owner-accepted); no default, no fallback.",
        _EX_MAP, helm_path="zosRead.ftp.transportMode", allowed_values=("ftps", "plain"),
        lifecycle="interlock",
    ),
    OperatorKey(
        "ZOS_FTP_PLAIN_ACCEPTED", _SEC_ZOS, "bool", False,
        "true records the site security owner's written acceptance of plain FTP (required for plain).",
        _EX_MAP, helm_path="zosRead.ftp.plainAccepted",
        acts_with="ZOS_READ_ENABLED ZOS_FTP_TRANSPORT_MODE=plain", lifecycle="interlock",
    ),
    OperatorKey(
        "ZOS_FTP_CA_FILE", _SEC_ZOS, "path", "",
        "PEM file of the site CA that verifies the z/OS FTPS server (ftps mode; never committed).",
        _EX_MAP, helm_path="zosRead.ftp.caBundle",
        acts_with="ZOS_READ_ENABLED ZOS_FTP_TRANSPORT_MODE=ftps", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_ENCODING", _SEC_ZOS, "str", "latin-1",
        "Python codec for text-mode FTP output (the server's SBDATACONN network page).",
        _EX_MAP, helm_path="zosRead.ftp.encoding",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_DATASET_FORM", _SEC_ZOS, "str", "",
        "How the bridge writes a data set name on the FTP wire: '{dsn}', optionally after //; unset: '{dsn}'; "
        "auto: the bridge tries the known forms and keeps the first that reads.",
        _EX_MAP, helm_path="zosRead.ftp.datasetForm",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_MEMBER_FORM", _SEC_ZOS, "str", "",
        "How the bridge writes a member name on the FTP wire: '{dsn}({member})' or '{dsn}'({member}), optionally "
        "after //; unset: '{dsn}({member})'; auto: the bridge tries the known forms and keeps the first that reads.",
        _EX_MAP, helm_path="zosRead.ftp.memberForm",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_MAX_SESSIONS", _SEC_ZOS, "int", 0,
        "FTP sessions the bridge holds open at once at most; a further call waits in the bridge, up to its FTP "
        "timeout, and is then answered as timed out. Unset or 0: no limit. It bounds the connections the bridge "
        "holds open, not what a stalled FTP server still counts as logged on after the bridge closed its side "
        "(docs/deploy.md#zos-session-cap).",
        _EX_MAP, helm_path="zosRead.ftp.maxSessions", min_value=0, max_value=32,
        lifecycle="capacity",
    ),
    OperatorKey(
        "ZOS_BRIDGE_CPU_REQUEST", _SEC_ZOS, "str", "50m",
        "Site sizing override for the bridge container CPU request.",
        _EX_MAP, helm_path="zosRead.resources.requests.cpu",
        lifecycle="capacity",
    ),
    OperatorKey(
        "ZOS_BRIDGE_MEMORY_REQUEST", _SEC_ZOS, "str", "128Mi",
        "Site sizing override for the bridge container memory request.",
        _EX_MAP, helm_path="zosRead.resources.requests.memory",
        lifecycle="capacity",
    ),
    OperatorKey(
        "ZOS_BRIDGE_CPU_LIMIT", _SEC_ZOS, "str", "500m",
        "Site sizing override for the bridge container CPU limit (must be >= request).",
        _EX_MAP, helm_path="zosRead.resources.limits.cpu",
        lifecycle="capacity",
    ),
    OperatorKey(
        "ZOS_BRIDGE_MEMORY_LIMIT", _SEC_ZOS, "str", "512Mi",
        "Site sizing override for the bridge container memory limit (must be >= request).",
        _EX_MAP, helm_path="zosRead.resources.limits.memory",
        lifecycle="capacity",
    ),
    OperatorKey(
        "ZOS_BRIDGE_NODES", _SEC_ZOS, "str", "",
        "Optional comma-separated node names (kubernetes.io/hostname values) the bridge pod must run on, so "
        "the site permits a few node addresses; empty keeps today's scheduling.",
        _EX_MAP, helm_path="zosRead.nodeNames",
        lifecycle="site-fact",
    ),

    # --- Tool-directed research (default OFF) ---
    OperatorKey(
        "TOOL_RESEARCH_ENABLED", _SEC_TOOL_RESEARCH, "bool", False,
        "Tool-directed research (ADR-0017): the switch; with a tool listed, every answer level may use it for the users its source permits.",
        _EX_CHART, helm_path="toolResearch.enabled",
        chart_env=("TOOL_RESEARCH_ENABLED", "RAG_TOOL_RESEARCH"),
        lifecycle="switch",
    ),
    OperatorKey(
        "TOOL_RESEARCH_TOOLS", _SEC_TOOL_RESEARCH, "str", "",
        f"Comma-separated tool switches for the mode, a subset of {', '.join(_tunables.QUALIFIED_TOOLS)} (ADR-0017 D10).",
        _EX_CHART, helm_path="toolResearch.tools", chart_env=("TOOL_RESEARCH_TOOLS",),
        lifecycle="switch",
    ),
    OperatorKey(
        "TOOL_RESEARCH_PIPE_SECRET", _SEC_TOOL_RESEARCH, "secret-ref", "",
        "Operator-created Secret with data key pipe-secret (the secret the docs Pipe sends with each question; required with a tool listed), read by the agent and Open WebUI.",
        _EX_MAP, helm_path="toolResearch.pipeSecret.secretName",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "TOOL_RESEARCH_AUDIT_SECRET", _SEC_TOOL_RESEARCH, "secret-ref", "",
        "Operator-created Secret holding the docs Pipe's audit-tag key: required with a tool listed while z/OS reads are off; with them on, empty or the z/OS read's.",
        _EX_MAP, helm_path="toolResearch.auditKey.secretName",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "TOOL_RESEARCH_AUDIT_SECRET_KEY", _SEC_TOOL_RESEARCH, "str", "audit-key",
        "Data key of the audit-tag key in TOOL_RESEARCH_AUDIT_SECRET (at least 32 random bytes).",
        _EX_MAP, helm_path="toolResearch.auditKey.key",
        lifecycle="derived",
    ),
    # splunk_search (ADR-0017 D4): the agent as the Splunk gateway's second caller, and the site
    # names of the gateway's fixed SMF templates. No default: unset, a source's templates are
    # not offered; the names are site facts, so no refusal shows them.
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_SECRET", _SEC_TOOL_RESEARCH, "secret-ref", "",
        "Operator-created Secret with data key agent-secret (the agent's own bearer to the Splunk gateway; "
        "required with splunk_search listed), read by the agent and the gateway; never SPLUNK_GATEWAY_SECRET.",
        _EX_MAP, helm_path="toolResearch.splunk.secretName",
        acts_with="TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS=splunk_search", lifecycle="site-fact",
    ),
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_SMF30", _SEC_TOOL_RESEARCH, "str", "",
        "Site names of the SMF 30 records for splunk_search, comma-separated name=value: index, sourcetype, "
        "retention_days, job, step, procstep, program, completion, abend, subtype, and optionally subtype_value "
        "(the step-end subtype, 4 when left out), good_code (a good step's code as written, zeros only; "
        "faster failed-steps search) and job_number (the field that holds SMF30JNM) (unset: no SMF 30 templates).",
        _EX_MAP, helm_path="toolResearch.splunk.smf.smf30",
        acts_with="TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS=splunk_search", lifecycle="site-fact",
    ),
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_SMF14_15", _SEC_TOOL_RESEARCH, "str", "",
        "Site names of the SMF 14 and 15 records for splunk_search, comma-separated name=value: index, "
        "sourcetype, retention_days, job, dataset, record_type, and optionally system (the field that holds the system "
        "id; with it here and in the SMF 62 key, the searches over data set use are offered) (unset: no SMF 14/15 templates).",
        _EX_MAP, helm_path="toolResearch.splunk.smf.smf14_15",
        acts_with="TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS=splunk_search", lifecycle="site-fact",
    ),
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_SMF62_64", _SEC_TOOL_RESEARCH, "str", "",
        "Site names of the SMF 62 and 64 records for splunk_search, comma-separated name=value: index, "
        "sourcetype, retention_days, job, dataset, record_type, and optionally system (as for SMF 14/15), opened (the "
        "field that says whether the open succeeded) and opened_value (what it holds when it did, 1 when left out) "
        "(unset: no SMF 62/64 templates).",
        _EX_MAP, helm_path="toolResearch.splunk.smf.smf62_64",
        acts_with="TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS=splunk_search", lifecycle="site-fact",
    ),
    OperatorKey(
        "LONG_ANSWER_CHECK_PASSED", _SEC_TOOL_RESEARCH, "bool", False,
        "The operator's record that sh scripts/airgap/long_answer_check.sh passed at this site: the Route and the "
        "proxies before Open WebUI carry an answer longer than 300 s (ADR-0017 D6). With it TOOL_RESEARCH_DEADLINE_S "
        "takes 1 to 3599, and a tool-research turn's deadline must stay below ROUTE_TIMEOUT_S instead of below 300 s. "
        "splunk_search needs it and that deadline above 300 s (docs/deploy.md#long-answer-check).",
        _EX_MAP - {"task_bridge"}, helm_path="toolResearch.splunk.pacedCheck",
        acts_with="", lifecycle="interlock",
    ),
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_PACED_CHECK", _SEC_TOOL_RESEARCH, "bool", False,
        "The first name of LONG_ANSWER_CHECK_PASSED; it counts while that key is unset.",
        _EX_MAP, helm_path="toolResearch.splunk.pacedCheck",
        deprecated="its name is now LONG_ANSWER_CHECK_PASSED; the value still counts while that key is unset",
        acts_with="", lifecycle="compat",
        exit_evidence="no site's airgap.env sets it",
        review_by="2027-06-01",
    ),
    # The GitLab tools (ADR-0017 D4): the agent as the GitLab gateway's second caller.
    OperatorKey(
        "TOOL_RESEARCH_GITLAB_SECRET", _SEC_TOOL_RESEARCH, "secret-ref", "",
        "Operator-created Secret name holding the agent's own bearer for the GitLab gateway (key agent-secret, at "
        f"least 32 characters; required with {_tunables.tool_names.listed(_tunables.tool_names.of('gitlab'), 'or')} "
        "listed), read by the agent and the gateway; never GITLAB_GATEWAY_SECRET.",
        _EX_MAP, helm_path="toolResearch.gitlab.secretName",
        acts_with=f"TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS={'/'.join(_tunables.tool_names.of('gitlab'))}", lifecycle="site-fact",
    ),

    # --- Scheduled site evaluation (default OFF) ---
    # The load defaults (start 01:30, a 240-minute window, 600 calls, a 2 s pause, one call at a
    # time, the stop after three failed calls in a row) are the maintainer's (2026-12-08), each a
    # site key; the bounds, the 102 floor and the row count are as built and await his decision.
    OperatorKey(
        "SITE_EVAL_ENABLED", _SEC_SITE_EVAL, "bool", False,
        "Render the CronJob and the kept 1Gi claim rag-site-eval: each night the agent image measures "
        "itself at the site (never calls the serving agent). false removes the CronJob and keeps the claim.",
        _EX_MAP, helm_path="siteEval.enabled",
        lifecycle="switch",
    ),
    OperatorKey(
        "SITE_EVAL_START", _SEC_SITE_EVAL, "str", "01:30",
        "Daily start HH:MM (00:00..23:59) on the cluster's CronJob clock.",
        _EX_MAP, helm_path="siteEval.start",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "SITE_EVAL_WINDOW_MINUTES", _SEC_SITE_EVAL, "int", 240,
        "Minutes from the scheduled start after which no generator call or answer starts and the "
        "night's agent process is killed (30..720). A late or replaced pod gets only the rest of it.",
        _EX_CHART, helm_path="siteEval.windowMinutes", chart_env=("SITE_EVAL_WINDOW_MINUTES",),
        min_value=30, max_value=720,
        lifecycle="capacity",
    ),
    OperatorKey(
        "SITE_EVAL_MAX_CALLS", _SEC_SITE_EVAL, "int", 600,
        "Model calls one night may make, summed over every pod of that night (102..20000). Exact "
        "when prompts fit: a prompt the agent must trim adds one uncounted 1-token count request per "
        "trim round, up to the agent's own round limit.",
        _EX_CHART, helm_path="siteEval.maxCalls", chart_env=("SITE_EVAL_MAX_CALLS",),
        min_value=102, max_value=20000,
        lifecycle="capacity",
    ),
    OperatorKey(
        "SITE_EVAL_PAUSE_S", _SEC_SITE_EVAL, "float", 2,
        "Seconds a call slot waits after each generator call and each answer (0..60).",
        _EX_CHART, helm_path="siteEval.pauseSeconds", chart_env=("SITE_EVAL_PAUSE_S",),
        min_value=0, max_value=60,
        lifecycle="capacity",
    ),
    OperatorKey(
        "SITE_EVAL_ROWS", _SEC_SITE_EVAL, "int", 200,
        "Generated questions per comparison (48..400).",
        _EX_CHART, helm_path="siteEval.rows", chart_env=("SITE_EVAL_ROWS",),
        min_value=48, max_value=400,
        lifecycle="capacity",
    ),
    OperatorKey(
        "SITE_EVAL_CONCURRENCY", _SEC_SITE_EVAL, "int", 1,
        "Answers in flight at once (1..4), never more than the stop allows, each followed by the pause "
        "and charged against the ceiling before it is asked; question generation stays one call at "
        "a time. Refused above REQUEST_MAX_CONCURRENT when that is set.",
        _EX_CHART, helm_path="siteEval.concurrency", chart_env=("SITE_EVAL_CONCURRENCY",),
        min_value=1, max_value=4,
        lifecycle="capacity",
    ),
    OperatorKey(
        "SITE_EVAL_STOP_AFTER_FAILURES", _SEC_SITE_EVAL, "int", 3,
        "Failed calls in a row (each generator call and each answer counts one, every step alike) "
        "that end the night as endpoint_pressure; no more are started (1..10).",
        _EX_CHART, helm_path="siteEval.stopAfterFailures", chart_env=("SITE_EVAL_STOP_AFTER_FAILURES",),
        min_value=1, max_value=10,
        lifecycle="capacity",
    ),
    # The release list the night runs when this is "default" (site_arms.DEFAULT_ARMS) is proposed
    # and awaits the maintainer's decision.
    OperatorKey(
        "SITE_EVAL_ARMS", _SEC_SITE_EVAL, "str", "",
        "Arms the night compares with the serving configuration, one per comparison, in order: "
        "KEY:value pairs joined by '+', arms joined by ',' (letters, digits and _ : + , only, "
        "so sh reads the value as one word however it is quoted). Unset or none: no arm; "
        "default: the release list (proposed). Keys from "
        "the allow-list in src/rosetta/eval/site_arms.py, each value in its key's range "
        "and not the serving value.",
        _EX_CHART, helm_path="siteEval.arms", chart_env=("SITE_EVAL_ARMS",),
        lifecycle="switch",
    ),

    # --- Optional ingest ---
    OperatorKey(
        "CORPUS_PVC", _SEC_INGEST, "str", "",
        "Caller-supplied corpus PVC name mounted read-only at /corpus during ingest.",
        _EX_MAP, helm_path="ingest.corpusPVC",
        site_sets=True, lifecycle="site-fact",
    ),
    OperatorKey(
        "INGEST_WORKERS", _SEC_INGEST, "int", 4,
        "CPU worker count for parallel PDF ingest.",
        _EX_CHART, helm_path="ingest.workers", chart_env=("INGEST_WORKERS",), min_value=1,
        site_sets=True, lifecycle="capacity",
    ),
    OperatorKey(
        "EMBED_REQUEST_MAX_CHARS", _SEC_INGEST, "int", 48000,
        "Total input characters per dense embed request during ingest (1000..1000000).",
        _EX_CHART, helm_path="ingest.embedRequestMaxChars",
        chart_env=("EMBED_REQUEST_MAX_CHARS",), min_value=1000, max_value=1000000,
        lifecycle="capacity",
    ),
    OperatorKey(
        "EMBED_REQUEST_MAX_INPUTS", _SEC_INGEST, "int", 16,
        "Inputs per dense embed request during ingest (1..256).",
        _EX_CHART, helm_path="ingest.embedRequestMaxInputs",
        chart_env=("EMBED_REQUEST_MAX_INPUTS",), min_value=1, max_value=256,
        lifecycle="capacity",
    ),
    OperatorKey(
        "EMBED_TIMEOUT_S", _SEC_INGEST, "float", 60.0,
        "Read timeout in seconds of each dense embed request during ingest (10..600; the agent's is not keyed).",
        _EX_CHART, helm_path="ingest.embedTimeoutSeconds",
        chart_env=("EMBED_TIMEOUT_S",), min_value=10.0, max_value=600.0,
        lifecycle="capacity",
    ),
    OperatorKey(
        "QDRANT_INGEST_TIMEOUT_S", _SEC_INGEST, "int", 120,
        "Timeout in seconds of the ingest and generations Jobs' Qdrant client calls (30..600).",
        _EX_CHART, helm_path="ingest.qdrantIngestTimeoutSeconds",
        chart_env=("QDRANT_INGEST_TIMEOUT_S",), min_value=30, max_value=600,
        lifecycle="capacity",
    ),
    OperatorKey(
        "INGEST_TIMEOUT", _SEC_INGEST, "int", None,
        "Seconds ingest.sh waits for job/ingest completion (unset: the Job's own deadline).",
        _EX_PRE, min_value=1,
        lifecycle="capacity",
    ),
    OperatorKey(
        "INGEST_WORK_SIZE", _SEC_INGEST, "str", "100Gi",
        "Size of the ingest-work scratch PVC (empty = 100Gi).",
        _EX_MAP, helm_path="ingest.workSize",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "INGEST_REINGEST", _SEC_INGEST, "bool", False,
        "Force full rebuild/repair ingest (--reingest).",
        _EX_MAP, helm_path="ingest.reingest",
        lifecycle="interlock",
    ),
    OperatorKey(
        "INGEST_RETIRE_DOCS", _SEC_INGEST, "str", "",
        "Comma- or newline-separated DOCID[@SOURCEREV] entries approved for removal.",
        _EX_MAP, helm_path="ingest.retireDocs",
        lifecycle="interlock",
    ),
    OperatorKey(
        "INGEST_AUTHORIZE_FROM_CATALOG", _SEC_INGEST, "bool", False,
        "Approve retirement of live-published revisions when inventory was lost (requires INGEST_RETIRE_DOCS).",
        _EX_MAP, helm_path="ingest.authorizeFromCatalog",
        lifecycle="interlock",
    ),
    OperatorKey(
        "INGEST_EXTRA_PATCH", _SEC_INGEST, "path", "",
        "CI-rehearsal-only strategic-merge resource patch for job/ingest (requires CI_REHEARSAL=1).",
        _BASE | frozenset({"preflight"}), ci_rehearsal_only=True,
        lifecycle="interlock",
    ),

    # --- Collection distribution policy ---
    OperatorKey(
        "QDRANT_SHARD_NUMBER", _SEC_POLICY, "int", 6,
        "Logical Qdrant shard count for corpus and completion collections (preset 6).",
        _EX_CHART, helm_path="ingest.collectionPolicy.shardNumber",
        chart_env=("QDRANT_SHARD_NUMBER",), min_value=1,
        site_sets=True, lifecycle="capacity",
    ),
    OperatorKey(
        "QDRANT_REPLICATION_FACTOR", _SEC_POLICY, "int", 3,
        "Qdrant shard replication factor (preset 3).",
        _EX_CHART, helm_path="ingest.collectionPolicy.replicationFactor",
        chart_env=("QDRANT_REPLICATION_FACTOR",), min_value=1,
        site_sets=True, lifecycle="capacity",
    ),
    OperatorKey(
        "QDRANT_WRITE_CONSISTENCY_FACTOR", _SEC_POLICY, "int", 2,
        "Required Qdrant write acknowledgements (preset 2; must be <= QDRANT_REPLICATION_FACTOR).",
        _EX_CHART, helm_path="ingest.collectionPolicy.writeConsistencyFactor",
        chart_env=("QDRANT_WRITE_CONSISTENCY_FACTOR",), min_value=1,
        site_sets=True, lifecycle="capacity",
    ),
    OperatorKey(
        "QDRANT_PEER_URLS", _SEC_POLICY, "str", "",
        "Comma-separated direct per-pod Qdrant REST URLs for RF>1 placement verification.",
        _EX_CHART, helm_path="ingest.peerUrls", chart_env=("QDRANT_PEER_URLS",),
        site_sets=True, lifecycle="site-fact",
    ),

    # --- Forbid list ---
    OperatorKey(
        "EMBED_MODE", _SEC_FORBID, "enum", "vllm",
        "Embedding mode; hash is CI/dev only and always refused in air-gap manifests.",
        _EX_PRE, allowed_values=("vllm",),
        lifecycle="interlock",
    ),

    # --- Gateway TLS trust bundle ---
    OperatorKey(
        "GATEWAY_CA_CONFIGMAP", _SEC_GW_CA, "str", "",
        "Optional ConfigMap name in NAMESPACE holding key ca-bundle.crt for gateway TLS trust.",
        _EX_MAP, helm_path="gateway.caConfigMapName",
        lifecycle="site-fact",
    ),

    # --- CLI / stage controls ---
    OperatorKey(
        "AIRGAP_ENV", _SEC_CLI, "path", "",
        "Explicit path to operator env file (must be a readable regular file when set; default ./airgap.env).",
        _BASE | frozenset({"preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "AIRGAP_DRYRUN", _SEC_CLI, "bool", False,
        "Preview/render-only interlock (1/true/yes previews without cluster mutation; 0/false/no runs live).",
        _BASE | frozenset({"preflight"}),
        lifecycle="interlock",
    ),
    OperatorKey(
        "KC", _SEC_CLI, "str", "",
        "Kubernetes CLI override (defaults to kubectl if present, else oc).",
        _BASE | frozenset({"preflight"}),
        lifecycle="site-fact",
    ),

    # --- Bundle packing and transfer ---
    OperatorKey(
        "AIRGAP_APP_REGISTRY", _SEC_PACK, "str", "",
        "Source app image registry override for pack.sh (defaults to ghcr.io/<GHCR_OWNER>).",
        _BASE | frozenset({"preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "GHCR_OWNER", _SEC_PACK, "str", "",
        "GitHub Container Registry owner for pack.sh (inferred from git origin when unset).",
        _BASE | frozenset({"preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "AIRGAP_TASK_ARCHIVE", _SEC_PACK, "path", "",
        "Local path to pinned Task archive used by pack.sh instead of downloading.",
        _BASE | frozenset({"preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "SNEAKERNET_SIGNING_KEY", _SEC_PACK, "path", "",
        "PEM private signing key path used by pack.sh on the connected pack host.",
        _BASE | frozenset({"preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "SNEAKERNET_KEY_TRUSTED", _SEC_PACK, "bool", False,
        "Mark pack.sh bundle MANIFEST signed: true when using a production-custody signing key.",
        _BASE | frozenset({"preflight"}),
        lifecycle="interlock",
    ),
    OperatorKey(
        "AIRGAP_BUNDLE_DIR", _SEC_PACK, "path", "",
        "Directory holding unpacked bundle artifacts for load.sh (default ./dist or ..).",
        _BASE | frozenset({"preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "AIRGAP_WORKSPACE", _SEC_PACK, "path", "qdrant-pdf-rag",
        "Target directory cloned from repo.bundle by bootstrap.sh.",
        _BASE | frozenset({"preflight"}),
        lifecycle="site-fact",
    ),

    # --- Smoke and trace verification ---
    OperatorKey(
        "QUERY", _SEC_SMOKE, "str", "IEA500I operator message",
        "Literal search query sent by smoke.sh against /v1/search.",
        _BASE | frozenset({"preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "TRACE_QUERY_URL", _SEC_SMOKE, "str", "",
        "Trace backend query URL for smoke.sh (defaults to http://openobserve:5080 when bundled).",
        _BASE | frozenset({"preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "TRACE_QUERY_USER", _SEC_SMOKE, "str", "",
        "Trace backend query username for smoke.sh (read from openobserve-credentials Secret when bundled).",
        _BASE | frozenset({"preflight"}),
        lifecycle="site-fact",
    ),
    OperatorKey(
        "TRACE_QUERY_PASSWORD", _SEC_SMOKE, "str", "",
        "Trace backend query password for smoke.sh (read from Secret when bundled; never printed).",
        _BASE | frozenset({"preflight"}), sensitive=True,
        lifecycle="site-fact",
    ),
    OperatorKey(
        "TRACE_TIMEOUT", _SEC_SMOKE, "int", 60,
        "Seconds smoke.sh waits for a v1.search trace span to land in OpenObserve.",
        _BASE | frozenset({"preflight"}), min_value=1,
        lifecycle="capacity",
    ),
)

# Each tunable declared in scripts/airgap/tunables.py is an entry of this registry, built
# from its declaration alone. It is set in the operator file or the environment; the Task
# bridge does not carry it. A default outside the operator range is shown as unset.
OPERATOR_KEYS += tuple(
    OperatorKey(
        tunable.name, _tunables.SECTION, tunable.kind,  # type: ignore[arg-type]
        None if tunable.unset_means else tunable.default, tunable.description,
        frozenset({"shell_snapshot", "preflight", "tunable"} | (set() if tunable.models_only else {"example"})),
        min_value=tunable.minimum, max_value=tunable.maximum, allowed_values=tunable.choices,
        lifecycle=tunable.lifecycle, exit_evidence=tunable.exit_evidence, review_by=tunable.review_by,
        model_field=tunable.model_field,
        model_form="list" if tunable.items else "", model_items=tunable.items, acts_with=tunable.acts_with,
    )
    for tunable in _tunables.TUNABLES
)

OPERATOR_KEYS_BY_NAME: dict[str, OperatorKey] = {entry.name: entry for entry in OPERATOR_KEYS}
if len(OPERATOR_KEYS_BY_NAME) != len(OPERATOR_KEYS):
    raise RuntimeError("an operator key is declared twice (operator_keys.py and tunables.py hold one list)")

# The sections whose keys, their switch among them, act only with these (OperatorKey.acts_with).
SECTION_ACTS_WITH = {
    _SEC_RERANK: "RERANK_ENABLED", _SEC_CONTEXT: "CONTEXTUAL_EMBED_ENABLED", _SEC_FEEDBACK: "FEEDBACK_ENABLED",
    _SEC_OWUI: "OPENWEBUI_ENABLED", _SEC_TEAM: "SPLUNK_GATEWAY_ENABLED", _SEC_TEAM_GITLAB: "GITLAB_GATEWAY_ENABLED",
    _SEC_ZOS: "ZOS_READ_ENABLED", _SEC_TOOL_RESEARCH: "TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS",
    _SEC_SITE_EVAL: "SITE_EVAL_ENABLED",
}
FORM = re.compile(r"([A-Z0-9_]+)(?:([=!])([a-z0-9_/]+)|>([A-Z0-9_+]+))?")


def acts_with(entry: OperatorKey) -> str:
    return SECTION_ACTS_WITH.get(entry.section, "") if entry.acts_with is None else entry.acts_with


def _held(name: str, values: Mapping[str, str]) -> bool | int | str:
    """The operator's value of a key, else its default; ValueError for one that its owner refuses."""
    entry, raw = OPERATOR_KEYS_BY_NAME[name], values.get(name, "")
    if entry.key_type == "bool":
        return _tunables.parse_strict_bool(name, raw, bool(entry.default))
    if entry.key_type == "int":
        return int(raw or entry.default or 0)
    if raw and entry.allowed_values and raw not in entry.allowed_values:
        raise ValueError(name)
    return raw or str(entry.default or "")


def _fails(form: str, values: Mapping[str, str]) -> str:
    """Why one form of an `acts_with` does not hold; empty when it does."""
    name, sign, words, above = FORM.fullmatch(form).groups()  # type: ignore[union-attr]
    held = _held(name, values)
    if above:
        parts = {part: int(part) if part.isdigit() else int(_held(part, values)) for part in above.split("+")}
        shown = " + ".join(part if part.isdigit() else f"{part} ({size})" for part, size in parts.items())
        return "" if int(held) > sum(parts.values()) else f"{name} ({held}) is not above {shown}"
    found = words and not {*words.split("/")}.isdisjoint(re.split(r"[\s,]+", str(held).lower()))
    if found == (sign == "=") if words else held:
        return ""
    if isinstance(held, bool):
        return f"{name} is {'on' if held else 'off'}"
    if not held:
        return f"{name} is not set"
    if found or OPERATOR_KEYS_BY_NAME[name].allowed_values:
        return f"{name} is {held}"
    return f"{name} does not name " + re.sub("/(?=.*/)", ", ", words).replace("/", " or ")


def _idle(entry: OperatorKey, values: Mapping[str, str]) -> str:
    """Why a key changes nothing as the others stand; empty when it acts."""
    for term in acts_with(entry).split():
        reasons = [_fails(form, values) for form in term.split("|")]
        if all(reasons):
            return " and ".join(reasons)
    return ""


def keys_without_effect(values: Mapping[str, str]) -> list[str]:
    """One line for each key that is set and changes nothing in the service as the others stand
    (docs/deploy.md#no-effect). A switch counts as set while it is on, by its default too: then another key
    stopped it. Off, or 0, is no setting to speak of. A model's key is judged for each model, any other key for
    all of them together. Nothing is said of a value that its owner refuses."""
    models = [("", values), *((f"models.{name}: ", own) for name, own in _model_config.other_model_values(values))]
    lines = []
    for entry in OPERATOR_KEYS:
        for group in [[model] for model in models] if entry.model_field else [models]:
            where, own = group[0]
            try:
                held = _held(entry.name, own)
                is_set = held is True or held and own.get(entry.name)
                reasons = [_idle(entry, judged) for _, judged in group] if is_set else [""]
            except ValueError:
                continue
            if all(reasons):
                lines.append(f"{where}{entry.name} has no effect on the service: {reasons[0]}")
    return lines


def lifecycle_findings(entries: tuple[OperatorKey, ...]) -> list[str]:
    """The birth rule, per entry: a lifecycle class, and for a rollout or compat key the evidence
    that ends it and a review date. Each finding names the entry, its file and every field it lacks."""
    findings: list[str] = []
    for entry in entries:
        where = "scripts/airgap/tunables.py" if "tunable" in entry.surfaces else "scripts/airgap/operator_keys.py"
        missing: list[str] = []
        if entry.lifecycle not in LIFECYCLES:
            missing.append(f"lifecycle (one of {', '.join(LIFECYCLES)})" if not entry.lifecycle
                           else f"lifecycle ({entry.lifecycle!r} is not one of {', '.join(LIFECYCLES)})")
        if entry.lifecycle in ENDING_LIFECYCLES:
            if not entry.exit_evidence.strip():
                missing.append("exit_evidence (the evidence that ends the key)")
            if _REVIEW_BY.fullmatch(entry.review_by) is None:
                missing.append("review_by (YYYY-MM-DD: the first release cut from that date reviews it)")
        elif entry.exit_evidence or entry.review_by:
            findings.append(f"{where}: {entry.name} carries exit_evidence or review_by but is not a "
                            f"{' or '.join(ENDING_LIFECYCLES)} key (remove them)")
        if entry.lifecycle == "derived" and entry.name not in DERIVED_KEYS:
            findings.append(f"{where}: {entry.name} is derived, and no key is born derived: derive the value"
                            " from its source key instead of adding a key")
        if missing:
            findings.append(f"{where}: {entry.name} lacks " + "; ".join(missing))
    return findings


SITE_SETS_BEGIN = "# >>> keys every site sets: generated by scripts/airgap/operator_keys.py --write, do not edit"
SITE_SETS_END = "# <<< keys every site sets"


def site_sets_keys() -> tuple[OperatorKey, ...]:
    return tuple(entry for entry in OPERATOR_KEYS if entry.site_sets)


def site_sets_block() -> str:
    """The short list at the top of airgap.env.example. Names only, never `KEY=`: each key's own
    line stays in its section, so the file still holds one line per key."""
    entries = site_sets_keys()
    width = max(len(entry.name) for entry in entries)
    lines = [SITE_SETS_BEGIN,
             f"# The {len(entries)} keys every site sets or checks (each one's line is in its section below);",
             "# every other key, the site tunables at the end included, may stay unset. The registry's",
             "# site_sets flag decides this list; `airgap:config show` prints it first."]
    lines += [f"#   {entry.name.ljust(width)}  {entry.section.split(' (')[0]}" for entry in entries]
    lines.append(SITE_SETS_END)
    return "\n".join(lines)


# --- models.yaml: the schema, the example and the documentation table, from `model_field`.
MODELS_SCHEMA = "scripts/airgap/models.schema.json"
MODELS_EXAMPLE = "models.yaml.example"
MODELS_DOC = "docs/deploy.md"
MODELS_DOC_BEGIN = "<!-- models.yaml fields: generated by operator_keys.py --write, do not edit -->"
MODELS_DOC_END = "<!-- end of the models.yaml fields -->"
# A guard against a pasted file, no limit of the design: each model costs the agent one client, one
# token counter and its Settings, and the user one more entry to choose from.
MAX_MODELS = 5
_MODEL_REQUIRED = ("LLM_MODEL_REASONING", "LLM_MAX_MODEL_LEN")
# Placeholder ids and names, one per window size; no quality value is suggested.
_EXAMPLE_MODELS = (("large", "Large window", 1048576), ("small", "Small window", 262144))


def model_entries() -> tuple[OperatorKey, ...]:
    """The keys models.yaml can set, in the order of its fields: the required two first."""
    entries = [entry for entry in OPERATOR_KEYS if entry.model_field]
    groups = list(dict.fromkeys(entry.model_field.split(".")[0] for entry in entries))
    return tuple(sorted(entries, key=lambda entry: groups.index(entry.model_field.split(".")[0])))


def model_keys() -> tuple[str, ...]:
    return tuple(entry.name for entry in model_entries())


def _model_default(entry: OperatorKey) -> str:
    tunable = _tunables.BY_NAME.get(entry.name)
    if tunable is not None and tunable.unset_means:
        return f"unset {tunable.unset_means}"
    if isinstance(entry.default, bool):
        return str(entry.default).lower()
    return "none" if entry.default in (None, "") else str(entry.default)


def _model_values(entry: OperatorKey) -> str:
    if entry.model_form == "list":
        return "list of " + ", ".join(entry.model_items)
    if entry.model_form == "mapping":
        return "mapping"
    if entry.allowed_values:
        return ", ".join(entry.allowed_values)
    if entry.key_type == "bool":
        return "true, false"
    return "text" if entry.min_value is None else f"{entry.min_value} to {entry.max_value}"


def _model_leaf(entry: OperatorKey) -> dict[str, object]:
    spec: dict[str, object] = {"x-key": entry.name, "description": entry.description}
    if entry.model_form == "list":
        # A list whose key is unset by default may be empty: that says "none", another thing.
        return {**spec, "type": "array", "minItems": 0 if entry.default is None else 1, "uniqueItems": True,
                "items": {"type": "string", "enum": list(entry.model_items)}}
    if entry.model_form == "mapping":
        return {**spec, "type": "object"}
    if entry.key_type == "bool":
        return {**spec, "type": "boolean"}
    if entry.key_type in ("int", "float"):
        return {**spec, "type": "integer" if entry.key_type == "int" else "number",
                "minimum": entry.min_value, "maximum": entry.max_value}
    if entry.allowed_values:
        return {**spec, "type": "string", "enum": list(entry.allowed_values)}
    return {**spec, "type": "string", "minLength": 1, "maxLength": 256}


def models_schema() -> str:
    """models.schema.json: what models_file.py enforces and an editor checks."""
    model: dict[str, object] = {
        "type": "object", "additionalProperties": False,
        "required": [entry.model_field for entry in model_entries() if entry.name in _MODEL_REQUIRED],
        "properties": {"label": {"type": "string", "minLength": 1, "maxLength": 60,
                                 "description": "The model's readable name; its id when left out."},
                       "description": {"type": "string", "minLength": 1, "maxLength": 200, "pattern": "^[^<>\\[\\]`*|\\\\]*$",
                                       "description": "One plain line about the model, shown by the deployment."},
                       "enabled": {"type": "boolean",
                                   "description": "false keeps the settings, checked, and serves nothing; default true."}},
    }
    for entry in model_entries():
        *groups, leaf = entry.model_field.split(".")
        place = model
        for group in groups:
            place = place["properties"].setdefault(  # type: ignore[attr-defined]
                group, {"type": "object", "additionalProperties": False, "properties": {}})
        place["properties"][leaf] = _model_leaf(entry)  # type: ignore[index]
    # `standard: medium` is short for the same effort on a simple and on a complex question.
    standard = model["properties"]["reasoning"]["properties"]["standard"]  # type: ignore[index]
    efforts = next(iter(standard["properties"].values()))["enum"]
    standard.update(type=["object", "string"], pattern=f"^({'|'.join(efforts)})$")
    rule = _level_rule()
    level = {"type": "object", "additionalProperties": False, "minProperties": 1, "properties": {
        "model": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,31}$",
                  "description": "The id of a served model of this file; the first one when left out."},
        "effort": {"type": "string", "enum": list(rule.EFFORTS), "description": "Of the model's reasoning settings."},
        "plan_steps": {"type": "integer", "minimum": 1, "maximum": rule.PLAN_STEPS_MAX,
                       "description": "Planning calls of one question at most, within TOOL_RESEARCH_MAX_STEPS."}}}
    return json.dumps({
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$comment": "Generated by scripts/airgap/operator_keys.py --write, do not edit.",
        "type": "object", "additionalProperties": False, "required": ["models"],
        "properties": {"models": {
            "type": "object", "minProperties": 1, "maxProperties": MAX_MODELS,
            "propertyNames": {"pattern": "^[a-z0-9][a-z0-9-]{0,31}$"}, "additionalProperties": model},
            "levels": {"type": "object", "additionalProperties": False, "minProperties": 1,
                       "description": "What low, medium and high of the model picker mean.",
                       "properties": dict.fromkeys(rule.NAMES, level)}},
    }, indent=1) + "\n"


def _level_rule() -> Any:
    try:
        from scripts.airgap import models_file
    except ModuleNotFoundError:
        import models_file  # type: ignore[no-redef]
    return models_file.level_rule


def models_example() -> str:
    """models.yaml.example: what a model must set, then every other field, commented out with its
    default. Uncommented as it stands, it is a valid file that changes nothing."""
    lines = [f"# yaml-language-server: $schema={MODELS_SCHEMA}",
             "# Generated by scripts/airgap/operator_keys.py --write, do not edit.",
             "# The served reasoning models and each one's settings (docs/deploy.md#models-file). Copy to",
             "# models.yaml beside airgap.env, fill in, and set LLM_MODELS_FILE=models.yaml there. The first",
             "# model is the default one; remove what you do not serve. A field left out keeps its default.",
             "# The site's addresses, Secrets and limits stay in airgap.env.", "models:"]
    for key, label, window in _EXAMPLE_MODELS:
        lines += [f"  {key}:", f"    label: {label}", "    # description:   # one plain line, shown by the deployment",
                  "    # enabled: true  # false keeps the settings and serves nothing"]
        shown: list[str] = []
        for entry in model_entries():
            *groups, leaf = entry.model_field.split(".")
            if entry.name in _MODEL_REQUIRED:
                value = "model-name-in-the-gateway" if entry.name == "LLM_MODEL_REASONING" else str(window)
                lines.append(f"    {leaf}: {value}  # {entry.name}")
                continue
            common = next((n for n, (a, b) in enumerate(zip(shown, groups)) if a != b), min(len(shown), len(groups)))  # noqa: B905
            lines += [f"    # {'  ' * depth}{groups[depth]}:" for depth in range(common, len(groups))]
            shown = groups
            default = "" if entry.default in (None, "") else _shown_default(entry)
            value = ("{}" if entry.model_form == "mapping"
                     else f"[{default.replace(',', ', ')}]" if default and entry.model_form == "list" else default)
            lines.append(f"    # {'  ' * len(groups)}{leaf}: {value}  # {entry.name}: {_model_values(entry)}")
    lines += ["# What low, medium and high of the model picker mean. A level can name one of the models above",
              "# (model: its id); without one the first answers. This is what they mean without the block:",
              "# levels:"]
    lines += [f"#   {level.name}: {{effort: {level.effort}" + (f", plan_steps: {level.plan_steps}" if level.plan_steps else "") + "}"
              for level in _level_rule().DEFAULTS.values()]
    return "\n".join(lines) + "\n"


def _shown_default(entry: OperatorKey) -> str:
    return str(entry.default).lower() if isinstance(entry.default, bool) else str(entry.default)


def models_doc() -> str:
    lines = [MODELS_DOC_BEGIN, "", "| Field | Sets | Values | Default |", "|---|---|---|---|",
             "| `label` | the model's readable name | text | its id |",
             "| `description` | one plain line about the model, shown by the deployment | text | none |",
             "| `enabled` | `false`: the settings are kept and checked, and the model is not served | true, false | true |"]
    lines += [f"| `{entry.model_field}` | `{entry.name}` | {_model_values(entry)} | "
              f"{'required' if entry.name in _MODEL_REQUIRED else _model_default(entry)} |" for entry in model_entries()]
    return "\n".join([*lines, "", MODELS_DOC_END])


def operator_env_keys() -> tuple[str, ...]:
    """Sorted canonical OPERATOR_ENV_KEYS list for `scripts/airgap/common.sh`."""
    return tuple(sorted(entry.name for entry in OPERATOR_KEYS if "shell_snapshot" in entry.surfaces))


def retired_key_names() -> tuple[str, ...]:
    """Sorted canonical retired key names (from `model_config.RETIRED_KEYS`)."""
    return tuple(sorted(key for key, _, _ in RETIRED_KEYS))


def task_bridge_keys() -> tuple[str, ...]:
    """Sorted canonical TASK_OP_KEYS list for `taskfiles/airgap.yml` (operator + retired keys)."""
    names = {entry.name for entry in OPERATOR_KEYS if "task_bridge" in entry.surfaces}
    names.update(retired_key_names())
    return tuple(sorted(names))


def example_keys() -> tuple[str, ...]:
    """Sorted operator keys documented in `airgap.env.example`."""
    return tuple(sorted(entry.name for entry in OPERATOR_KEYS if "example" in entry.surfaces))


def render_operator_env_keys() -> str:
    """Exact `OPERATOR_ENV_KEYS="..."` assignment for `scripts/airgap/common.sh`: one key a line, so that git
    merges two branches that each add a key."""
    return "\n".join(['OPERATOR_ENV_KEYS="', *operator_env_keys(), '"'])


def render_taskfile_bridge() -> str:
    """Exact `env: &operator_env` block for `taskfiles/airgap.yml` (mechanical Verifier diff)."""
    keys = task_bridge_keys()
    lines = [
        "    env: &operator_env",
        f'      TASK_OP_KEYS: "{" ".join(keys)}"',
    ]
    for key in keys:
        lines.append(f"      TASK_{key}: '{{{{.{key}}}}}'")
    return "\n".join(lines)


def check_sync(root: Path) -> list[str]:
    """Verify every declared surface matches this registry. Returns list of drift findings."""
    findings: list[str] = []

    # 1. common.sh OPERATOR_ENV_KEYS
    common_path = root / "scripts" / "airgap" / "common.sh"
    common_text = common_path.read_text(encoding="utf-8")
    m_common = re.search(r'^OPERATOR_ENV_KEYS="([^"]+)"', common_text, re.MULTILINE)
    if not m_common:
        findings.append("scripts/airgap/common.sh: missing OPERATOR_ENV_KEYS assignment")
    else:
        have = m_common.group(1).split()
        want = list(operator_env_keys())
        if have != want:
            missing = sorted(set(want) - set(have))
            extra = sorted(set(have) - set(want))
            if missing or extra:
                findings.append(f"scripts/airgap/common.sh: OPERATOR_ENV_KEYS mismatch (missing={missing}, extra={extra})")
            else:
                findings.append("scripts/airgap/common.sh: OPERATOR_ENV_KEYS is not in canonical sorted order")

    # 1b. common.sh _RETIRED_ENV_KEYS must equal model_config.RETIRED_KEYS: a drift would silently
    # stop file-only retired settings from being exported (and refused).
    m_retired = re.search(r'^_RETIRED_ENV_KEYS="([^"]+)"', common_text, re.MULTILINE)
    if not m_retired:
        findings.append("scripts/airgap/common.sh: missing _RETIRED_ENV_KEYS assignment")
    else:
        have_retired = m_retired.group(1).split()
        want_retired = list(retired_key_names())
        if sorted(have_retired) != want_retired:
            missing_retired = sorted(set(want_retired) - set(have_retired))
            extra_retired = sorted(set(have_retired) - set(want_retired))
            findings.append(
                "scripts/airgap/common.sh: _RETIRED_ENV_KEYS mismatch "
                f"(missing={missing_retired}, extra={extra_retired})"
            )

    # 2. taskfiles/airgap.yml bridge block
    taskfile_path = root / "taskfiles" / "airgap.yml"
    taskfile_text = taskfile_path.read_text(encoding="utf-8")
    expected_block = render_taskfile_bridge()
    if expected_block not in taskfile_text:
        findings.append(
            "taskfiles/airgap.yml: operator_env bridge block does not match `operator_keys.py --taskfile-bridge`"
        )

    # 3. airgap.env.example keys and section headers
    example_path = root / "airgap.env.example"
    example_text = example_path.read_text(encoding="utf-8")
    have_example = set(re.findall(r"(?m)^#?[ \t]*([A-Z][A-Z0-9_]*)=.*", example_text))
    want_example = set(example_keys()) | set(ci_only_example_keys(root))
    if have_example != want_example:
        missing = sorted(want_example - have_example)
        extra = sorted(have_example - want_example)
        findings.append(f"airgap.env.example: key mismatch (missing={missing}, extra={extra})")
    have_sections = set(re.findall(r"(?m)^# --- (.+?) ---$", example_text))
    for entry in OPERATOR_KEYS:
        if "example" in entry.surfaces and entry.section not in have_sections:
            findings.append(f"airgap.env.example: missing section header '# --- {entry.section} ---' for {entry.name}")

    # 4. tests/fixtures/extension-surface.json
    ext_path = root / "tests" / "fixtures" / "extension-surface.json"
    if ext_path.is_file():
        ext = json.loads(ext_path.read_text(encoding="utf-8"))
        have_ext = set(ext.get("current", {}).get("airgap_env_keys", []))
        if have_ext != want_example:
            missing = sorted(want_example - have_ext)
            extra = sorted(have_ext - want_example)
            findings.append(
                f"tests/fixtures/extension-surface.json: airgap_env_keys mismatch (missing={missing}, extra={extra})"
                " (run scripts/extension_surface.py --write)"
            )
        have_ret = set(ext.get("current", {}).get("retired_env_keys", []))
        want_ret = set(retired_key_names())
        if have_ret != want_ret:
            findings.append(
                f"tests/fixtures/extension-surface.json: retired_env_keys mismatch "
                f"(missing={sorted(want_ret - have_ret)}, extra={sorted(have_ret - want_ret)})"
            )

    # 5. Bounds: the chart schema and the preflight tables carry the
    # registry range of every bounded key, so a drifted minimum fails here.
    schema_path = root / "charts" / "rosetta" / "values.schema.json"
    if schema_path.is_file():
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        for entry in OPERATOR_KEYS:
            if entry.helm_path is None or (entry.min_value is None and entry.max_value is None):
                continue
            node: object = schema
            for part in entry.helm_path.split("."):
                node = node.get("properties", {}).get(part) if isinstance(node, dict) else None
            if not isinstance(node, dict):
                findings.append(f"values.schema.json: no schema for {entry.helm_path} ({entry.name})")
            elif (node.get("minimum"), node.get("maximum")) != (entry.min_value, entry.max_value):
                findings.append(
                    f"values.schema.json: {entry.helm_path} range {(node.get('minimum'), node.get('maximum'))}"
                    f" != registry {(entry.min_value, entry.max_value)} ({entry.name})"
                )
    for table in PREFLIGHT_BOUNDS_TABLES:
        for name, (field, minimum, maximum) in getattr(_model_config, table).items():
            key = OPERATOR_KEYS_BY_NAME.get(name)
            if key is None:
                findings.append(f"model_config.{table}: {name} is not a registry key")
            elif (minimum, maximum) != (key.min_value, key.max_value) or not (
                key.helm_path or ""
            ).endswith("." + field) and key.helm_path != field:
                findings.append(
                    f"model_config.{table}: {name} ({field}, {minimum}..{maximum}) != registry"
                    f" ({key.helm_path}, {key.min_value}..{key.max_value})"
                )

    # 6. Tunables: the example block and the chart schema subtree are generated.
    # Both generators, in the order to run them: the fixture is read from what --write gives.
    regenerate = " (run operator_keys.py --write, then scripts/extension_surface.py --write)"
    if _tunables.example_block() not in example_text:
        findings.append("airgap.env.example: the site tunables block differs from scripts/airgap/tunables.py"
                        + regenerate)
    if schema_path.is_file() and schema.get("properties", {}).get("tunables") != _tunables.schema():
        findings.append("values.schema.json: the tunables subtree differs from scripts/airgap/tunables.py"
                        + regenerate)

    # 7. The birth rule: every entry states why it exists, and a rollout or compat key what ends it.
    findings.extend(lifecycle_findings(OPERATOR_KEYS))

    # 8. Keys every site sets: the generated list, and a live (uncommented) example line is one of them.
    if site_sets_block() not in example_text:
        findings.append("airgap.env.example: the keys-every-site-sets block differs from the registry's"
                        " site_sets flags" + regenerate)
    site_sets = {entry.name for entry in site_sets_keys()}
    for name in sorted(set(re.findall(r"(?m)^([A-Z][A-Z0-9_]*)=", example_text)) - site_sets):
        findings.append(f"airgap.env.example: {name} has a live line but is not a site_sets key"
                        " (comment the line out, or set site_sets=True on its entry)")
    for entry in site_sets_keys():
        if "example" not in entry.surfaces:
            findings.append(f"scripts/airgap/operator_keys.py: {entry.name} is site_sets but has no example line")

    # 9. The dictionary of models.yaml, its example and its documentation table are generated.
    for relative, text in ((MODELS_SCHEMA, models_schema()), (MODELS_EXAMPLE, models_example())):
        path = root / relative
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            findings.append(f"{relative}: differs from the registry's model_field entries{regenerate}")
    if models_doc() not in (root / MODELS_DOC).read_text(encoding="utf-8"):
        findings.append(f"{MODELS_DOC}: the models.yaml table differs from the registry's model_field entries{regenerate}")

    # 10. The same for limits.yaml, whose table is src/rosetta/limits.py.
    findings.extend(limits_findings(root))

    # 11. The tools' names, whose table is src/rosetta/tool_names.py.
    findings.extend(f"{name}: the tools' names differ from src/rosetta/tool_names.py{regenerate}"
                    for name, _pattern, text in tool_name_regions()
                    if (root / name).is_file() and text not in (root / name).read_text(encoding="utf-8"))
    return findings


def tool_name_regions() -> list[tuple[str, str, str]]:
    """The copies of the tools' names outside Python: of each its file, the pattern that finds it and its text."""
    table, names = _tunables.tool_names, list(_tunables.tool_names.SOURCES)
    listed = {word: {source: table.listed(table.of(source), word) for source in ("zos", "gitlab")} for word in ("or", "and")}
    chart = json.dumps({"source": dict(table.SOURCES), "all": ", ".join(names), **listed, "admitted": _model_config.ZOS_ADMITTED})
    example = textwrap.fill(f"{', '.join(names[2:])})", 100, initial_indent="# ", subsequent_indent="# ")
    return [
        ("scripts/airgap/common.sh", r'^TOOL_NAMES="[^"]*"', f'TOOL_NAMES="{", ".join(names)}"'),
        ("charts/rosetta/templates/_helpers.tpl", r'^\{\{- define "rosetta\.toolNames" -\}\}[^\n]*',
         f'{{{{- define "rosetta.toolNames" -}}}}{chart}{{{{- end -}}}}'),
        ("charts/rosetta/values.schema.json", r'"enum": \["dataset_read"[^\]]*\]',
         f'"enum": {json.dumps([*_model_config.ZOS_APPROVED_TOOLS, *_model_config.ZOS_LISTING_TOOLS])}'),
        ("airgap.env.example", r"\(catalogue: [^)]*\)", f"(catalogue: {', '.join(names[:2])},\n{example}"),
        ("airgap.env.example", r"The z/OS tools \([^)]*\)", f"The z/OS tools ({', '.join(table.ZOS_TOOLS)})"),
    ]


# --- limits.yaml: the schema, the example, the documentation table, the chart's values schema and
# common.sh's list of names, from src/rosetta/limits.py.
LIMITS_SCHEMA = "scripts/airgap/limits.schema.json"
LIMITS_EXAMPLE = "limits.yaml.example"
LIMITS_DOC_BEGIN = "<!-- limits.yaml: generated by operator_keys.py --write, do not edit -->"
LIMITS_DOC_END = "<!-- end of limits.yaml -->"
_LIMITS = _limits_file.table


def _limit_groups() -> dict[str, list[Any]]:
    groups: dict[str, list[Any]] = {}
    for entry in _LIMITS.LIMITS:
        groups.setdefault(entry.name.partition(".")[0], []).append(entry)
    return groups


def _limit_leaf(entry: Any) -> dict[str, object]:
    if isinstance(entry.default, str):  # a size; its range is limits_file.py's to judge
        return {"type": "string", "pattern": f"^{_LIMITS.SIZE.pattern}$"}
    return {"type": "integer" if isinstance(entry.default, int) else "number",
            "minimum": entry.minimum, "maximum": entry.maximum}


def limits_schema() -> str:
    """limits.schema.json: for an editor; limits_file.py reads the table itself."""
    return json.dumps({
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$comment": "Generated by scripts/airgap/operator_keys.py --write, do not edit.",
        "type": "object", "additionalProperties": False,
        "properties": {group: {"type": "object", "additionalProperties": False, "minProperties": 1, "properties": {
            entry.name.partition(".")[2]: {**_limit_leaf(entry), "default": entry.default, "description": entry.what}
            for entry in entries}} for group, entries in _limit_groups().items()},
    }, indent=2) + "\n"


def limits_example() -> str:
    """limits.yaml.example: every limit at its default, commented out, so a copy changes nothing."""
    lines = ["# yaml-language-server: $schema=scripts/airgap/limits.schema.json",
             "# Generated by scripts/airgap/operator_keys.py --write, do not edit.",
             "# Limits that have no key in airgap.env (docs/deploy.md#limits-file). Copy to limits.yaml beside",
             "# airgap.env, set LIMITS_FILE=limits.yaml there, and write only the limits you change: take the",
             "# \"# \" away before the group's name and before the limit. A limit left out keeps its default."]
    for group, entries in _limit_groups().items():
        lines += ["", f"# {group}:"]
        for entry in entries:
            for text in (entry.what, f"Range: {entry.range()}. {entry.why_not_more()}", f"When reached: {entry.reached}",
                         f"Moves with: {entry.moves_with}"):
                lines += textwrap.wrap(text, 100, initial_indent="#   # ", subsequent_indent="#   #   ")
            lines.append(f"#   {entry.name.partition('.')[2]}: {_LIMITS.shown(entry.default)}")
    return "\n".join(lines) + "\n"


def limits_doc() -> str:
    lines = [LIMITS_DOC_BEGIN, "", "| Limit | Default | Range | What it limits | When it is reached | Why not more | Moves with | Restarts |",
             "|---|---|---|---|---|---|---|---|"]
    for entry in _LIMITS.LIMITS:
        pods = _limits_file.restarts(entry)
        lines.append(f"| `{entry.name}` | {_LIMITS.shown(entry.default)} | {entry.range()} | {entry.what} | "
                     f"{entry.reached} | {entry.why_not_more()} | {entry.moves_with} | {pods} |")
    return "\n".join([*lines, "", LIMITS_DOC_END])


def limits_chart_schema() -> dict[str, object]:
    """The chart schema subtree for `limits`: closed per pod, as the tunables' is."""
    return {"type": "object", "additionalProperties": False, "properties": {
        pod: {"type": "object", "additionalProperties": False, "properties": {
            entry.env[pod]: _limit_leaf(entry) for entry in _LIMITS.LIMITS if pod in entry.env}}
        for pod in _LIMITS.PODS if pod != _LIMITS.SCRIPTS}}


def _limit_env_line() -> str:
    return f'LIMIT_ENV_NAMES="{" ".join(_limits_file.env_names())}"'


def limits_findings(root: Path) -> list[str]:
    again = " (run operator_keys.py --write, then scripts/extension_surface.py --write)"
    held = {LIMITS_SCHEMA: limits_schema(), LIMITS_EXAMPLE: limits_example()}
    findings = [f"{name}: differs from src/rosetta/limits.py{again}" for name, text in held.items()
                if not (root / name).is_file() or (root / name).read_text(encoding="utf-8") != text]
    chart = root / "charts/rosetta/values.schema.json"
    if chart.is_file() and json.loads(chart.read_text(encoding="utf-8"))["properties"].get("limits") != limits_chart_schema():
        findings.append(f"values.schema.json: the limits subtree differs from src/rosetta/limits.py{again}")
    for name, text in ((MODELS_DOC, limits_doc()), ("scripts/airgap/common.sh", f"\n{_limit_env_line()}\n")):
        if text not in (root / name).read_text(encoding="utf-8"):
            findings.append(f"{name}: the generated limits part differs from src/rosetta/limits.py{again}")
    # A limit has one place: what is a key of the operator file is no limit of this file.
    return findings + [f"src/rosetta/limits.py: {name} is an operator key already" for name in _limits_file.env_names()
                       if name in OPERATOR_KEYS_BY_NAME]


def write_generated(root: Path) -> None:
    """Rewrite every generated region: the ones a tunable entry owns, the keys-every-site-sets
    list and the tools' names. The Task bridge is not one."""
    def replace(path: Path, pattern: str, text: str) -> None:
        old = path.read_text(encoding="utf-8")
        new, count = re.subn(pattern, lambda _match: text, old, count=1, flags=re.MULTILINE | re.DOTALL)
        if count != 1:
            raise SystemExit(f"FAIL: {path.relative_to(root)}: generated region not found")
        if new != old:
            path.write_text(new, encoding="utf-8")

    replace(root / "scripts" / "airgap" / "common.sh", r'^OPERATOR_ENV_KEYS="[^"]+"', render_operator_env_keys())
    replace(root / "airgap.env.example",
            re.escape(_tunables.EXAMPLE_BEGIN) + r".*?" + re.escape(_tunables.EXAMPLE_END), _tunables.example_block())
    replace(root / "charts" / "rosetta" / "values.schema.json", r'^    "tunables": [^\n]*(\n      "[A-Z][^\n]*)*$',
            _tunables.schema_lines())
    replace(root / "airgap.env.example",
            re.escape(SITE_SETS_BEGIN) + r".*?" + re.escape(SITE_SETS_END), site_sets_block())
    replace(root / MODELS_DOC, re.escape(MODELS_DOC_BEGIN) + r".*?" + re.escape(MODELS_DOC_END), models_doc())
    replace(root / MODELS_DOC, re.escape(LIMITS_DOC_BEGIN) + r".*?" + re.escape(LIMITS_DOC_END), limits_doc())
    replace(root / "scripts" / "airgap" / "common.sh", r'^LIMIT_ENV_NAMES="[^"]*"', _limit_env_line())
    replace(root / "charts" / "rosetta" / "values.schema.json", r'^    "limits": [^\n]*$',
            f'    "limits": {json.dumps(limits_chart_schema(), separators=(", ", ": "))},')
    for name, pattern, text in tool_name_regions():
        replace(root / name, pattern, text)
    (root / LIMITS_SCHEMA).write_text(limits_schema(), encoding="utf-8")
    (root / LIMITS_EXAMPLE).write_text(limits_example(), encoding="utf-8")
    (root / MODELS_SCHEMA).write_text(models_schema(), encoding="utf-8")
    (root / MODELS_EXAMPLE).write_text(models_example(), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Air-gap operator configuration key registry.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--operator-env-keys", action="store_true", help="Print canonical common.sh OPERATOR_ENV_KEYS.")
    group.add_argument("--taskfile-bridge", action="store_true", help="Print canonical taskfiles/airgap.yml operator_env block.")
    group.add_argument("--check", action="store_true", help="Verify all surfaces match the registry.")
    group.add_argument("--no-effect", metavar="PREFIX", help="Print, after PREFIX, each key of the environment that is "
                                                             "set and has no effect, and why.")
    group.add_argument("--write", action="store_true",
                       help="Rewrite the regions generated from the registry and scripts/airgap/tunables.py "
                            "(not the Task bridge).")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2], help="Repository root.")
    args = parser.parse_args(argv)

    if args.operator_env_keys:
        print(render_operator_env_keys())
        return 0
    if args.taskfile_bridge:
        print(render_taskfile_bridge())
        return 0
    if args.no_effect is not None:
        for line in keys_without_effect(os.environ):
            print(f"{args.no_effect}{line}")
        return 0
    if args.write:
        write_generated(args.root)
        return 0
    if args.check:
        findings = check_sync(args.root)
        if findings:
            for item in findings:
                print(f"FAIL: {item}", file=sys.stderr)
            return 1
        print(f"OK: {len(OPERATOR_KEYS)} operator keys in sync across all surfaces")
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
