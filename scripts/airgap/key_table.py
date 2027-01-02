"""The table of the air-gap operator keys, one row a key: the one list of what an operator may set.

A row states the key's type, default, limits and place in the chart, and why the key exists. The checks, the
values for the chart, the example file, the lists of common.sh and the documentation are all read from it.
scripts/airgap/operator_keys.py compares and writes what is generated; scripts/airgap/tunables.py declares the site
tunables, and each of those is a row here too. Standard library only, as everything that runs on the bastion."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Literal

try:
    from scripts.airgap import presets as _presets
    from scripts.airgap import tunables as _tunables
except ModuleNotFoundError:
    # Run as a file (`python3 -I`): search sibling after stdlib.
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import presets as _presets  # type: ignore[no-redef]
    import tunables as _tunables  # type: ignore[no-redef]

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
    # How the text is read where the type does not say it: a name of key_forms.READERS.
    form: str = ""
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
        site_sets=True, form="any", lifecycle="site-fact",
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
    OperatorKey(
        "QDRANT_DATA_SIZE", _SEC_CLUSTER, "str", "500Gi",
        "Site sizing override for Qdrant data PVC (Ki/Mi/Gi/Ti; immutable after StatefulSet creation).",
        _EX_QDRANT,
        form="bytes", lifecycle="site-fact",
    ),
    OperatorKey(
        "QDRANT_SNAPSHOT_SIZE", _SEC_CLUSTER, "str", "500Gi",
        "Site sizing override for Qdrant snapshot PVC (Ki/Mi/Gi/Ti; immutable after StatefulSet creation).",
        _EX_QDRANT,
        form="bytes", lifecycle="site-fact",
    ),
    OperatorKey(
        "QDRANT_CPU_REQUEST", _SEC_CLUSTER, "str", "4",
        "Site sizing override for Qdrant container CPU request.",
        _EX_QDRANT,
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "QDRANT_MEMORY_REQUEST", _SEC_CLUSTER, "str", "16Gi",
        "Site sizing override for Qdrant container memory request.",
        _EX_QDRANT,
        form="bytes", lifecycle="capacity",
    ),
    OperatorKey(
        "QDRANT_CPU_LIMIT", _SEC_CLUSTER, "str", "8",
        "Site sizing override for Qdrant container CPU limit (must be >= request).",
        _EX_QDRANT,
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "QDRANT_MEMORY_LIMIT", _SEC_CLUSTER, "str", "32Gi",
        "Site sizing override for Qdrant container memory limit (must be >= request).",
        _EX_QDRANT,
        form="bytes", lifecycle="capacity",
    ),
    OperatorKey(
        "INGEST_CPU_REQUEST", _SEC_CLUSTER, "str", "4",
        "Site sizing override for ingest Job CPU request.",
        _EX_MAP, helm_path="ingest.resources.requests.cpu",
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "INGEST_MEMORY_REQUEST", _SEC_CLUSTER, "str", "8Gi",
        "Site sizing override for ingest Job memory request.",
        _EX_MAP, helm_path="ingest.resources.requests.memory",
        form="bytes", lifecycle="capacity",
    ),
    OperatorKey(
        "INGEST_CPU_LIMIT", _SEC_CLUSTER, "str", "16",
        "Site sizing override for ingest Job CPU limit (must be >= request).",
        _EX_MAP, helm_path="ingest.resources.limits.cpu",
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "INGEST_MEMORY_LIMIT", _SEC_CLUSTER, "str", "32Gi",
        "Site sizing override for ingest Job memory limit (must be >= request).",
        _EX_MAP, helm_path="ingest.resources.limits.memory",
        form="bytes", lifecycle="capacity",
    ),
    OperatorKey(
        "AGENT_CPU_REQUEST", _SEC_CLUSTER, "str", "250m",
        "Site sizing override for the agent container CPU request.",
        _EX_MAP, helm_path="resources.agent.requests.cpu",
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "AGENT_MEMORY_REQUEST", _SEC_CLUSTER, "str", "512Mi",
        "Site sizing override for the agent container memory request.",
        _EX_MAP, helm_path="resources.agent.requests.memory",
        form="bytes", lifecycle="capacity",
    ),
    OperatorKey(
        "AGENT_CPU_LIMIT", _SEC_CLUSTER, "str", "2",
        "Site sizing override for the agent container CPU limit (must be >= request).",
        _EX_MAP, helm_path="resources.agent.limits.cpu",
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "AGENT_MEMORY_LIMIT", _SEC_CLUSTER, "str", "2Gi",
        "Site sizing override for the agent container memory limit (must be >= request).",
        _EX_MAP, helm_path="resources.agent.limits.memory",
        form="bytes", lifecycle="capacity",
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
        site_sets=True, form="address", lifecycle="site-fact",
    ),
    OperatorKey(
        "EMBED_BASE_URL", _SEC_INFERENCE, "str", "",
        "Embedding endpoint base URL (defaults to GATEWAY_BASE_URL).",
        _EX_CHART, helm_path="models.embedding.baseUrl", chart_env=("EMBED_BASE_URL",),
        site_sets=True, form="address", lifecycle="site-fact",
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
        site_sets=True, form="address", lifecycle="site-fact",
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
        "One line for a list of settings that belong together (docs/deploy.md#settings-preset). A key that you set yourself wins; unset keeps the shipped settings.",
        frozenset({"shell_snapshot", "example", "preflight"}), allowed_values=_presets.CHOICES,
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
        model_field="reasoning.standard.simple", acts_with="LLM_EFFORT_TRANSPORT=top_level/chat_template", form="effort", lifecycle="capacity",
    ),
    OperatorKey(
        "LLM_REASONING_EFFORT_COMPLEX", _SEC_INFERENCE, "enum", "medium",
        "Reasoning effort for complex prompts (must be listed in LLM_REASONING_EFFORTS).",
        _EX_CHART, helm_path="models.reasoning.reasoningEffortComplex",
        chart_env=("LLM_REASONING_EFFORT_COMPLEX",), allowed_values=("low", "medium", "high", "xhigh"),
        model_field="reasoning.standard.complex", acts_with="LLM_EFFORT_TRANSPORT=top_level/chat_template", form="effort", lifecycle="capacity",
    ),
    OperatorKey(
        "LLM_REASONING_EFFORTS", _SEC_INFERENCE, "str", "low,medium,xhigh",
        "Comma-separated ascending subset of low/medium/high/xhigh accepted by the served template.",
        _EX_CHART, helm_path="models.reasoning.reasoningEfforts",
        chart_env=("LLM_REASONING_EFFORTS",),
        model_field="reasoning.efforts", model_form="list", model_items=("low", "medium", "high", "xhigh"), form="efforts", lifecycle="site-fact",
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
        model_field="request.extra_body", model_form="mapping", form="request body", lifecycle="site-fact",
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
        form="seconds", lifecycle="capacity",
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
        form="lenient switch", lifecycle="switch",
    ),
    OperatorKey(
        "RERANK_BASE_URL", _SEC_RERANK, "str", "",
        "Reranker endpoint base URL (defaults to GATEWAY_BASE_URL, then EMBED_BASE_URL fallback).",
        _EX_CHART, helm_path="models.rerank.baseUrl", chart_env=("RERANK_BASE_URL",),
        acts_with="", form="address", lifecycle="site-fact",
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
        form="any", lifecycle="site-fact",
    ),

    # --- Gateway API key ---
    OperatorKey(
        "GATEWAY_API_KEY_SECRET", _SEC_GW_KEY, "secret-ref", "",
        "Operator-created Kubernetes Secret name holding LiteLLM gateway virtual keys.",
        _EX_MAP, helm_path="gateway.apiKeySecretName",
        site_sets=True, form="any", lifecycle="site-fact",
    ),
    OperatorKey(
        "GATEWAY_API_KEY_SECRET_KEY", _SEC_GW_KEY, "secret-ref", "",
        "Shared data-key name inside GATEWAY_API_KEY_SECRET (empty keeps legacy per-leg keys).",
        _EX_MAP, helm_path="gateway.apiKeySecretKey",
        form="any", lifecycle="compat",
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
        acts_with="", form="address", lifecycle="site-fact",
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
        form="collector", lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENOBSERVE_RUN_AS_ID", _SEC_TRACING, "int", None,
        "Non-root UID/GID/fsGroup for bundled OpenObserve on plain Kubernetes (Kind only; 1..65535).",
        _EX_MAP, helm_path="openobserve.runAsId", min_value=1, max_value=65535,
        form="user id", lifecycle="interlock",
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
        form="only true", lifecycle="switch",
    ),
    OperatorKey(
        "SERVICEMONITOR_ENABLED", _SEC_METRICS, "bool", None,
        "Decouple ServiceMonitor rendering from METRICS_ENABLED (unset follows METRICS_ENABLED).",
        _EX_MAP, helm_path="metrics.serviceMonitor.enabled",
        form="optional switch", lifecycle="derived",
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
        form="namespaces", lifecycle="site-fact",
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
        form="volume", lifecycle="site-fact",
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
        site_sets=True, form="host name", lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_PROVIDER_URL", _SEC_OWUI, "str", "",
        "HTTPS OIDC discovery URL ending in /.well-known/openid-configuration.",
        _EX_CHART, helm_path="openwebui.oidc.providerUrl", chart_env=("OPENID_PROVIDER_URL",),
        site_sets=True, form="provider address", lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_CLIENT_ID", _SEC_OWUI, "str", "",
        "OIDC client identifier registered with the site identity provider.",
        _EX_CHART, helm_path="openwebui.oidc.clientId", chart_env=("OAUTH_CLIENT_ID",),
        site_sets=True, form="client id", lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_GROUP_CLAIM", _SEC_OWUI, "str", "groups",
        "ID-token claim carrying group names.",
        _EX_CHART, helm_path="openwebui.oidc.groupClaim", chart_env=("OAUTH_GROUP_CLAIM",),
        form="claim", lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_ROLES_CLAIM", _SEC_OWUI, "str", "roles",
        "ID-token claim carrying role names.",
        _EX_CHART, helm_path="openwebui.oidc.rolesClaim", chart_env=("OAUTH_ROLES_CLAIM",),
        form="claim", lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_ALLOWED_ROLES", _SEC_OWUI, "str", "",
        "Comma-separated roles allowed to sign in to Open WebUI (must not contain * or signed-in).",
        _EX_CHART, helm_path="openwebui.oidc.allowedRoles", chart_env=("OAUTH_ALLOWED_ROLES",),
        site_sets=True, form="roles", lifecycle="interlock",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_ADMIN_ROLES", _SEC_OWUI, "str", "",
        "Comma-separated roles granted Open WebUI admin access (must not contain * or signed-in).",
        _EX_CHART, helm_path="openwebui.oidc.adminRoles", chart_env=("OAUTH_ADMIN_ROLES",),
        site_sets=True, form="roles", lifecycle="interlock",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_SCOPES", _SEC_OWUI, "str", "openid email profile groups offline_access",
        "Space-separated OIDC scopes requested at sign-in (must include openid).",
        _EX_CHART, helm_path="openwebui.oidc.scopes", chart_env=("OAUTH_SCOPES",),
        form="scopes", lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_EMAIL_CLAIM", _SEC_OWUI, "str", "email",
        "ID-token claim carrying the user email address.",
        _EX_CHART, helm_path="openwebui.oidc.emailClaim", chart_env=("OAUTH_EMAIL_CLAIM",),
        form="claim", lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_OIDC_USERNAME_CLAIM", _SEC_OWUI, "str", "name",
        "ID-token claim carrying the user display name.",
        _EX_CHART, helm_path="openwebui.oidc.usernameClaim", chart_env=("OAUTH_USERNAME_CLAIM",),
        form="claim", lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_IDP_EGRESS_CIDRS", _SEC_OWUI, "str", "",
        "Comma-separated IPv4 CIDRs permitted in rag-openwebui egress NetworkPolicy for the IdP.",
        _EX_MAP, helm_path="openwebui.idpEgress.cidrs",
        site_sets=True, form="cidrs", lifecycle="site-fact",
    ),
    OperatorKey(
        "OPENWEBUI_IDP_EGRESS_PORT", _SEC_OWUI, "int", 443,
        "TCP port for Open WebUI IdP back-channel egress (1..65535).",
        _EX_MAP, helm_path="openwebui.idpEgress.port", min_value=1, max_value=65535,
        form="port", lifecycle="site-fact",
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
        "MANUAL_ACCESS_FILE", _SEC_OWUI, "str", "",
        "Name of the manual-access*.yaml file beside the operator file: which Open WebUI groups read which documents (docs/deploy.md#manual-access). Unset, every user reads every document.",
        frozenset({"shell_snapshot", "example", "preflight"}),
        lifecycle="interlock",
    ),
    OperatorKey(
        "OPENWEBUI_RATINGS_ENABLED", _SEC_OWUI, "bool", None,
        "Enable thumbs up/down answer ratings in Open WebUI (unset follows FEEDBACK_ENABLED).",
        _EX_MAP, helm_path="openwebui.ratings.enabled",
        lifecycle="derived",
    ),
    OperatorKey(
        "OPENWEBUI_REFERENCES_ENABLED", _SEC_OWUI, "bool", False,
        "Numbers in an answer are small links to their excerpts, and one section at the end lists the sources by document (docs/agent.md#references-by-source). Needs ANSWER_EXCERPT_NUMBERS_ENABLED=true.",
        _EX_MAP - {"task_bridge"}, helm_path="openwebui.referencesBySource",
        lifecycle="rollout", exit_evidence="readers who used both forms say which one they want: graduate to the default or retire the key",
        review_by="2027-03-01",
    ),
    OperatorKey(
        "OPENWEBUI_STORAGE_SIZE", _SEC_OWUI, "str", "10Gi",
        "RWO PVC size for rag-openwebui-data (Mi/Gi/Ti).",
        _EX_MAP, helm_path="openwebui.storageSize",
        form="volume", lifecycle="site-fact",
    ),

    # --- Team tools: Splunk gateway (default OFF) ---
    OperatorKey(
        "SPLUNK_GATEWAY_ENABLED", _SEC_TEAM, "bool", False,
        "Deploy the Splunk gateway, which the agent searches through (requires a Splunk tool in TOOL_RESEARCH_TOOLS).",
        _EX_MAP, helm_path="teamTools.splunk.enabled",
        lifecycle="switch",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_SECRET", _SEC_TEAM, "secret-ref", "",
        "Operator-created Secret name, data key splunk-mcp-token.",
        _EX_MAP, helm_path="teamTools.splunk.secretName",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CONFIG_FILE", _SEC_TEAM, "path", "",
        "Site gateway configuration JSON file (never committed); its content becomes the gateway ConfigMap.",
        _EX_MAP, helm_path="teamTools.splunk.config",
        form="file", lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CA_FILE", _SEC_TEAM, "path", "",
        "PEM file of the CA that issued the Splunk management-port certificate (never committed).",
        _EX_MAP, helm_path="teamTools.splunk.caBundle",
        form="certificates", lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_EGRESS_CIDRS", _SEC_TEAM, "str", "",
        "Comma-separated IPv4 CIDRs of the Splunk management port for the gateway egress (required when enabled).",
        _EX_MAP, helm_path="teamTools.splunk.splunkEgress.cidrs",
        form="cidrs", lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_EGRESS_PORT", _SEC_TEAM, "int", 8089,
        "TCP port of the Splunk management port for the gateway egress (1..65535).",
        _EX_MAP, helm_path="teamTools.splunk.splunkEgress.port", min_value=1, max_value=65535,
        form="port", lifecycle="site-fact",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CPU_REQUEST", _SEC_TEAM, "str", "50m",
        "Site sizing override for the gateway container CPU request.",
        _EX_MAP, helm_path="teamTools.splunk.resources.requests.cpu",
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_MEMORY_REQUEST", _SEC_TEAM, "str", "128Mi",
        "Site sizing override for the gateway container memory request.",
        _EX_MAP, helm_path="teamTools.splunk.resources.requests.memory",
        form="bytes", lifecycle="capacity",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_CPU_LIMIT", _SEC_TEAM, "str", "500m",
        "Site sizing override for the gateway container CPU limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.splunk.resources.limits.cpu",
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "SPLUNK_GATEWAY_MEMORY_LIMIT", _SEC_TEAM, "str", "512Mi",
        "Site sizing override for the gateway container memory limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.splunk.resources.limits.memory",
        form="bytes", lifecycle="capacity",
    ),

    # --- Team tools: GitLab gateway (default OFF) ---
    OperatorKey(
        "GITLAB_GATEWAY_ENABLED", _SEC_TEAM_GITLAB, "bool", False,
        "Deploy the GitLab gateway, which the agent reads through (requires a GitLab tool in TOOL_RESEARCH_TOOLS).",
        _EX_MAP, helm_path="teamTools.gitlab.enabled",
        lifecycle="switch",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_SECRET", _SEC_TEAM_GITLAB, "secret-ref", "",
        "Operator-created Secret name, data key gitlab-token.",
        _EX_MAP, helm_path="teamTools.gitlab.secretName",
        lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CONFIG_FILE", _SEC_TEAM_GITLAB, "path", "",
        "Site gateway configuration JSON file (never committed); its content becomes the gateway ConfigMap.",
        _EX_MAP, helm_path="teamTools.gitlab.config",
        form="file", lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CA_FILE", _SEC_TEAM_GITLAB, "path", "",
        "PEM file of the CA that issued the GitLab HTTPS certificate (never committed).",
        _EX_MAP, helm_path="teamTools.gitlab.caBundle",
        form="certificates", lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_EGRESS_CIDRS", _SEC_TEAM_GITLAB, "str", "",
        "Comma-separated IPv4 CIDRs of the GitLab HTTPS endpoint for the gateway egress (required when enabled).",
        _EX_MAP, helm_path="teamTools.gitlab.gitlabEgress.cidrs",
        form="cidrs", lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_EGRESS_PORT", _SEC_TEAM_GITLAB, "int", 443,
        "TCP port of the GitLab HTTPS endpoint for the gateway egress (1..65535).",
        _EX_MAP, helm_path="teamTools.gitlab.gitlabEgress.port", min_value=1, max_value=65535,
        form="port", lifecycle="site-fact",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CPU_REQUEST", _SEC_TEAM_GITLAB, "str", "50m",
        "Site sizing override for the gateway container CPU request.",
        _EX_MAP, helm_path="teamTools.gitlab.resources.requests.cpu",
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_MEMORY_REQUEST", _SEC_TEAM_GITLAB, "str", "128Mi",
        "Site sizing override for the gateway container memory request.",
        _EX_MAP, helm_path="teamTools.gitlab.resources.requests.memory",
        form="bytes", lifecycle="capacity",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_CPU_LIMIT", _SEC_TEAM_GITLAB, "str", "500m",
        "Site sizing override for the gateway container CPU limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.gitlab.resources.limits.cpu",
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "GITLAB_GATEWAY_MEMORY_LIMIT", _SEC_TEAM_GITLAB, "str", "512Mi",
        "Site sizing override for the gateway container memory limit (must be >= request).",
        _EX_MAP, helm_path="teamTools.gitlab.resources.limits.memory",
        form="bytes", lifecycle="capacity",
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
        form="data key", lifecycle="derived",
    ),
    OperatorKey(
        "ZOS_READ_DATASET_ALLOWLIST", _SEC_ZOS, "str", "",
        "Comma-separated exact dataset or PDS(MEMBER) names the bridge may read (this or ZOS_READ_LIBRARY_ALLOWLIST is required when enabled), or the word security-product: no list, the site's security product alone decides.",
        _EX_MAP, helm_path="zosRead.datasetAllowlist",
        form="data sets", lifecycle="interlock",
    ),
    OperatorKey(
        "ZOS_READ_LIBRARY_ALLOWLIST", _SEC_ZOS, "str", "",
        "Comma-separated exact library (partitioned dataset) names; each admits a read of any one named member, never the bare library or a wildcard, and with member_list enabled one bounded listing of its members (ADR-0012 D2 as amended).",
        _EX_MAP, helm_path="zosRead.libraryAllowlist",
        form="libraries", lifecycle="interlock",
    ),
    OperatorKey(
        "SITE_MAP_FILE", _SEC_ZOS, "str", "",
        "Name of the site-map*.yaml file beside the operator file: the site's systems, symbols and library kinds in search order, for the tool-research planner (docs/deploy.md#site-map). A hint where to look; it permits nothing.",
        frozenset({"shell_snapshot", "example", "preflight"}),
        acts_with="", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_READ_ENABLED_TOOLS", _SEC_ZOS, "str", "dataset_read",
        "Bridge tools, a subset of dataset_read, job_status, jes_spool_read (ADR-0012 D7), member_list (needs ZOS_READ_LIBRARY_ALLOWLIST), dataset_list (finds data set names by a pattern whose first qualifier is written out), dataset_lines (finds the lines of one long data set that hold a text), and uss_read and uss_list (a text file and a directory of z/OS UNIX; they need ZOS_READ_DATASET_ALLOWLIST=security-product, ADR-0035).",
        _EX_MAP, helm_path="zosRead.enabledTools",
        form="bridge tools", lifecycle="interlock",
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
        acts_with=f"ZOS_READ_ENABLED ZOS_READ_ENABLED_TOOLS={'/'.join(_tunables.tool_names.JOB_TOOLS)}", form="job names", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_READ_JES_OWNER_PREFIXES", _SEC_ZOS, "str", "",
        "Comma-separated JES owner prefixes for the opt-in JES tools.",
        _EX_MAP, helm_path="zosRead.jesOwnerPrefixes",
        acts_with=f"ZOS_READ_ENABLED ZOS_READ_ENABLED_TOOLS={'/'.join(_tunables.tool_names.JOB_TOOLS)}", form="job owners", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_READ_SPOOL_DDS", _SEC_ZOS, "str", "",
        "Comma-separated DD names of job output that jes_spool_read may read beside the two job logs, such as CEEDUMP,SYSUDUMP,SYSOUT; it can hold customer data. Empty: the logs only.",
        _EX_MAP - {"task_bridge"}, helm_path="zosRead.spoolDds",
        acts_with="ZOS_READ_ENABLED ZOS_READ_ENABLED_TOOLS=jes_spool_read", form="DD names", lifecycle="interlock",
    ),
    OperatorKey(
        "ZOS_READ_PROGRAM_READER", _SEC_ZOS, "bool", False,
        "The model may read one load module as text: its sections, what it calls, its messages, its instructions and the place that failed. The z/OS security product decides which; constants in a program are shown.",
        _EX_MAP - {"task_bridge"}, helm_path="zosRead.programReader",
        acts_with="ZOS_READ_ENABLED TOOL_RESEARCH_ENABLED", lifecycle="interlock",
    ),
    OperatorKey(
        "ZOS_READ_JAVA_READER", _SEC_ZOS, "bool", False,
        "The model may read one Java class of a z/OS UNIX file as text: its fields and methods, what it calls, its instructions and the line of a stack trace. The z/OS security product decides which; constants in a class are shown.",
        _EX_MAP - {"task_bridge"}, helm_path="zosRead.javaReader",
        acts_with="ZOS_READ_ENABLED TOOL_RESEARCH_ENABLED", lifecycle="interlock",
    ),
    OperatorKey(
        "ZOS_READ_PROGRAM_MAP", _SEC_ZOS, "bool", False,
        "The model may ask for the call map of a program: which programs it calls and those call, up to 20 in one read, with the files, DBRMs and CICS commands of each and what could not be followed. The z/OS security product decides which programs are read.",
        _EX_MAP - {"task_bridge"}, helm_path="zosRead.programMap",
        acts_with="ZOS_READ_ENABLED TOOL_RESEARCH_ENABLED ZOS_READ_PROGRAM_READER", lifecycle="interlock",
    ),
    OperatorKey(
        "DECOMPILER_ENABLED", _SEC_ZOS, "bool", False,
        "The model may ask for C of a load module that a C compiler made. A decompiler (Ghidra) in a pod of its own makes it; it gets the program from the connector, with possible secrets masked, and reaches nothing.",
        _EX_MAP - {"task_bridge"}, helm_path="decompiler.enabled",
        acts_with="ZOS_READ_ENABLED TOOL_RESEARCH_ENABLED ZOS_READ_PROGRAM_READER|ZOS_SYSTEMS_FILE", lifecycle="switch",
    ),
    OperatorKey(
        "DECOMPILER_SECRET", _SEC_ZOS, "secret-ref", "",
        "Operator-created Secret, data key decompiler-token: the connectors' bearer to the decompiler (required when enabled).",
        _EX_MAP - {"task_bridge"}, helm_path="decompiler.secretName",
        acts_with="ZOS_READ_ENABLED DECOMPILER_ENABLED", lifecycle="site-fact",
    ),
    OperatorKey(
        "DECOMPILER_PROFILE", _SEC_ZOS, "str", "",
        "Digest of the sealed profile that the decompiler runs with, from a file decompiler-profile*.json beside the operator file; empty: the profile in the image.",
        _EX_MAP - {"task_bridge"}, helm_path="decompiler.profile.digest",
        acts_with="ZOS_READ_ENABLED DECOMPILER_ENABLED", form="digest", lifecycle="site-fact",
    ),
    OperatorKey(
        "DECOMPILER_CPU_REQUEST", _SEC_ZOS, "str", "1",
        "Site sizing override for the decompiler container CPU request.",
        _EX_MAP - {"task_bridge"}, helm_path="decompiler.resources.requests.cpu",
        acts_with="ZOS_READ_ENABLED DECOMPILER_ENABLED", form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "DECOMPILER_MEMORY_REQUEST", _SEC_ZOS, "str", "1Gi",
        "Site sizing override for the decompiler container memory request.",
        _EX_MAP - {"task_bridge"}, helm_path="decompiler.resources.requests.memory",
        acts_with="ZOS_READ_ENABLED DECOMPILER_ENABLED", form="bytes", lifecycle="capacity",
    ),
    OperatorKey(
        "DECOMPILER_CPU_LIMIT", _SEC_ZOS, "str", "2",
        "Site sizing override for the decompiler container CPU limit (must be >= request).",
        _EX_MAP - {"task_bridge"}, helm_path="decompiler.resources.limits.cpu",
        acts_with="ZOS_READ_ENABLED DECOMPILER_ENABLED", form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "DECOMPILER_MEMORY_LIMIT", _SEC_ZOS, "str", "3Gi",
        "Site sizing override for the decompiler container memory limit (must be >= request).",
        _EX_MAP - {"task_bridge"}, helm_path="decompiler.resources.limits.memory",
        acts_with="ZOS_READ_ENABLED DECOMPILER_ENABLED", form="bytes", lifecycle="capacity",
    ),
    OperatorKey(
        "ZOS_FTP_HOST", _SEC_ZOS, "str", "",
        "z/OS FTP host name or IPv4 address the bridge connects to (required when enabled).",
        _EX_MAP, helm_path="zosRead.ftp.host",
        form="z/OS host", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_HOST_IP", _SEC_ZOS, "str", "",
        "The one IPv4 address of the z/OS host for the bridge egress rule (defaults to an IPv4 ZOS_FTP_HOST).",
        _EX_MAP, helm_path="zosRead.ftp.hostIp",
        form="IPv4", lifecycle="derived",
    ),
    OperatorKey(
        "ZOS_FTP_PORT", _SEC_ZOS, "int", 21,
        "z/OS FTP control port (1..65535).",
        _EX_MAP, helm_path="zosRead.ftp.port", min_value=1, max_value=65535,
        form="port", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_PASSIVE_PORTS", _SEC_ZOS, "str", "",
        "FIRST-LAST, the server's FTP.DATA PASSIVEDATAPORTS for the bridge egress (required when enabled).",
        _EX_MAP, helm_path="zosRead.ftp.passivePorts",
        form="port range", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_TRANSPORT_MODE", _SEC_ZOS, "enum", "",
        "Pinned transport, ftps (verified, fail closed) or plain (owner-accepted); no default, no fallback.",
        _EX_MAP, helm_path="zosRead.ftp.transportMode", allowed_values=("ftps", "plain"),
        form="transport", lifecycle="interlock",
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
        form="codec", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_DATASET_FORM", _SEC_ZOS, "str", "",
        "How the bridge writes a data set name on the FTP wire: '{dsn}', optionally after //; unset: '{dsn}'; "
        "auto: the bridge tries the known forms and keeps the first that reads.",
        _EX_MAP, helm_path="zosRead.ftp.datasetForm",
        form="data set form", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_MEMBER_FORM", _SEC_ZOS, "str", "",
        "How the bridge writes a member name on the FTP wire: '{dsn}({member})' or '{dsn}'({member}), optionally "
        "after //; unset: '{dsn}({member})'; auto: the bridge tries the known forms and keeps the first that reads.",
        _EX_MAP, helm_path="zosRead.ftp.memberForm",
        form="member form", lifecycle="site-fact",
    ),
    OperatorKey(
        "ZOS_FTP_MAX_SESSIONS", _SEC_ZOS, "int", 0,
        "FTP sessions the bridge holds open at once at most; a further call waits in the bridge, up to its FTP "
        "timeout, and is then answered as timed out. Unset or 0: no limit. It bounds the connections the bridge "
        "holds open, not what a stalled FTP server still counts as logged on after the bridge closed its side "
        "(docs/deploy.md#zos-session-cap).",
        _EX_MAP, helm_path="zosRead.ftp.maxSessions", min_value=0, max_value=32,
        form="sessions", lifecycle="capacity",
    ),
    OperatorKey(
        "ZOS_BRIDGE_CPU_REQUEST", _SEC_ZOS, "str", "50m",
        "Site sizing override for the bridge container CPU request.",
        _EX_MAP, helm_path="zosRead.resources.requests.cpu",
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "ZOS_BRIDGE_MEMORY_REQUEST", _SEC_ZOS, "str", "128Mi",
        "Site sizing override for the bridge container memory request.",
        _EX_MAP, helm_path="zosRead.resources.requests.memory",
        form="bytes", lifecycle="capacity",
    ),
    OperatorKey(
        "ZOS_BRIDGE_CPU_LIMIT", _SEC_ZOS, "str", "500m",
        "Site sizing override for the bridge container CPU limit (must be >= request).",
        _EX_MAP, helm_path="zosRead.resources.limits.cpu",
        form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "ZOS_BRIDGE_MEMORY_LIMIT", _SEC_ZOS, "str", "512Mi",
        "Site sizing override for the bridge container memory limit (must be >= request).",
        _EX_MAP, helm_path="zosRead.resources.limits.memory",
        form="bytes", lifecycle="capacity",
    ),
    OperatorKey(
        "ZOS_BRIDGE_NODES", _SEC_ZOS, "str", "",
        "Optional comma-separated node names (kubernetes.io/hostname values) the bridge pod must run on, so "
        "the site permits a few node addresses; empty keeps today's scheduling.",
        _EX_MAP, helm_path="zosRead.nodeNames",
        form="nodes", lifecycle="site-fact",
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
        form="tools", lifecycle="switch",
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
        form="data key", lifecycle="derived",
    ),
    # splunk_search (ADR-0017 D4): the agent as the Splunk gateway's one caller, and the site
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
        "faster failed-steps search), job_number (the field that holds SMF30JNM) and system (the field that holds "
        "SMF30SID, the system a step ran on); job_end_value (the job-end subtype, 5; needs job_number) turns on the searches "
        "over whole jobs, with started (the job-start field) and bad_code_from (a bad code when the question gives none) (unset: no SMF 30 templates).",
        _EX_MAP, helm_path="toolResearch.splunk.smf.smf30",
        acts_with="TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS=splunk_search", form="SMF names", lifecycle="site-fact",
    ),
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_SMF14_15", _SEC_TOOL_RESEARCH, "str", "",
        "Site names of the SMF 14 and 15 records for splunk_search, comma-separated name=value: index, "
        "sourcetype, retention_days, job, dataset, record_type, and optionally system (the field that holds the system "
        "id; with it here and in the SMF 62 key, the searches over data set use are offered) (unset: no SMF 14/15 templates).",
        _EX_MAP, helm_path="toolResearch.splunk.smf.smf14_15",
        acts_with="TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS=splunk_search", form="SMF names", lifecycle="site-fact",
    ),
    OperatorKey(
        "TOOL_RESEARCH_SPLUNK_SMF62_64", _SEC_TOOL_RESEARCH, "str", "",
        "Site names of the SMF 62 and 64 records for splunk_search, comma-separated name=value: index, "
        "sourcetype, retention_days, job, dataset, record_type, and optionally system (as for SMF 14/15), opened (the "
        "field that says whether the open succeeded) and opened_value (what it holds when it did, 1 when left out) "
        "(unset: no SMF 62/64 templates).",
        _EX_MAP, helm_path="toolResearch.splunk.smf.smf62_64",
        acts_with="TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS=splunk_search", form="SMF names", lifecycle="site-fact",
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
    # The GitLab tools (ADR-0017 D4): the agent as the GitLab gateway's one caller.
    OperatorKey(
        "TOOL_RESEARCH_GITLAB_SECRET", _SEC_TOOL_RESEARCH, "secret-ref", "",
        "Operator-created Secret name holding the agent's own bearer for the GitLab gateway (key agent-secret, at "
        f"least 32 characters; required with {_tunables.tool_names.listed(_tunables.tool_names.of('gitlab'), 'or')} "
        "listed), read by the agent and the gateway; never GITLAB_GATEWAY_SECRET.",
        _EX_MAP, helm_path="toolResearch.gitlab.secretName",
        acts_with=f"TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS={'/'.join(_tunables.tool_names.of('gitlab'))}", lifecycle="site-fact",
    ),
    # --- Tools that the site wrote itself (default OFF) ---
    OperatorKey(
        "SITE_TOOLS_ENABLED", _SEC_TOOL_RESEARCH, "bool", False,
        "The model may call tools that the site wrote itself. Their code runs in a pod of its own that reaches nothing; site_tools.py deploy puts them live (docs/deploy.md#site-tools).",
        _EX_MAP - {"task_bridge"}, helm_path="siteTools.enabled",
        acts_with="TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS", lifecycle="switch",
    ),
    OperatorKey(
        "SITE_TOOLS_CPU_REQUEST", _SEC_TOOL_RESEARCH, "str", "100m",
        "Site sizing override for the CPU request of the pod that runs the site's own tools.",
        _EX_MAP - {"task_bridge"}, helm_path="siteTools.resources.requests.cpu",
        acts_with="TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS SITE_TOOLS_ENABLED", form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "SITE_TOOLS_CPU_LIMIT", _SEC_TOOL_RESEARCH, "str", "2",
        "Site sizing override for its CPU limit (must be >= request). With less than 1 even a short tool can be stopped after its second.",
        _EX_MAP - {"task_bridge"}, helm_path="siteTools.resources.limits.cpu",
        acts_with="TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS SITE_TOOLS_ENABLED", form="cpu", lifecycle="capacity",
    ),
    OperatorKey(
        "SITE_TOOLS_MEMORY_REQUEST", _SEC_TOOL_RESEARCH, "str", "256Mi",
        "Site sizing override for its memory request, at most 1Gi, which is its fixed limit.",
        _EX_MAP - {"task_bridge"}, helm_path="siteTools.resources.requests.memory",
        acts_with="TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS SITE_TOOLS_ENABLED", form="bytes", lifecycle="capacity",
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
        form="time", lifecycle="site-fact",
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
        form="seconds", lifecycle="capacity",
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
        form="lines", lifecycle="interlock",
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
    raise RuntimeError("an operator key is declared twice (key_table.py and tunables.py hold one list)")

# The sections whose keys, their switch among them, act only with these (OperatorKey.acts_with).
SECTION_ACTS_WITH = {
    _SEC_RERANK: "RERANK_ENABLED", _SEC_CONTEXT: "CONTEXTUAL_EMBED_ENABLED", _SEC_FEEDBACK: "FEEDBACK_ENABLED",
    _SEC_OWUI: "OPENWEBUI_ENABLED", _SEC_TEAM: "SPLUNK_GATEWAY_ENABLED", _SEC_TEAM_GITLAB: "GITLAB_GATEWAY_ENABLED",
    _SEC_ZOS: "ZOS_READ_ENABLED", _SEC_TOOL_RESEARCH: "TOOL_RESEARCH_ENABLED TOOL_RESEARCH_TOOLS",
    _SEC_SITE_EVAL: "SITE_EVAL_ENABLED",
}
