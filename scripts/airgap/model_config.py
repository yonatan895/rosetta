"""Pure validation of resolved nonsecret model configuration for air-gap launchers.

network_policy and the *_config validators are the one owner of their rules,
shared by validate.sh (this module's main), airgap:config check
(config_tool.py) and map_values.py.
"""

from __future__ import annotations

import json
import math
import os
import re
import ssl
import sys
from collections.abc import Mapping
from fractions import Fraction
from typing import Any
from urllib.parse import urlsplit

try:
    from scripts.airgap import limits_file, presets, systems_file, tunables
except ModuleNotFoundError:
    # Run as a file (python3 -I): the sibling, searched after the standard library.
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import limits_file  # type: ignore[no-redef]
    import presets  # type: ignore[no-redef]
    import systems_file  # type: ignore[no-redef]
    import tunables  # type: ignore[no-redef]

tool_names = tunables.tool_names
REASONING_INTEGER_FIELDS = {
    "LLM_MAX_MODEL_LEN": ("maxModelLen", 512, 1048576),
    "LLM_RESERVED_OUTPUT_TOKENS": ("reservedOutputTokens", 128, 65536),
    "LLM_THINKING_RESERVE_TOKENS_SIMPLE": ("thinkingReserveTokensSimple", 0, 65536),
    "LLM_THINKING_RESERVE_TOKENS_COMPLEX": ("thinkingReserveTokensComplex", 0, 65536),
    # Chat history caps: prior turns kept, characters kept per prior turn.
    "CHAT_MAX_TURNS": ("chatMaxTurns", 1, 200),
    "CHAT_MAX_PRIOR_TURN_CHARS": ("chatMaxPriorTurnChars", 200, 200000),
    # Retrieval depth: hits per answer, chunks kept per manual.
    "ANSWER_HIT_LIMIT": ("answerHitLimit", 1, 100),
    "RETRIEVE_MAX_CHUNKS_PER_DOC": ("retrieveMaxChunksPerDoc", 1, 100),
    # Tokens priced per pasted image, then pasted-image limits (only the agent
    # hop reads them): config.Settings bounds.
    "LLM_IMAGE_TOKEN_RESERVE": ("imageTokenReserve", 256, 65536),
    "CHAT_IMAGE_MAX_BYTES": ("chatImageMaxBytes", 1024, 20971520),
    "CHAT_IMAGE_MAX_COUNT": ("chatImageMaxCount", 1, 8),
    "CHAT_IMAGE_MAX_PIXELS": ("chatImageMaxPixels", 4096, 33554432),
}
# Dense embed request bounds for the ingest Job: config.Settings bounds.
INGEST_INTEGER_FIELDS = {
    "EMBED_REQUEST_MAX_CHARS": ("embedRequestMaxChars", 1000, 1000000),
    "EMBED_REQUEST_MAX_INPUTS": ("embedRequestMaxInputs", 1, 256),
    # Operator bounds inside the unbounded Settings field; default 120.
    "QDRANT_INGEST_TIMEOUT_S": ("qdrantIngestTimeoutSeconds", 30, 600),
}
# Decimal seconds for the ingest Job: operator bounds inside the
# unbounded Settings float (default 60); the agent's embed timeout is not keyed.
INGEST_SECONDS_FIELDS = {
    "EMBED_TIMEOUT_S": ("embedTimeoutSeconds", 10, 600),
}
# Embedding-model input bound: operator bounds inside the Settings
# 0..1000000 (unset keeps 0 = unbounded). It decides refusal, so one value
# renders into every pod that reads it (agent + ingest).
EMBEDDING_INTEGER_FIELDS = {
    "EMBED_MAX_INPUT_CHARS": ("maxInputChars", 1000, 1000000),
}
REASONING_EFFORT_FIELDS = {
    "LLM_REASONING_EFFORT_SIMPLE": "reasoningEffortSimple",
    "LLM_REASONING_EFFORT_COMPLEX": "reasoningEffortComplex",
}
REASONING_EFFORTS = ("low", "medium", "high", "xhigh")
# Mirrors config.Settings defaults; tests pin both sides.
REASONING_EFFORT_DEFAULTS = {"LLM_REASONING_EFFORT_SIMPLE": "medium", "LLM_REASONING_EFFORT_COMPLEX": "medium",
                             "LLM_REASONING_EFFORTS": "low,medium,xhigh"}
# Model request arguments. Mirrors rosetta.model_args, which the
# bastion preflight cannot import; tests pin the constants and the refusals of
# both sides in step. Empty keeps the application default.
EXTRA_BODY_KEY = "LLM_EXTRA_BODY"
EXTRA_BODY_MAX_CHARS = 4096
EXTRA_BODY_PROTECTED_KEYS = ("model", "messages", "stream", "stream_options")
EXTRA_BODY_OWNED_KEYS = {
    "max_tokens": "LLM_RESERVED_OUTPUT_TOKENS and the thinking reserves",
    "max_completion_tokens": "LLM_RESERVED_OUTPUT_TOKENS and the thinking reserves",
    "temperature": "LLM_TEMPERATURE",
    "reasoning_effort": "LLM_EFFORT_TRANSPORT and the effort settings",
}
EFFORT_TRANSPORT_KEY = "LLM_EFFORT_TRANSPORT"
# A site tunable (tunables.py) whose effort must also be served and sent (require_plan_effort_sent).
PLAN_EFFORT_KEY = "TOOL_RESEARCH_PLAN_EFFORT"
EFFORT_TRANSPORTS = ("top_level", "chat_template", "none")
MODEL_ARGUMENT_ENV_KEYS = (EXTRA_BODY_KEY, EFFORT_TRANSPORT_KEY)
# Prompt-count source. Mirrors config.TOKEN_COUNT_SOURCES; a test pins both
# sides. Empty keeps the application default (auto).
TOKEN_COUNT_SOURCE_KEY = "LLM_TOKEN_COUNT_SOURCE"
TOKEN_COUNT_SOURCES = ("tokenize", "completion_usage", "auto", "estimate")
# Antecedent-anchored follow-up retrieval: optional boolean (default on).
FOLLOWUP_ANCHOR_KEY = "CHAT_FOLLOWUP_ANCHOR_ENABLED"
# Optional booleans; empty keeps the Settings default (coding mode, candidate
# selection and neighbour expansion on; SPL mode, pasted images and research mode off).
CODING_MODE_KEY = "ANSWER_CODING_MODE_ENABLED"
SPL_MODE_KEY = "ANSWER_SPL_MODE_ENABLED"
CHAT_IMAGES_KEY = "CHAT_IMAGES_ENABLED"
RESEARCH_MODE_KEY = "RESEARCH_MODE_ENABLED"
SELECT_KEY = "ANSWER_SELECT_ENABLED"
EXPAND_KEY = "ANSWER_EXPAND_ENABLED"
REASONING_ENV_KEYS = (*REASONING_INTEGER_FIELDS, *REASONING_EFFORT_FIELDS, "LLM_REASONING_EFFORTS", "LLM_STREAM",
                      *MODEL_ARGUMENT_ENV_KEYS, TOKEN_COUNT_SOURCE_KEY, FOLLOWUP_ANCHOR_KEY, CODING_MODE_KEY,
                      SPL_MODE_KEY, CHAT_IMAGES_KEY, RESEARCH_MODE_KEY, SELECT_KEY, EXPAND_KEY)

# Request admission and total deadline. Empty keeps the chart default
# (deadline 270; admission 4/4/30; body cap/budget 24/128 MiB); zero is an
# explicit selection. Limits match config.Settings and the chart schema. The
# route timeout (the Open WebUI Route's HAProxy timeout, chart route.timeoutSeconds) is
# ROUTE_TIMEOUT_S, 300 s while unset; a nonzero request deadline stays at least 1 s below it.
# Its range is the chart schema's: no agent deadline can use a route timeout above 3600 s
# (the request deadline's own ceiling), which would only hold a silent connection open.
ROUTE_TIMEOUT_SECONDS = 300
ROUTE_TIMEOUT_KEY = "ROUTE_TIMEOUT_S"
ROUTE_TIMEOUT_RANGE = (1, 3600)
# ADR-0017 D6's interim rule: a tool-research turn's operation deadline (its own deadline when
# set, else the request deadline) stays below 300 s until the paced slow-model check over the
# whole path; a raised route timeout alone does not lift it. LONG_ANSWER_CHECK_PASSED=true
# (the operator's record of the check, tunables.long_answers_allowed) lifts it, and the route timeout's bound is then the
# deadline's (decided 2026-12-10).
OPERATION_DEADLINE_INTERIM_S = 300
REQUEST_INTEGER_FIELDS = {
    "REQUEST_DEADLINE_S": ("requestDeadlineSeconds", 0, 3600),
    "REQUEST_MAX_CONCURRENT": ("requestMaxConcurrent", 0, 1000),
    "REQUEST_QUEUE_MAX": ("requestQueueMax", 0, 1000),
    # Request-body bounds, bytes per agent replica; budget >= cap.
    "REQUEST_MAX_BODY_BYTES": ("requestMaxBodyBytes", 1048576, 268435456),
    "REQUEST_BODY_BUDGET_BYTES": ("requestBodyBudgetBytes", 1048576, 4294967296),
}
# Chart defaults (charts/rosetta/values.yaml, a test pins them) that the
# budget >= cap rule compares an empty side against.
REQUEST_BODY_DEFAULTS = {"requestMaxBodyBytes": 25165824, "requestBodyBudgetBytes": 134217728}
# The chart's requestQueueWaitSeconds, which the agent gets while REQUEST_QUEUE_WAIT_S is unset.
REQUEST_QUEUE_WAIT_DEFAULT_S = 30
REQUEST_WAIT_KEY = "REQUEST_QUEUE_WAIT_S"  # chart requestQueueWaitSeconds, 0..300, decimal
REQUEST_ENV_KEYS = (*REQUEST_INTEGER_FIELDS, REQUEST_WAIT_KEY, ROUTE_TIMEOUT_KEY)

MODEL_CONFIG_KEYS = (
    "GATEWAY_BASE_URL", "EMBED_BASE_URL", "EMBED_MODEL",
    "LLM_BASE_URL", "LLM_MODEL_REASONING", "RERANK_BASE_URL",
    "CONTEXT_LLM_BASE_URL", "CONTEXT_LLM_MODEL", "CONTEXTUAL_EMBED_ENABLED",
    *REASONING_ENV_KEYS,
    *REQUEST_ENV_KEYS,
    *INGEST_INTEGER_FIELDS,
    *INGEST_SECONDS_FIELDS,
    *EMBEDDING_INTEGER_FIELDS,
)

# Operator booleans that fail closed on any non-boolean spelling. One parser
# for preflight and the values mapper (map_values.strict_bool wraps it).
OPERATOR_BOOL_KEYS = (
    "CONTEXTUAL_EMBED_ENABLED",
    "INGEST_REINGEST", "INGEST_AUTHORIZE_FROM_CATALOG", "LLM_STREAM", "AGENT_NETWORK_POLICY",
    "FEEDBACK_ENABLED", "OPENWEBUI_ENABLED", "CHAT_FOLLOWUP_ANCHOR_ENABLED", "ANSWER_CODING_MODE_ENABLED",
    "ANSWER_SPL_MODE_ENABLED", "OPENWEBUI_RATINGS_ENABLED", "CHAT_IMAGES_ENABLED", "RESEARCH_MODE_ENABLED",
    "ANSWER_SELECT_ENABLED", "ANSWER_EXPAND_ENABLED", "SPLUNK_GATEWAY_ENABLED", "GITLAB_GATEWAY_ENABLED",
    "ZOS_READ_ENABLED", "ZOS_READ_DRY_RUN", "ZOS_FTP_PLAIN_ACCEPTED", "TOOL_RESEARCH_ENABLED",
    "SITE_EVAL_ENABLED", tunables.LONG_ANSWER_KEY, tunables.LONG_ANSWER_FIRST_NAME, "ZOS_READ_DATASET_ATTRIBUTES",
)

# Agent ingress NetworkPolicy: default ON; the allow-list names
# extra namespaces that may reach the agent HTTP port.
NETWORK_POLICY_KEY = "AGENT_NETWORK_POLICY"
NETWORK_POLICY_NAMESPACES_KEY = "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES"
_DNS_LABEL = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")


# The operator boolean keys' one reading (tunables.py, where a lifted range reads its key too).
parse_strict_bool = tunables.parse_strict_bool


# Keys earlier releases honoured and the current code ignores: any non-empty value refuses, so an
# upgrade cannot silently run with a different registry, namespace, embedding origin or tracing.
# (key, retiring commit, fixed migration text).
RETIRED_KEYS: tuple[tuple[str, str, str], ...] = (
    ("REGISTRY_INTERNAL", "547d04d", "set INTERNAL_REGISTRY and remove it"),
    ("OPENSHIFT_NAMESPACE", "547d04d", "set NAMESPACE and remove it"),
    (
        "VLLM_BASE_URL",
        "547d04d",
        ("set EMBED_BASE_URL to the old value plus /v1 (clients append /embeddings to a base "
         "that must end in /v1; do not repeat /v1), then remove it"),
    ),
    (
        "JAEGER_ENABLED",
        "d7765dc",
        "remove it; OTEL_EXPORTER_OTLP_ENDPOINT selects the collector (off disables tracing)",
    ),
    (
        "JAEGER_QUERY_URL",
        "d7765dc",
        "remove it; airgap:smoke reads TRACE_QUERY_URL, TRACE_QUERY_USER and TRACE_QUERY_PASSWORD",
    ),
    (
        "AGENT_ROUTE",
        "013b33b",
        ("remove it; no Route reaches the agent any more (ADR-0018). Check for one first "
         "(oc get route rag-agent): deploy deletes it before the release"),
    ),
    (
        "UI_ENABLED",
        "8a5e606",
        "remove it; the operator console was removed and Open WebUI is the only front end",
    ),
    (
        "INGEST_ALIAS_PUBLISH",
        "fe60a89",
        "remove it; in-place ingest is retired and alias-published generations are always used",
    ),
    (
        "CHAT_CONDENSE_ENABLED",
        "fe60a89",
        "remove it; follow-up anchoring (CHAT_FOLLOWUP_ANCHOR_ENABLED) replaced query condensation",
    ),
    (
        "QDRANT_TAG",
        "60f9df2",
        "remove it; the Qdrant image tag is always derived from QDRANT_IMAGE, the pin load.sh pushes",
    ),
    (
        "QDRANT_STORAGE_SIZE",
        "60f9df2",
        ("set each of QDRANT_DATA_SIZE and QDRANT_SNAPSHOT_SIZE that is not already set to this value, "
         "then remove it"),
    ),
    (
        "NAME_SWEEP_MAX_PAGES",
        "60f9df2",
        ("remove it; a name sweep reads pages of 128 candidates, so its page bound follows "
         "from NAME_SWEEP_MAX_CHUNKS; to keep the bound this value set, keep NAME_SWEEP_MAX_CHUNKS "
         "at most 128 times it"),
    ),
    (
        "QUERY_HEBREW_VARIANT_MAX_TERMS",
        "60f9df2",
        "remove it; the Hebrew prefix variants add at most 1024 terms to one sparse query",
    ),
    (
        "ANSWER_CUT_OFF_LINE_ENABLED",
        "60f9df2",
        "remove it; an answer cut by the length limit after some text was shown always ends with the cut-off line",
    ),
    (
        "ZOS_READ_APPROVED_ROLES",
        "d22cca9",
        ("set ZOS_TOOL_GROUPS to the Open WebUI groups whose members may use z/OS reads, with every "
         "OPENWEBUI_OIDC_ADMIN_ROLES value among them, and remove it; the agent now asks for the user's group on "
         "every read"),
    ),
    (
        "SPLUNK_GATEWAY_APPROVED_ROLES",
        "d22cca9",
        ("set SPLUNK_TOOL_GROUPS to the Open WebUI groups whose members may use the Splunk tools, with every "
         "OPENWEBUI_OIDC_ADMIN_ROLES value among them, and remove it"),
    ),
    (
        "GITLAB_GATEWAY_APPROVED_ROLES",
        "d22cca9",
        ("set GITLAB_TOOL_GROUPS to the Open WebUI groups whose members may use the GitLab tools, with every "
         "OPENWEBUI_OIDC_ADMIN_ROLES value among them, and remove it"),
    ),
    (
        "TEAM_TOOLS_GROUP_ID",
        "d22cca9",
        ("set SPLUNK_TOOL_GROUPS and GITLAB_TOOL_GROUPS to group names, not ids, and remove it; a Team model's tool "
         "server is granted to the same groups"),
    ),
    (
        "ARGOCD_PROJECT",
        "02afbb7",
        ("remove it: every deploy goes through Helm now; if Argo CD deployed this namespace, first go back to Helm "
         "with the release that did (argo-cd in its own docs/deploy.md)"),
    ),
)


# d53595e's example pointed OTEL_EXPORTER_OTLP_ENDPOINT at the bundled Jaeger
# Service. Any set endpoint now means an external collector (no OpenObserve),
# so that value would drop every trace silently.
OTEL_ENDPOINT_KEY = "OTEL_EXPORTER_OTLP_ENDPOINT"
_RETIRED_JAEGER_HOST = re.compile(r"jaeger(\.[a-z0-9-]+\.svc(\.[a-z0-9.-]*)?)?")
_JAEGER_ENDPOINT_MESSAGE = (
    "points at the retired in-cluster Jaeger; unset it to use the bundled OpenObserve "
    "collector, or set your external collector"
)


def _points_at_retired_jaeger(raw: str) -> bool:
    candidate = raw.strip()
    if "://" not in candidate:
        return False  # not a URL: the endpoint validator refuses it with its own message
    try:
        host = urlsplit(candidate).hostname or ""
    except ValueError:
        return False
    return _RETIRED_JAEGER_HOST.fullmatch(host.lower().rstrip(".")) is not None


def require_no_retired_keys(values: Mapping[str, str]) -> None:
    """Refuse every retired key that carries a non-empty value, and a tracing
    endpoint naming the retired in-cluster Jaeger Service. One fixed message
    lists them all; values are never echoed. Empty or absent is fine."""
    lines = [
        f"  {key} (retired in {ref}): {text}"
        for key, ref, text in RETIRED_KEYS
        if values.get(key, "") != ""
    ]
    if _points_at_retired_jaeger(values.get(OTEL_ENDPOINT_KEY, "")):
        lines.append(f"  {OTEL_ENDPOINT_KEY} (retired in d7765dc): {_JAEGER_ENDPOINT_MESSAGE}")
    if lines:
        raise ValueError(
            "retired airgap.env keys are set and no longer read; apply the migration "
            "or empty/remove each key before any cluster change:\n" + "\n".join(lines)
        )



def network_policy(values: Mapping[str, str]) -> tuple[bool, list[str]]:
    """(enabled, allowed namespaces) for the agent ingress NetworkPolicy. The list is comma-separated
    DNS-1123 labels (no spaces, empties or repeats); anything else, or a list with the policy
    disabled, fails closed. Diagnostics name the key, never the value."""
    enabled = parse_strict_bool(NETWORK_POLICY_KEY, values.get(NETWORK_POLICY_KEY, ""), True)
    raw = values.get(NETWORK_POLICY_NAMESPACES_KEY, "")
    names = raw.split(",") if raw != "" else []
    if any(_DNS_LABEL.fullmatch(name) is None for name in names):
        raise ValueError(
            f"{NETWORK_POLICY_NAMESPACES_KEY} must be comma-separated namespace names "
            "(lowercase DNS-1123 labels, no spaces)"
        )
    if len(set(names)) != len(names):
        raise ValueError(f"{NETWORK_POLICY_NAMESPACES_KEY} must not repeat a namespace")
    if names and not enabled:
        raise ValueError(
            f"{NETWORK_POLICY_NAMESPACES_KEY} requires {NETWORK_POLICY_KEY} to be enabled: "
            "refusing an allow-list for a policy that is not rendered"
        )
    return enabled, names


# Answer-feedback service (ADR-0005), default OFF. The enabled flag
# is a strict boolean; the secret is the operator-created Secret holding the
# bearer token; size and retention are the operator's data decisions.
FEEDBACK_DEFAULT_STORAGE_SIZE = "10Gi"
FEEDBACK_DEFAULT_RETENTION_DAYS = 180  # ADR-0005; Settings bounds 1..3650
# Site tunables (tunables.py) of the agent, which starts with one only with the store on.
STORE_ADDITIONS = ("FEEDBACK_LIVE_AND_FAILED_ENABLED", "FEEDBACK_REPLAY_ENABLED")
_DNS_SUBDOMAIN = re.compile(r"[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?")
_QUANTITY = re.compile(r"[1-9][0-9]*(?:Mi|Gi|Ti)")


def feedback_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The feedback service selection, or None while off. Shapes are checked whenever a key is set,
    the secret only when enabled. Enabling without the agent NetworkPolicy fails closed (the bearer
    token would be the only ingress control). Diagnostics name the key, never the value."""
    enabled = parse_strict_bool("FEEDBACK_ENABLED", values.get("FEEDBACK_ENABLED", ""), False)
    secret = values.get("FEEDBACK_SECRET", "")
    if secret and (len(secret) > 253 or _DNS_SUBDOMAIN.fullmatch(secret) is None):
        raise ValueError("FEEDBACK_SECRET must be a DNS-subdomain Secret name")
    size = values.get("FEEDBACK_STORAGE_SIZE", "") or FEEDBACK_DEFAULT_STORAGE_SIZE
    if _QUANTITY.fullmatch(size) is None:
        raise ValueError("FEEDBACK_STORAGE_SIZE must be a quantity such as 10Gi (Mi, Gi or Ti)")
    raw_days = values.get("FEEDBACK_RETENTION_DAYS", "")
    days = FEEDBACK_DEFAULT_RETENTION_DAYS
    if raw_days != "":
        if re.fullmatch(r"[0-9]+", raw_days) is None or not 1 <= int(raw_days) <= 3650:
            raise ValueError("FEEDBACK_RETENTION_DAYS must be an integer from 1 to 3650")
        days = int(raw_days)
    if not enabled:
        for key in STORE_ADDITIONS:
            raw = values.get(key, "")
            if raw and tunables.BY_NAME[key].parse(raw):
                raise ValueError(f"{key}=true needs FEEDBACK_ENABLED=true")
        return None
    if not secret:
        raise ValueError("FEEDBACK_SECRET is required when FEEDBACK_ENABLED=true "
                         "(operator-created Secret with data key service-token)")
    if not parse_strict_bool(NETWORK_POLICY_KEY, values.get(NETWORK_POLICY_KEY, ""), True):
        raise ValueError(
            f"FEEDBACK_ENABLED=true requires {NETWORK_POLICY_KEY} to be enabled: the "
            "feedback store's agent-only ingress limit is the NetworkPolicy; refusing to "
            "expose it on a bearer token alone"
        )
    return {"enabled": True, "secretName": secret, "storageSize": size, "retentionDays": days}


# Scheduled site evaluation, default off: the chart's siteEval values (one CronJob and one
# claim, both rag-site-eval). Unset keeps the chart default; the load defaults are the
# maintainer's (2026-12-08), the bounds as built and awaiting his decision. Bounds match
# values.schema.json (operator_keys.py --check compares them).
SITE_EVAL_INTEGER_FIELDS = {
    "SITE_EVAL_WINDOW_MINUTES": ("windowMinutes", 30, 720),
    "SITE_EVAL_MAX_CALLS": ("maxCalls", 102, 20000),
    "SITE_EVAL_ROWS": ("rows", 48, 400),
    "SITE_EVAL_CONCURRENCY": ("concurrency", 1, 4),
    "SITE_EVAL_STOP_AFTER_FAILURES": ("stopAfterFailures", 1, 10),
}
SITE_EVAL_SECONDS_FIELDS = {
    "SITE_EVAL_PAUSE_S": ("pauseSeconds", 0, 60),
}
_HH_MM = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def site_eval_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's siteEval values: only the keys the operator set, or None while none is
    set, so an unset key renders nothing. Every set key is checked whatever the switch says, but
    SITE_EVAL_ARMS: the arms check runs in preflight, before any render, and the value passes
    through as typed. Diagnostics name the key and its range, never the value."""
    result: dict[str, object] = {}
    if values.get("SITE_EVAL_ENABLED", "") != "":
        result["enabled"] = parse_strict_bool("SITE_EVAL_ENABLED", values["SITE_EVAL_ENABLED"], False)
    start = values.get("SITE_EVAL_START", "")
    if start != "":
        if _HH_MM.fullmatch(start) is None:
            raise ValueError("SITE_EVAL_START must be a time HH:MM from 00:00 to 23:59")
        result["start"] = start
    result.update(_bounded_integers(values, SITE_EVAL_INTEGER_FIELDS))
    for name, (field, minimum, maximum) in SITE_EVAL_SECONDS_FIELDS.items():
        raw = values.get(name, "")
        if raw == "":
            continue
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw) or not minimum <= float(raw) <= maximum:
            raise ValueError(f"{name} must be a number from {minimum} to {maximum}")
        result[field] = float(raw) if "." in raw else int(raw)
    # The night's own agent process admits REQUEST_MAX_CONCURRENT requests (0: any number);
    # wider batches would be refused, each refusal a failed call. Known here only when both
    # keys are set; the night refuses the same plan with a record.
    admitted = values.get("REQUEST_MAX_CONCURRENT", "")
    width = result.get("concurrency")
    if isinstance(width, int) and re.fullmatch(r"[0-9]{1,6}", admitted) and 0 < int(admitted) < width:
        raise ValueError("SITE_EVAL_CONCURRENCY must not exceed REQUEST_MAX_CONCURRENT when that is set")
    if values.get("SITE_EVAL_ARMS", "") != "":
        # Verbatim: the arms check runs in preflight, before any render; the night parses it.
        result["arms"] = values["SITE_EVAL_ARMS"]
    return result or None


# Optional Open WebUI docs front end (ADR-0007). Default retention 30 days; the
# chart's purge sidecar enforces it.
OPENWEBUI_DEFAULT_RETENTION_DAYS = 30
OPENWEBUI_DEFAULT_STORAGE_SIZE = "10Gi"
_HOSTNAME = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)+")
_PROVIDER_URL = re.compile(r"https://[^\s/]+(?:/\S*)?/\.well-known/openid-configuration")
_CLAIM = re.compile(r"[A-Za-z0-9_:/.-]+")
_SCOPES = re.compile(r"[A-Za-z0-9_:/.-]+(?: [A-Za-z0-9_:/.-]+)*")
# The roles-claim value the IdP issues to every signed-in user (docs/deploy.md).
OPENWEBUI_BASELINE_ROLE = "signed-in"
# The chart's scope set (values.yaml openwebui.oidc.scopes); AD FS sites set their own.
OPENWEBUI_DEFAULT_SCOPES = "openid email profile groups offline_access"
_NAME_LIST = re.compile(r"[^,\s]+(?:,[^,\s]+)*")
_CIDR = re.compile(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}/(?:[0-9]|[12][0-9]|3[0-2])")


_PEM_BLOCK = re.compile(r"-----BEGIN ([A-Z0-9 ]+)-----\r?\n(.*?)-----END \1-----", re.DOTALL)


def pem_certificates(text: str) -> bool:
    """True when text is only PEM CERTIFICATE blocks (whitespace between) that OpenSSL all loads.
    For the IdP, Splunk gateway and z/OS FTPS CA bundles; files/openwebui/ca_trust.py applies the
    same rule to the IdP bundle in the pod."""
    blocks = list(_PEM_BLOCK.finditer(text))
    if not blocks or _PEM_BLOCK.sub("", text).strip():
        return False
    for block in blocks:
        if block.group(1) != "CERTIFICATE":
            return False
        try:
            der = ssl.PEM_cert_to_DER_cert(block.group(0) + "\n")
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=der)
        except (ValueError, ssl.SSLError):
            return False
    return True


def openwebui_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The Open WebUI selection as chart values, or None while off. Shapes are checked whenever a key
    is set; Secret, host, OIDC client, roles and IdP CIDRs only when enabled (at least one CIDR: IdP
    egress is NetworkPolicy ipBlocks, which cannot match DNS). Diagnostics name keys, never values."""
    enabled = parse_strict_bool("OPENWEBUI_ENABLED", values.get("OPENWEBUI_ENABLED", ""), True)
    secret = values.get("OPENWEBUI_SECRET", "")
    if secret and (len(secret) > 253 or _DNS_SUBDOMAIN.fullmatch(secret) is None):
        raise ValueError("OPENWEBUI_SECRET must be a DNS-subdomain Secret name")
    host = values.get("OPENWEBUI_HOST", "")
    if host and (len(host) > 253 or _HOSTNAME.fullmatch(host) is None):
        raise ValueError("OPENWEBUI_HOST must be a lowercase DNS host name (no scheme or path)")
    raw_days = values.get("OPENWEBUI_RETENTION_DAYS", "")
    days = OPENWEBUI_DEFAULT_RETENTION_DAYS
    if raw_days != "":
        if re.fullmatch(r"[0-9]+", raw_days) is None or not 1 <= int(raw_days) <= 3650:
            raise ValueError("OPENWEBUI_RETENTION_DAYS must be an integer from 1 to 3650")
        days = int(raw_days)
    size = values.get("OPENWEBUI_STORAGE_SIZE", "") or OPENWEBUI_DEFAULT_STORAGE_SIZE
    if _QUANTITY.fullmatch(size) is None:
        raise ValueError("OPENWEBUI_STORAGE_SIZE must be a quantity such as 10Gi (Mi, Gi or Ti)")
    provider = values.get("OPENWEBUI_OIDC_PROVIDER_URL", "")
    if provider and _PROVIDER_URL.fullmatch(provider) is None:
        raise ValueError("OPENWEBUI_OIDC_PROVIDER_URL must be the https://.../.well-known/"
                         "openid-configuration URL of the identity team's client")
    client_id = values.get("OPENWEBUI_OIDC_CLIENT_ID", "")
    if client_id and (len(client_id) > 255 or re.search(r"[\s,]", client_id)):
        raise ValueError("OPENWEBUI_OIDC_CLIENT_ID must not contain spaces or commas")
    claims = {}
    for key, default in (("OPENWEBUI_OIDC_GROUP_CLAIM", "groups"),
                         ("OPENWEBUI_OIDC_ROLES_CLAIM", "roles"),
                         ("OPENWEBUI_OIDC_EMAIL_CLAIM", "email"),
                         ("OPENWEBUI_OIDC_USERNAME_CLAIM", "name")):
        claims[key] = values.get(key, "") or default
        if _CLAIM.fullmatch(claims[key]) is None:
            raise ValueError(f"{key} must be a claim name (letters, digits, _ : / . -)")
    scopes = values.get("OPENWEBUI_OIDC_SCOPES", "") or OPENWEBUI_DEFAULT_SCOPES
    if _SCOPES.fullmatch(scopes) is None or "openid" not in scopes.split(" "):
        raise ValueError("OPENWEBUI_OIDC_SCOPES must be space-separated scope names "
                         "including openid")
    roles = {}
    for key in ("OPENWEBUI_OIDC_ALLOWED_ROLES", "OPENWEBUI_OIDC_ADMIN_ROLES"):
        roles[key] = values.get(key, "")
        if roles[key] and _NAME_LIST.fullmatch(roles[key]) is None:
            raise ValueError(f"{key} must be a comma-separated list of role names")
        # Revocation through the IdP needs a roles claim on every sign-in, so the
        # IdP issues the baseline value signed-in to every user (docs/deploy.md,
        # AD FS). It, or *, in a role list would admit every signed-in user.
        if set(roles[key].split(",")) & {"*", OPENWEBUI_BASELINE_ROLE}:
            raise ValueError(f"{key} must not contain * or {OPENWEBUI_BASELINE_ROLE} (the baseline "
                             "role every signed-in user carries)")
    cidrs = [part.strip() for part in values.get("OPENWEBUI_IDP_EGRESS_CIDRS", "").split(",")
             if part.strip()]
    for cidr in cidrs:
        if _CIDR.fullmatch(cidr) is None or any(int(o) > 255 for o in cidr.split("/")[0].split(".")):
            raise ValueError("OPENWEBUI_IDP_EGRESS_CIDRS must be comma-separated IPv4 CIDRs")
    if len(set(cidrs)) != len(cidrs):
        raise ValueError("OPENWEBUI_IDP_EGRESS_CIDRS must not repeat a CIDR")
    raw_port = values.get("OPENWEBUI_IDP_EGRESS_PORT", "") or "443"
    if re.fullmatch(r"[0-9]{1,5}", raw_port) is None or not 1 <= int(raw_port) <= 65535:
        raise ValueError("OPENWEBUI_IDP_EGRESS_PORT must be a TCP port from 1 to 65535")
    # Ratings: unset writes no chart value, so the chart follows
    # feedback.enabled; an explicit spelling is carried, false included. True needs the store
    # (the chart refuses it too).
    raw_ratings = values.get("OPENWEBUI_RATINGS_ENABLED", "")
    ratings = (None if raw_ratings == ""
               else parse_strict_bool("OPENWEBUI_RATINGS_ENABLED", raw_ratings, False))
    if ratings and not parse_strict_bool("FEEDBACK_ENABLED", values.get("FEEDBACK_ENABLED", ""), False):
        raise ValueError("OPENWEBUI_RATINGS_ENABLED=true requires FEEDBACK_ENABLED=true: Open WebUI "
                         "ratings are stored only by the agent's feedback store (ADR-0005)")
    if not enabled:
        return None
    required = {"OPENWEBUI_SECRET": secret, "OPENWEBUI_HOST": host,
                "OPENWEBUI_OIDC_PROVIDER_URL": provider, "OPENWEBUI_OIDC_CLIENT_ID": client_id,
                **roles, "OPENWEBUI_IDP_EGRESS_CIDRS": cidrs}
    missing = [key for key, value in required.items() if not value]
    if missing:
        # The service CA is not an operator input on the live path (deploy.sh
        # fetches it); map_values enforces it only for dry-run rendering.
        # One fixed message: key names only, never values.
        raise ValueError("Open WebUI is enabled by default (ADR-0008) but required inputs are "
                         f"missing: {', '.join(missing)}. Set them, or opt out with "
                         "OPENWEBUI_ENABLED=false")
    return {
        "enabled": True,
        "secretName": secret,
        "host": host,
        "retentionDays": days,
        "storageSize": size,
        "oidc": {
            "providerUrl": provider,
            "clientId": client_id,
            "groupClaim": claims["OPENWEBUI_OIDC_GROUP_CLAIM"],
            "rolesClaim": claims["OPENWEBUI_OIDC_ROLES_CLAIM"],
            "allowedRoles": roles["OPENWEBUI_OIDC_ALLOWED_ROLES"],
            "adminRoles": roles["OPENWEBUI_OIDC_ADMIN_ROLES"],
            "scopes": scopes,
            "emailClaim": claims["OPENWEBUI_OIDC_EMAIL_CLAIM"],
            "usernameClaim": claims["OPENWEBUI_OIDC_USERNAME_CLAIM"],
        },
        "idpEgress": {"cidrs": cidrs, "port": int(raw_port)},
        **({} if ratings is None else {"ratings": {"enabled": ratings}}),
    }


# Team tools (ADR-0015): the Splunk gateway behind Open WebUI, default OFF. The chart mounts the
# site config and CA at a fixed path the config must name; the gateway's start-up checks are
# repeated so a refusal stops before any cluster change, not as a crash-looping pod. Diagnostics
# name keys, never values.
SPLUNK_GATEWAY_CA_PATH = "/etc/mainframe-rag/splunk-gateway/ca-bundle.crt"
SPLUNK_TOKEN_EXCHANGE_SECRET_ENV = "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"
SPLUNK_AUTH_MODES = ("oidc", "bearer")
# Gateway defaults (rosetta.gateways.splunk: SplunkBackend.timeout_s and
# LIMIT_DEFAULTS["tool_timeout_s"]); the bastion cannot import them.
SPLUNK_BACKEND_TIMEOUT_DEFAULT = 50
SPLUNK_TOOL_TIMEOUT_DEFAULT = 60
# The GitLab gateway (ADR-0014), likewise default OFF, beside Splunk with its own Team model.
GITLAB_GATEWAY_CA_PATH = "/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt"
GITLAB_TOKEN_EXCHANGE_SECRET_ENV = "GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET"
GITLAB_AUTH_MODES = ("oidc", "bearer")
# Gateway defaults (rosetta.gateways.gitlab: GitLabBackend.max_job_log_read_s and
# rosetta.gateways.common: Limits.tool_timeout_s); the bastion cannot import them.
GITLAB_JOB_LOG_READ_DEFAULT = 20
GITLAB_TOOL_TIMEOUT_DEFAULT = 30


def _cidr_list(key: str, raw: str) -> list[str]:
    cidrs = [part.strip() for part in raw.split(",") if part.strip()]
    for cidr in cidrs:
        if _CIDR.fullmatch(cidr) is None or any(int(o) > 255 for o in cidr.split("/")[0].split(".")):
            raise ValueError(f"{key} must be comma-separated IPv4 CIDRs")
    if len(set(cidrs)) != len(cidrs):
        raise ValueError(f"{key} must not repeat a CIDR")
    return cidrs


def _tcp_port(key: str, raw: str, default: int) -> int:
    raw = raw or str(default)
    if re.fullmatch(r"[0-9]{1,5}", raw) is None or not 1 <= int(raw) <= 65535:
        raise ValueError(f"{key} must be a TCP port from 1 to 65535")
    return int(raw)


def _site_text(key: str, path: str) -> str:
    """A site file's exact text (bytes decoded as UTF-8; line endings kept)."""
    try:
        with open(path, "rb") as handle:
            text = handle.read().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise ValueError(f"{key} is unreadable (a UTF-8 text file is required)") from None
    if not text.strip():
        raise ValueError(f"{key} is blank")
    return text


def _positive_number(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _splunk_gateway_config(text: str, mode: str) -> None:
    """The deploy-relevant rules of the site's gateway configuration."""
    key = "SPLUNK_GATEWAY_CONFIG_FILE"
    try:
        doc = json.loads(text, object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise ValueError(f"{key} must hold one JSON object with unique, nonempty keys") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{key} must hold one JSON object with unique, nonempty keys")
    if doc.get("gateway") != "splunk":
        raise ValueError(f'{key} must set "gateway" to "splunk"')
    backend = doc.get("backend")
    if not isinstance(backend, dict) or backend.get("ca_file") != SPLUNK_GATEWAY_CA_PATH:
        raise ValueError(f"{key} backend.ca_file must be {SPLUNK_GATEWAY_CA_PATH} "
                         "(where the chart mounts SPLUNK_GATEWAY_CA_FILE)")
    limits = doc.get("limits")
    limits = {} if limits is None else limits
    if not isinstance(limits, dict):
        raise ValueError(f"{key} limits must be an object")
    tool_timeout = limits.get("tool_timeout_s", SPLUNK_TOOL_TIMEOUT_DEFAULT)
    if not _positive_number(tool_timeout):
        raise ValueError(f"{key} limits.tool_timeout_s must be a positive number")
    timeout = backend.get("timeout_s", SPLUNK_BACKEND_TIMEOUT_DEFAULT)
    if not _positive_number(timeout) or not timeout < 60 or not timeout < tool_timeout:
        raise ValueError(f"{key} backend.timeout_s must be above 0, below 60 and below "
                         f"limits.tool_timeout_s (defaults {SPLUNK_BACKEND_TIMEOUT_DEFAULT} "
                         f"and {SPLUNK_TOOL_TIMEOUT_DEFAULT})")
    if mode == "oidc" and not isinstance(doc.get("auth"), dict):
        raise ValueError(f'{key} must have an "auth" object in oidc mode (SPLUNK_GATEWAY_AUTH_MODE)')
    exchange = doc.get("token_exchange")
    if exchange is not None and (not isinstance(exchange, dict)
                                 or exchange.get("client_secret_env") != SPLUNK_TOKEN_EXCHANGE_SECRET_ENV):
        raise ValueError(f"{key} token_exchange.client_secret_env must be {SPLUNK_TOKEN_EXCHANGE_SECRET_ENV} "
                         "(the only variable the chart sets, from Secret key token-exchange-client-secret)")


def _splunk_file():  # type: ignore[no-untyped-def]
    """The gateway's own reader of its file (src/rosetta/gateways/splunk_file.py) as a plain module of this
    checkout, never of a `rosetta` this host has installed. It runs on this host's Python with the
    standard library alone; the rest of the gateway does not."""
    beside = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir, "src", "rosetta", "gateways")
    sys.path.append(beside)   # searched after the standard library, like the sibling modules above
    try:
        import splunk_catalogue  # noqa: F401 - splunk_file asks for it by name when a file holds a catalogue
        import splunk_file
    except ModuleNotFoundError:
        raise ValueError("the Splunk gateway's rules for its file (src/rosetta/gateways/splunk_file.py, splunk_catalogue.py) are "
                         "missing in this checkout") from None
    finally:
        sys.path.remove(beside)
    return splunk_file


def _splunk_backend(values: Mapping[str, str], text: str):  # type: ignore[no-untyped-def]
    """The site's file as the gateway loads it when it starts, or the gateway's refusal with the name
    of the template it is about. Not checked here: what only the running gateway sees, the Splunk
    server and the definitions of the macros."""
    key, rules = "SPLUNK_GATEWAY_CONFIG_FILE", _splunk_file()
    if len(text.encode("utf-8")) > SPLUNK_CONFIG_MAX_BYTES:
        raise ValueError(f"{key} is larger than {SPLUNK_CONFIG_MAX_BYTES} bytes, more than the "
                         "cluster keeps in one ConfigMap: use fewer templates, or shorter searches and value lists")
    mode = values.get("SPLUNK_GATEWAY_AUTH_MODE", "") or "oidc"
    _splunk_gateway_config(text, mode)
    doc = json.loads(text)
    try:
        return rules.backend_from_document(doc, mode, rules.agent_templates_max(values))
    except rules.GatewayConfigError as exc:
        said = str(exc)
    if said.startswith(rules.AGENT_TEMPLATES_ENV):
        raise ValueError(said)
    templates = doc["backend"].get("templates")
    names = [one.get("name") if isinstance(one, dict) else None
             for one in (templates if isinstance(templates, list) else [])]
    names = [name if isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name) else None for name in names]

    def named(at: re.Match[str]) -> str:
        name = names[int(at.group(1))]
        return at.group() if name is None else f"{at.group()} ({name})"

    said = re.sub(r"backend\.templates\[([0-9]+)\]", named, said)
    if "names must be unique" in said:
        said += ": " + ", ".join(sorted({name for name in names if name is not None and names.count(name) > 1}))
    if "templates to the agent" in said:
        marked = sum(isinstance(one, dict) and one.get("offer_to_agent") is True for one in templates)
        said += (f", and {marked} are marked with offer_to_agent: raise splunk.max_templates in the limits file "
                 f"(at most {rules.AGENT_MAX_TEMPLATES}), or mark fewer")
    raise ValueError(f"{key}: the gateway refuses to start with this file: {said}")


def _gitlab_gateway_config(text: str, mode: str) -> None:
    """The deploy-relevant rules of the site's GitLab gateway configuration."""
    key = "GITLAB_GATEWAY_CONFIG_FILE"
    try:
        doc = json.loads(text, object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise ValueError(f"{key} must hold one JSON object with unique, nonempty keys") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{key} must hold one JSON object with unique, nonempty keys")
    if doc.get("gateway") != "gitlab":
        raise ValueError(f'{key} must set "gateway" to "gitlab"')
    backend = doc.get("backend")
    if not isinstance(backend, dict) or backend.get("ca_file") != GITLAB_GATEWAY_CA_PATH:
        raise ValueError(f"{key} backend.ca_file must be {GITLAB_GATEWAY_CA_PATH} "
                         "(where the chart mounts GITLAB_GATEWAY_CA_FILE)")
    limits = doc.get("limits")
    limits = {} if limits is None else limits
    if not isinstance(limits, dict):
        raise ValueError(f"{key} limits must be an object")
    tool_timeout = limits.get("tool_timeout_s", GITLAB_TOOL_TIMEOUT_DEFAULT)
    if not _positive_number(tool_timeout):
        raise ValueError(f"{key} limits.tool_timeout_s must be a positive number")
    read_s = backend.get("max_job_log_read_s", GITLAB_JOB_LOG_READ_DEFAULT)
    if not _positive_number(read_s) or not read_s <= 120 or not read_s < tool_timeout:
        raise ValueError(f"{key} backend.max_job_log_read_s must be above 0, at most 120 and below "
                         f"limits.tool_timeout_s (defaults {GITLAB_JOB_LOG_READ_DEFAULT} "
                         f"and {GITLAB_TOOL_TIMEOUT_DEFAULT})")
    if mode == "oidc" and not isinstance(doc.get("auth"), dict):
        raise ValueError(f'{key} must have an "auth" object in oidc mode (GITLAB_GATEWAY_AUTH_MODE)')
    exchange = doc.get("token_exchange")
    if exchange is not None and (not isinstance(exchange, dict)
                                 or exchange.get("client_secret_env") != GITLAB_TOKEN_EXCHANGE_SECRET_ENV):
        raise ValueError(f"{key} token_exchange.client_secret_env must be {GITLAB_TOKEN_EXCHANGE_SECRET_ENV} "
                         "(the only variable the chart sets, from Secret key token-exchange-client-secret)")


# Who may use a live source (docs/agent.md#tool-groups), repeated by the chart (rosetta.toolGroups).
# The three *_TOOL_GROUPS keys are the only statement of it: the agent asks for the user's group on
# every request, and a Team model's tool server is granted to the same groups. Sign-in may be wider.
# An Open WebUI admin can install code in that pod, so an admin role outside the groups is refused.
# Diagnostics name keys, never groups or roles.
TOOL_GROUP_KEYS = {"zos": "ZOS_TOOL_GROUPS", "splunk": "SPLUNK_TOOL_GROUPS", "gitlab": "GITLAB_TOOL_GROUPS"}
# The Secret both pods read the group statement's key from (docs/agent.md#user-groups): one fixed
# name, so it is no operator key.
GROUP_STATEMENT_SECRET = "rag-group-statement"
# What decides by the user's groups: a key here that is neither empty nor `false` needs the statement.
# common.sh GROUP_STATEMENT_USERS is the same list.
GROUP_STATEMENT_USERS = ("ZOS_READ_ENABLED", "SPLUNK_GATEWAY_ENABLED", "GITLAB_GATEWAY_ENABLED", "DEPARTMENT_KEY_GROUPS")


def require_tool_groups(values: Mapping[str, str], source: str, switch: str) -> list[str]:
    """The groups that may use `source`, which `switch` turns on; refused when none is named, so a
    source never runs with nobody or everybody by accident."""
    key = TOOL_GROUP_KEYS[source]
    raw = values.get(key, "")
    if not raw:
        raise ValueError(f"{switch}=true refused without {key}: a live source is permitted only to the Open WebUI "
                         f"groups the operator names, and to nobody by default. Set {key} to those groups, or keep "
                         f"{switch}=false (docs/deploy.md#tool-groups)")
    groups = str(tunables.BY_NAME[key].parse(raw)).split(",")
    admins = [role.strip() for role in values.get("OPENWEBUI_OIDC_ADMIN_ROLES", "").split(",") if role.strip()]
    if any(role not in groups for role in admins):
        raise ValueError(f"{switch}=true refused: every role in OPENWEBUI_OIDC_ADMIN_ROLES must be listed in {key}, "
                         "because an Open WebUI admin can install code in that pod and reach the source whatever is "
                         f"granted; names are not shown. List the admin role, or keep {switch}=false "
                         "(docs/deploy.md#tool-groups)")
    return groups


def _require_gateway_groups(config: str, key: str, groups: list[str]) -> None:
    """In oidc mode the gateway admits by the token's groups: they may not be wider than the key."""
    admitted = json.loads(config)["auth"].get("allowed_groups")
    if not isinstance(admitted, list) or any(name not in groups for name in admitted):
        raise ValueError(f"{key}_GATEWAY_CONFIG_FILE auth.allowed_groups must name only groups of {key}_TOOL_GROUPS: "
                         "the gateway would admit others by their own token; names are not shown")


def group_statement(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `groupStatement` values while a key of GROUP_STATEMENT_USERS is set: without the
    signed statement of a user's groups the agent permits nobody."""
    needed = any(values.get(key, "") not in ("", "false") for key in GROUP_STATEMENT_USERS)
    if not needed or not parse_strict_bool("OPENWEBUI_ENABLED", values.get("OPENWEBUI_ENABLED", ""), True):
        return None
    if any(value == GROUP_STATEMENT_SECRET for key, value in values.items() if key.endswith("_SECRET")):
        raise ValueError(f"no *_SECRET key may name {GROUP_STATEMENT_SECRET}: the group statement's key has its own "
                         "Secret, rotation and readers")
    return {"secretName": GROUP_STATEMENT_SECRET}


def _agent_calls(values: Mapping[str, str], *tools: str) -> bool:
    """Whether tool research lists one of `tools`: the agent is then a caller of their gateway."""
    return any(tool in _zos_items(values.get("TOOL_RESEARCH_TOOLS", "")) for tool in tools)


def _gitlab_gateway(values: Mapping[str, str], model_cidrs: list[str]) -> dict[str, object] | None:
    """The chart's `teamTools.gitlab` values, or None while the GitLab gateway is off. The same rules as
    the Splunk gateway's below, the bearer-mode guard (b) refusal included; the Team model inputs are shared."""
    enabled = parse_strict_bool("GITLAB_GATEWAY_ENABLED", values.get("GITLAB_GATEWAY_ENABLED", ""), False)
    mode = values.get("GITLAB_GATEWAY_AUTH_MODE", "") or "oidc"
    if mode not in GITLAB_AUTH_MODES:
        raise ValueError("GITLAB_GATEWAY_AUTH_MODE must be oidc or bearer")
    secret = values.get("GITLAB_GATEWAY_SECRET", "")
    if secret and (len(secret) > 253 or _DNS_SUBDOMAIN.fullmatch(secret) is None):
        raise ValueError("GITLAB_GATEWAY_SECRET must be a DNS-subdomain Secret name")
    gitlab_cidrs = _cidr_list("GITLAB_GATEWAY_EGRESS_CIDRS", values.get("GITLAB_GATEWAY_EGRESS_CIDRS", ""))
    gitlab_port = _tcp_port("GITLAB_GATEWAY_EGRESS_PORT", values.get("GITLAB_GATEWAY_EGRESS_PORT", ""), 443)
    idp_cidrs = _cidr_list("GITLAB_GATEWAY_IDP_EGRESS_CIDRS", values.get("GITLAB_GATEWAY_IDP_EGRESS_CIDRS", ""))
    idp_port = _tcp_port("GITLAB_GATEWAY_IDP_EGRESS_PORT", values.get("GITLAB_GATEWAY_IDP_EGRESS_PORT", ""), 443)
    resources = _chart_resources(values, "GITLAB_GATEWAY")
    if not enabled:
        return None
    if not parse_strict_bool("OPENWEBUI_ENABLED", values.get("OPENWEBUI_ENABLED", ""), True):
        raise ValueError("GITLAB_GATEWAY_ENABLED=true requires OPENWEBUI_ENABLED=true: team tools are "
                         "reached only through Open WebUI")
    groups = require_tool_groups(values, "gitlab", "GITLAB_GATEWAY_ENABLED")
    config_file = values.get("GITLAB_GATEWAY_CONFIG_FILE", "")
    ca_file = values.get("GITLAB_GATEWAY_CA_FILE", "")
    required: dict[str, object] = {
        "GITLAB_GATEWAY_SECRET": secret, "GITLAB_GATEWAY_CONFIG_FILE": config_file,
        "GITLAB_GATEWAY_CA_FILE": ca_file, "GITLAB_GATEWAY_EGRESS_CIDRS": gitlab_cidrs,
        # The LiteLLM addresses turn the Team model on; a gateway only the agent calls needs none.
        "TEAM_MODEL_EGRESS_CIDRS": model_cidrs or _agent_calls(values, *tool_names.of("gitlab")),
        "LLM_MODEL_REASONING": values.get("LLM_MODEL_REASONING", ""),
        "LLM_BASE_URL (or GATEWAY_BASE_URL)": values.get("LLM_BASE_URL", "") or values.get("GATEWAY_BASE_URL", ""),
        "GATEWAY_API_KEY_SECRET": values.get("GATEWAY_API_KEY_SECRET", ""),
    }
    if mode == "oidc":
        required["GITLAB_GATEWAY_IDP_EGRESS_CIDRS"] = idp_cidrs
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise ValueError(f"GITLAB_GATEWAY_ENABLED=true ({mode} mode) but required inputs are missing: "
                         f"{', '.join(missing)}. Set them, or keep GITLAB_GATEWAY_ENABLED=false")
    config = _site_text("GITLAB_GATEWAY_CONFIG_FILE", config_file)
    _gitlab_gateway_config(config, mode)
    if mode == "oidc":
        _require_gateway_groups(config, "GITLAB", groups)
    ca_bundle = _site_text("GITLAB_GATEWAY_CA_FILE", ca_file)
    if not pem_certificates(ca_bundle):
        raise ValueError("GITLAB_GATEWAY_CA_FILE must hold only PEM certificates that load "
                         "(-----BEGIN CERTIFICATE----- blocks, no key or other text)")
    return {
        "enabled": True,
        "authMode": mode,
        "secretName": secret,
        "config": config,
        "caBundle": ca_bundle,
        "gitlabEgress": {"cidrs": gitlab_cidrs, "port": gitlab_port},
        "idpEgress": {"cidrs": idp_cidrs, "port": idp_port},
        "resources": resources,
    }


def team_tools_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `teamTools` values, or None while every team gateway (Splunk, GitLab) is off.
    Shapes are checked whenever a key is set; required keys and site files only when enabled. Off
    writes nothing, so an existing deployment renders what it did; Splunk alone writes what it did
    before the GitLab gateway existed."""
    enabled = parse_strict_bool("SPLUNK_GATEWAY_ENABLED", values.get("SPLUNK_GATEWAY_ENABLED", ""), False)
    mode = values.get("SPLUNK_GATEWAY_AUTH_MODE", "") or "oidc"
    if mode not in SPLUNK_AUTH_MODES:
        raise ValueError("SPLUNK_GATEWAY_AUTH_MODE must be oidc or bearer")
    secret = values.get("SPLUNK_GATEWAY_SECRET", "")
    if secret and (len(secret) > 253 or _DNS_SUBDOMAIN.fullmatch(secret) is None):
        raise ValueError("SPLUNK_GATEWAY_SECRET must be a DNS-subdomain Secret name")
    model_cidrs = _cidr_list("TEAM_MODEL_EGRESS_CIDRS", values.get("TEAM_MODEL_EGRESS_CIDRS", ""))
    model_port = _tcp_port("TEAM_MODEL_EGRESS_PORT", values.get("TEAM_MODEL_EGRESS_PORT", ""), 443)
    splunk_cidrs = _cidr_list("SPLUNK_EGRESS_CIDRS", values.get("SPLUNK_EGRESS_CIDRS", ""))
    splunk_port = _tcp_port("SPLUNK_EGRESS_PORT", values.get("SPLUNK_EGRESS_PORT", ""), 8089)
    idp_cidrs = _cidr_list("SPLUNK_GATEWAY_IDP_EGRESS_CIDRS", values.get("SPLUNK_GATEWAY_IDP_EGRESS_CIDRS", ""))
    idp_port = _tcp_port("SPLUNK_GATEWAY_IDP_EGRESS_PORT", values.get("SPLUNK_GATEWAY_IDP_EGRESS_PORT", ""), 443)
    resources = _chart_resources(values, "SPLUNK_GATEWAY")
    if not enabled:
        gitlab = _gitlab_gateway(values, model_cidrs)
        if gitlab is None:
            return None
        return {"model": {"egress": {"cidrs": model_cidrs, "port": model_port}}, "gitlab": gitlab}
    if not parse_strict_bool("OPENWEBUI_ENABLED", values.get("OPENWEBUI_ENABLED", ""), True):
        raise ValueError("SPLUNK_GATEWAY_ENABLED=true requires OPENWEBUI_ENABLED=true: team tools are "
                         "reached only through Open WebUI")
    groups = require_tool_groups(values, "splunk", "SPLUNK_GATEWAY_ENABLED")
    config_file = values.get("SPLUNK_GATEWAY_CONFIG_FILE", "")
    ca_file = values.get("SPLUNK_GATEWAY_CA_FILE", "")
    required: dict[str, object] = {
        "SPLUNK_GATEWAY_SECRET": secret, "SPLUNK_GATEWAY_CONFIG_FILE": config_file,
        "SPLUNK_GATEWAY_CA_FILE": ca_file, "SPLUNK_EGRESS_CIDRS": splunk_cidrs,
        # The LiteLLM addresses turn the Team model on; a gateway only the agent calls needs none.
        "TEAM_MODEL_EGRESS_CIDRS": model_cidrs or _agent_calls(values, "splunk_search",),
        "LLM_MODEL_REASONING": values.get("LLM_MODEL_REASONING", ""),
        "LLM_BASE_URL (or GATEWAY_BASE_URL)": values.get("LLM_BASE_URL", "") or values.get("GATEWAY_BASE_URL", ""),
        "GATEWAY_API_KEY_SECRET": values.get("GATEWAY_API_KEY_SECRET", ""),
    }
    if mode == "oidc":
        required["SPLUNK_GATEWAY_IDP_EGRESS_CIDRS"] = idp_cidrs
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise ValueError(f"SPLUNK_GATEWAY_ENABLED=true ({mode} mode) but required inputs are missing: "
                         f"{', '.join(missing)}. Set them, or keep SPLUNK_GATEWAY_ENABLED=false")
    config = _site_text("SPLUNK_GATEWAY_CONFIG_FILE", config_file)
    _splunk_backend(values, config)
    if mode == "oidc":
        _require_gateway_groups(config, "SPLUNK", groups)
    ca_bundle = _site_text("SPLUNK_GATEWAY_CA_FILE", ca_file)
    if not pem_certificates(ca_bundle):
        raise ValueError("SPLUNK_GATEWAY_CA_FILE must hold only PEM certificates that load "
                         "(-----BEGIN CERTIFICATE----- blocks, no key or other text)")
    gitlab = _gitlab_gateway(values, model_cidrs)
    return {
        "model": {"egress": {"cidrs": model_cidrs, "port": model_port}},
        "splunk": {
            "enabled": True,
            "authMode": mode,
            "secretName": secret,
            "config": config,
            "caBundle": ca_bundle,
            "splunkEgress": {"cidrs": splunk_cidrs, "port": splunk_port},
            "idpEgress": {"cidrs": idp_cidrs, "port": idp_port},
            "resources": resources,
        },
        **({"gitlab": gitlab} if gitlab is not None else {}),
    }


# Read-only z/OS dataset reads (pilot; ADR-0012 D3 (b)(c), D5, D7 refusals, repeated by the chart),
# default OFF; FEEDBACK_ENABLED=true is allowed (D6). The bastion cannot import the bridge, so its
# name and prefix rules are repeated here (pinned in tests/test_map_values.py).
# Diagnostics name keys, never roles, dataset names, addresses or paths.
ZOS_DEFAULT_TOOLS = ("dataset_read",)
# The pilot subset, and beside it the lists and the search inside a data set (ADR-0012 D2 as amended). The
# member listing needs the library list; a data set list shows only names either list permits, and the bridge
# starts with neither empty; the search reads what dataset_read may read.
ZOS_APPROVED_TOOLS = (*ZOS_DEFAULT_TOOLS, *tool_names.JOB_TOOLS)
ZOS_LISTING_TOOLS = tuple(tool for tool in tool_names.ZOS_TOOLS if tool not in ZOS_APPROVED_TOOLS)
ZOS_ADMITTED = (f"{', '.join(ZOS_APPROVED_TOOLS)} (ADR-0012 D7), {tool_names.listed(ZOS_LISTING_TOOLS)} "
                "(ADR-0012 D2 as amended)")
ZOS_TRANSPORT_MODES = ("ftps", "plain")
ZOS_DEFAULT_ENCODING = "latin-1"
ZOS_DEFAULT_AUDIT_KEY = "audit-key"
# Cross-process bridge/agent defaults (rosetta.config.Settings and rosetta.mcp.bridge.FTPConfig;
# the bastion cannot import them; tests/test_cross_process_contracts.py pins both sides).
ZOS_BRIDGE_MAX_BYTES_DEFAULT = 262144
ZOS_BRIDGE_SPOOL_STREAM_MAX_S_DEFAULT = 8.0
ZOS_AGENT_TIMEOUT_DEFAULT_S = 15.0
_ZOS_UNWIRED_BOUND_KEYS = ("ZOWE_MCP_MAX_BYTES", "MCP_FTP_MAX_BYTES", "MCP_FTP_SPOOL_STREAM_MAX_S")
_ZOS_QUALIFIER = re.compile(r"[A-Z#$@][A-Z0-9#$@-]{0,7}")
_ZOS_MEMBER = re.compile(r"[A-Z#$@][A-Z0-9#$@]{0,7}")
_ZOS_FORBIDDEN = frozenset("'\"*?%/\\")
_ZOS_HOST = re.compile(r"[A-Za-z0-9](?:[-A-Za-z0-9.]*[A-Za-z0-9])?")
_IPV4 = re.compile(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}")
_ZOSMF_CODE_PAGE = re.compile(r"IBM-[0-9]{3,5}")  # as rosetta.mcp.bridge checks it
_ZOS_ENCODING = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
# The bridge's wire name forms, restated from src/rosetta/mcp/name_forms.py (this module is
# stdlib-only); tests/test_mcp_ftp_bridge.py refuses the same malformed forms in both.
ZOS_NAME_FORM_MAX_CHARS = 32
_ZOS_DATASET_FORM = re.compile(r"(?://)?'\{dsn\}'")
_ZOS_MEMBER_FORM = re.compile(r"(?://)?'\{dsn\}(?:\(\{member\}\)'|'\(\{member\}\))")


def zos_name_form(key: str, raw: str, *, member: bool) -> str:
    """A wire name form key: empty when unset (the bridge keeps its default); `auto` (the bridge
    finds the form at run time); a malformed form is refused naming the key, never its text."""
    if raw in ("", "auto"):
        return raw
    if len(raw) > ZOS_NAME_FORM_MAX_CHARS or (_ZOS_MEMBER_FORM if member else _ZOS_DATASET_FORM).fullmatch(raw) is None:
        raise ValueError(
            f"{key} must be a quoted name form of at most {ZOS_NAME_FORM_MAX_CHARS} characters: "
            + ("{dsn} after the opening quote and ({member}) right after {dsn} or after the closing quote"
               if member else "{dsn} between two quotes")
            + ", optionally after //, and otherwise only the characters ' ( ) /")
    return raw
# The bridge's session cap (ZOS_FTP_MAX_SESSIONS): 0 is no limit; above the most worker threads the
# bridge's HTTP transport ever has (32), a value could never bind.
ZOS_MAX_SESSIONS_CEILING = 32


def zos_max_sessions(raw: str) -> int:
    """The session cap key: 0 when unset (no limit, nothing rendered); the refusal names the key."""
    raw = raw or "0"
    if re.fullmatch(r"[0-9]{1,2}", raw) is None or int(raw) > ZOS_MAX_SESSIONS_CEILING:
        raise ValueError(f"ZOS_FTP_MAX_SESSIONS must be an integer from 0 to {ZOS_MAX_SESSIONS_CEILING}")
    return int(raw)


# A kubernetes.io/hostname label value: what the bridge's node pin matches (ZOS_BRIDGE_NODES).
_K8S_LABEL_VALUE = re.compile(r"[A-Za-z0-9](?:[-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?")
_ZOS_GUARD_C = ("z/OS reads are limited to signed-in team members (ADR-0012 D3 guard (c)); change it, "
                "or keep ZOS_READ_ENABLED=false")


def _zos_items(raw: str) -> list[str]:
    return [item.strip() for item in re.split(r"[,\n]", raw) if item.strip()]


def zos_bridge_tools(values: Mapping[str, str]) -> list[str]:
    """The tools the bridge registers, as deployment writes them (`zosRead.enabledTools`): the
    operator's ZOS_READ_ENABLED_TOOLS in order without duplicates, else the default set. Checked
    against the approved tools by `zos_read_config`."""
    raw = values.get("ZOS_READ_ENABLED_TOOLS", "")
    return list(dict.fromkeys(_zos_items(raw))) if raw else list(ZOS_DEFAULT_TOOLS)


def _zos_disallowed(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) >= 127 or ch in _ZOS_FORBIDDEN for ch in text)


def zos_dataset_allowlist(key: str, raw: str) -> list[str]:
    """Exact dataset or PDS(MEMBER) names in the bridge's canonical (upper-case)
    form, first spelling kept once. The bridge's parse_dataset_allowlist rule."""
    message = (f"{key} must hold exact dataset or PDS(MEMBER) names, comma-separated (no wildcard, quote, "
               "relative generation or blank inside a name); names are not shown")
    names: list[str] = []
    for item in _zos_items(raw):
        if _zos_disallowed(item) or " " in item:
            raise ValueError(message)
        dsn, member = item, None
        if "(" in item or ")" in item:
            if item.count("(") != 1 or item.count(")") != 1 or not item.endswith(")"):
                raise ValueError(message)
            dsn, _, rest = item.partition("(")
            member = rest[:-1].upper()
            if _ZOS_MEMBER.fullmatch(member) is None:
                raise ValueError(message)
        dsn = dsn.upper()
        qualifiers = dsn.split(".")
        if (not dsn or len(dsn) > 44 or len(qualifiers) > 22
                or any(_ZOS_QUALIFIER.fullmatch(part) is None for part in qualifiers)):
            raise ValueError(message)
        name = f"{dsn}({member})" if member else dsn
        if name not in names:
            names.append(name)
    return names


def zos_library_allowlist(key: str, raw: str) -> list[str]:
    """Exact library (partitioned dataset) names, no member, canonical upper case, first
    spelling kept once. The bridge's parse_library_allowlist rule (ADR-0012 D2 as amended)."""
    message = (f"{key} must hold exact library names, comma-separated (no member, wildcard, quote, "
               "relative generation or blank inside a name); names are not shown")
    try:
        names = zos_dataset_allowlist(key, raw)
    except ValueError:
        raise ValueError(message) from None
    if any("(" in name for name in names):
        raise ValueError(message)
    return names


def zos_jes_prefixes(key: str, raw: str) -> list[str]:
    """Exact JES jobname or owner prefixes (the bridge's parse_jes_prefixes rule)."""
    prefixes: list[str] = []
    for item in _zos_items(raw):
        upper = item.upper()
        if _zos_disallowed(item) or " " in item or _ZOS_MEMBER.fullmatch(upper) is None:
            raise ValueError(f"{key} must hold exact prefixes of 1 to 8 characters, comma-separated "
                             "(no wildcard); values are not shown")
        if upper not in prefixes:
            prefixes.append(upper)
    return prefixes


def zos_bridge_nodes(raw: str) -> list[str]:
    """Node names the bridge pod must run on (a required node affinity on kubernetes.io/hostname),
    case kept, first spelling once; empty leaves scheduling as it is."""
    nodes: list[str] = []
    for item in _zos_items(raw):
        if _K8S_LABEL_VALUE.fullmatch(item) is None:
            raise ValueError("ZOS_BRIDGE_NODES must hold node names, comma-separated, each the node's "
                             "kubernetes.io/hostname label value (1 to 63 letters, digits, '-', '_' or '.', "
                             "beginning and ending with a letter or digit); names are not shown")
        if item not in nodes:
            nodes.append(item)
    return nodes


def _ipv4(text: str) -> bool:
    return _IPV4.fullmatch(text) is not None and all(int(part) <= 255 for part in text.split("."))


# Written in place of a list: the site's security product alone decides which names the bridge's
# z/OS user may read (ADR-0012 D2 as proposed 2026-12-22). A word, never an empty key: a lost line
# must not widen what is read. It is no valid data set name or prefix (a qualifier has at most 8).
ZOS_SECURITY_PRODUCT = "security-product"


def zos_security_product_decides(values: Mapping[str, str]) -> list[str]:
    """The kinds of name (datasets, jobs) left to the security product; the other list of the kind
    must then be empty."""
    kinds = []
    for kind, key, other in (("datasets", "ZOS_READ_DATASET_ALLOWLIST", "ZOS_READ_LIBRARY_ALLOWLIST"),
                             ("jobs", "ZOS_READ_JES_JOBNAME_PREFIXES", "ZOS_READ_JES_OWNER_PREFIXES")):
        if values.get(key, "").strip() != ZOS_SECURITY_PRODUCT:
            continue
        if values.get(other, ""):
            raise ValueError(f"{key}={ZOS_SECURITY_PRODUCT} needs an empty {other}: either the security product "
                             "alone decides, or a list narrows what it permits")
        kinds.append(kind)
    return kinds


def zos_read_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `zosRead` values, or None while z/OS reads are off. With a systems file
    (docs/deploy.md#systems-file) each entry is judged by the rules of a site with one system, and what
    differs between entries is written under `connectors`."""
    entries = systems_file.connectors(values)
    if not entries:
        return _zos_read_one(values)
    held = systems_file.resolved(values)
    others = {values[key]: key for key in values if key.endswith("_SECRET") and values[key]}
    shared: dict[str, object] | None = None
    connectors = []
    for entry in entries:
        own = {**values, **entry["settings"]}
        try:
            one = _zos_read_one(own)
            for key in ("ZOS_READ_SECRET", "ZOS_BRIDGE_TOKEN_SECRET"):
                if own[key] in others:
                    raise ValueError(f"{key} is the Secret of {others[own[key]]}: it must have its own")
            programs = _programs(values, systems_file.programs_of(entry), others)
        except ValueError as exc:
            raise ValueError(f"{held['file']}: connectors.{entry['id']}: {systems_file.in_fields(str(exc))}") from None
        if one is None:
            continue
        connectors.append({"id": entry["id"], "systems": entry["systems"],
                           "groups": own[systems_file.GROUPS_KEY].split(","), "hints": entry["hints"],
                           **({"jobs": {key: held for key, held in entry["jobs"].items() if key not in ("enabled", "programs")}
                              | programs} if entry.get("jobs", {}).get("enabled") else {}),
                           **{key: one.pop(key) for key in list(one)
                              if key in ("secretName", "bridgeToken", "ftp", "connection", "zosmf")}})
        shared = one
    if shared is None:
        return None
    return {**shared, "defaultSystem": held["default"], "connectors": connectors}


def _programs(
    values: Mapping[str, str], held: Mapping[str, Any] | None, others: Mapping[str, str],
) -> dict[str, object]:
    """The `programs` of a connector's jobs (ADR-0028): its worker calls the gateway of LLM_BASE_URL, and the network policy
    names its addresses and that port."""
    if held is None:
        return {}
    secret, addresses = held["key_secret"], held["gateway_ip"]
    if len(secret) > 253 or _DNS_SUBDOMAIN.fullmatch(secret) is None:
        raise ValueError("jobs.programs.key_secret must be a DNS-subdomain Secret name")
    if secret in others:
        raise ValueError(f"jobs.programs.key_secret is the Secret of {others[secret]}: it must have its own")
    url = urlsplit(values.get("LLM_BASE_URL", ""))
    host = url.hostname or ""
    if not host:
        raise ValueError("jobs.programs needs LLM_BASE_URL (or GATEWAY_BASE_URL): a model writes the programs")
    if _ipv4(host) and addresses and host not in addresses:
        raise ValueError("jobs.programs.gateway_ip lacks the address in LLM_BASE_URL: the programs' model is called there")
    if not addresses and not _ipv4(host):
        raise ValueError("jobs.programs must set gateway_ip, each IPv4 address behind the host name in LLM_BASE_URL: a network "
                         "policy cannot match a name")
    return {"programs": {**{key: value for key, value in held.items() if key != "enabled"}, "gateway_ip": addresses or [host],
                         "gateway_port": url.port or (443 if url.scheme == "https" else 80)}}


def _zosmf_connection(values: Mapping[str, str]) -> dict[str, object]:
    """The `zosmf` block of a systems file's entry, its shapes checked. A certificate authority has no
    default and no way round it: the bridge sends the password to a server it has verified or not at all."""
    host, host_ip = values.get("zosmf.host", ""), values.get("zosmf.host_ip", "")
    if host and (len(host) > 253 or _ZOS_HOST.fullmatch(host) is None):
        raise ValueError("zosmf.host must be a host name or an IPv4 address (no scheme, port or path)")
    if host_ip and not _ipv4(host_ip):
        raise ValueError("zosmf.host_ip must be one IPv4 address (no prefix length)")
    if not host_ip and _ipv4(host):
        host_ip = host
    if _ipv4(host) and host != host_ip:
        raise ValueError("zosmf.host is an IPv4 address that differs from zosmf.host_ip: the bridge reaches one z/OS host")
    page = values.get("zosmf.code_page", "")
    if page and _ZOSMF_CODE_PAGE.fullmatch(page) is None:
        raise ValueError("zosmf.code_page must be written as IBM-1047 is: IBM- and 3 to 5 digits")
    return {"host": host, "port": _tcp_port("zosmf.port", values.get("zosmf.port", ""), 443), "hostIp": host_ip,
            # Written only when set: unset, z/OSMF's own default holds.
            **({"codePage": page} if page else {})}


def _zos_ca_bundle(key: str, path: str) -> str:
    bundle = _site_text(key, path)
    if not pem_certificates(bundle):
        raise ValueError(f"{key} must hold only PEM certificates that load "
                         "(-----BEGIN CERTIFICATE----- blocks, no key or other text)")
    return bundle


def _zos_read_one(values: Mapping[str, str]) -> dict[str, object] | None:
    """The `zosRead` values of one z/OS user. Shapes are checked whenever a
    key is set; required keys, the refusals and the CA file only when enabled. Off writes nothing,
    so an existing deployment renders what it did."""
    enabled = parse_strict_bool("ZOS_READ_ENABLED", values.get("ZOS_READ_ENABLED", ""), False)
    dry_run = parse_strict_bool("ZOS_READ_DRY_RUN", values.get("ZOS_READ_DRY_RUN", ""), False)
    dataset_attributes = parse_strict_bool(
        "ZOS_READ_DATASET_ATTRIBUTES", values.get("ZOS_READ_DATASET_ATTRIBUTES", ""), False)
    plain_accepted = parse_strict_bool("ZOS_FTP_PLAIN_ACCEPTED", values.get("ZOS_FTP_PLAIN_ACCEPTED", ""), False)
    secret = values.get("ZOS_READ_SECRET", "")
    if secret and (len(secret) > 253 or _DNS_SUBDOMAIN.fullmatch(secret) is None):
        raise ValueError("ZOS_READ_SECRET must be a DNS-subdomain Secret name")
    audit_secret = values.get("ZOS_READ_AUDIT_SECRET", "")
    if audit_secret and (len(audit_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(audit_secret) is None):
        raise ValueError("ZOS_READ_AUDIT_SECRET must be a DNS-subdomain Secret name")
    token_secret = values.get("ZOS_BRIDGE_TOKEN_SECRET", "")
    if token_secret and (len(token_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(token_secret) is None):
        raise ValueError("ZOS_BRIDGE_TOKEN_SECRET must be a DNS-subdomain Secret name")
    pipe_secret = values.get("ZOS_READ_PIPE_SECRET", "")
    if pipe_secret and (len(pipe_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(pipe_secret) is None):
        raise ValueError("ZOS_READ_PIPE_SECRET must be a DNS-subdomain Secret name")
    audit_key = values.get("ZOS_READ_AUDIT_SECRET_KEY", "") or ZOS_DEFAULT_AUDIT_KEY
    if len(audit_key) > 253 or re.fullmatch(r"[-._a-zA-Z0-9]+", audit_key) is None:
        raise ValueError("ZOS_READ_AUDIT_SECRET_KEY must be a Secret data key (letters, digits, '-', '_', '.')")
    open_kinds = zos_security_product_decides(values)
    allowlist = [] if "datasets" in open_kinds else zos_dataset_allowlist(
        "ZOS_READ_DATASET_ALLOWLIST", values.get("ZOS_READ_DATASET_ALLOWLIST", ""))
    libraries = zos_library_allowlist("ZOS_READ_LIBRARY_ALLOWLIST", values.get("ZOS_READ_LIBRARY_ALLOWLIST", ""))
    tools = zos_bridge_tools(values)
    if not tools or any(tool not in tool_names.ZOS_TOOLS for tool in tools):
        raise ValueError(f"ZOS_READ_ENABLED_TOOLS must be a subset of {ZOS_ADMITTED}; uss_read and any other tool "
                         "stay unapproved")
    job_prefixes = [] if "jobs" in open_kinds else zos_jes_prefixes(
        "ZOS_READ_JES_JOBNAME_PREFIXES", values.get("ZOS_READ_JES_JOBNAME_PREFIXES", ""))
    owner_prefixes = zos_jes_prefixes("ZOS_READ_JES_OWNER_PREFIXES", values.get("ZOS_READ_JES_OWNER_PREFIXES", ""))
    host = values.get("ZOS_FTP_HOST", "")
    if host and (len(host) > 253 or _ZOS_HOST.fullmatch(host) is None):
        raise ValueError("ZOS_FTP_HOST must be a host name or an IPv4 address (no scheme, port or path)")
    port = _tcp_port("ZOS_FTP_PORT", values.get("ZOS_FTP_PORT", ""), 21)
    host_ip = values.get("ZOS_FTP_HOST_IP", "")
    if host_ip and not _ipv4(host_ip):
        raise ValueError("ZOS_FTP_HOST_IP must be one IPv4 address (no prefix length)")
    if not host_ip and _ipv4(host):
        host_ip = host
    passive: dict[str, int] = {}
    raw_passive = values.get("ZOS_FTP_PASSIVE_PORTS", "")
    if raw_passive:
        match = re.fullmatch(r"([0-9]{1,5})-([0-9]{1,5})", raw_passive)
        if match is None or not 1 <= int(match.group(1)) <= int(match.group(2)) <= 65535:
            raise ValueError("ZOS_FTP_PASSIVE_PORTS must be FIRST-LAST, two TCP ports with FIRST not above LAST "
                             "(the server's FTP.DATA PASSIVEDATAPORTS)")
        passive = {"first": int(match.group(1)), "last": int(match.group(2))}
    mode_message = ("ZOS_FTP_TRANSPORT_MODE must be ftps or plain: the operator pins the transport, with no "
                    "fallback (ADR-0012 D5)")
    mode = values.get("ZOS_FTP_TRANSPORT_MODE", "")
    if mode and mode not in ZOS_TRANSPORT_MODES:
        raise ValueError(mode_message)
    encoding = values.get("ZOS_FTP_ENCODING", "") or ZOS_DEFAULT_ENCODING
    encoding_message = "ZOS_FTP_ENCODING must be a Python text codec name such as latin-1 or utf-8"
    if _ZOS_ENCODING.fullmatch(encoding) is None:
        raise ValueError(encoding_message)
    try:
        "".encode(encoding)
    except LookupError:
        raise ValueError(encoding_message) from None
    dataset_form = zos_name_form("ZOS_FTP_DATASET_FORM", values.get("ZOS_FTP_DATASET_FORM", ""), member=False)
    member_form = zos_name_form("ZOS_FTP_MEMBER_FORM", values.get("ZOS_FTP_MEMBER_FORM", ""), member=True)
    max_sessions = zos_max_sessions(values.get("ZOS_FTP_MAX_SESSIONS", ""))
    # Only an entry of a systems file has these. The connection it does not name may stand in the file,
    # for the day it changes: its shape is checked and it renders nothing.
    over_zosmf = values.get("connection") == "zosmf"
    zosmf = _zosmf_connection(values)
    resources = _chart_resources(values, "ZOS_BRIDGE")
    nodes = zos_bridge_nodes(values.get("ZOS_BRIDGE_NODES", ""))
    if not enabled:
        return None
    # ADR-0012 D3 guard (c): no reader outside signed-in team members. No Route reaches
    # the agent (ADR-0018: the chart renders none and deploy refuses any other).
    policy_enabled, policy_namespaces = network_policy(values)
    if not policy_enabled:
        raise ValueError(f"ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY=false: {_ZOS_GUARD_C}")
    if policy_namespaces:
        raise ValueError("ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES set: "
                         f"{_ZOS_GUARD_C}")
    # ADR-0012 D3 guard (b) as proposed 2026-12-22: the groups that may read are named.
    if parse_strict_bool("OPENWEBUI_ENABLED", values.get("OPENWEBUI_ENABLED", ""), True):
        if not audit_secret:
            raise ValueError("ZOS_READ_ENABLED=true refused without ZOS_READ_AUDIT_SECRET: the docs Pipe tags every "
                             "agent call with a keyed audit tag (ADR-0012 D3(d)) and answers nothing without its "
                             "key. Create the Secret and set it, or keep ZOS_READ_ENABLED=false")
        if audit_secret == secret:
            raise ValueError("ZOS_READ_AUDIT_SECRET must not be ZOS_READ_SECRET: the Open WebUI pod must not "
                             "reference the Secret that holds the z/OS ID")
        require_tool_groups(values, "zos", "ZOS_READ_ENABLED")
    elif not dry_run:
        raise ValueError("ZOS_READ_ENABLED=true with OPENWEBUI_ENABLED=false is accepted only with "
                         "ZOS_READ_DRY_RUN=true: live reads need the docs Pipe's sign-in role list and audit tag "
                         "(ADR-0012 D3). Set ZOS_READ_DRY_RUN=true, or turn Open WebUI on")
    if not token_secret:
        raise ValueError("ZOS_READ_ENABLED=true refused without ZOS_BRIDGE_TOKEN_SECRET: the bridge admits only "
                         "callers with its bearer (ADR-0012 D4). Create the Secret (key bridge-token) and set it, "
                         "or keep ZOS_READ_ENABLED=false")
    if token_secret in (secret, audit_secret):
        raise ValueError("ZOS_BRIDGE_TOKEN_SECRET must differ from ZOS_READ_SECRET and ZOS_READ_AUDIT_SECRET: the "
                         "bearer has its own Secret, rotation and readers")
    # Required in a dry run too: the agent and Open WebUI both reference it.
    if not pipe_secret:
        raise ValueError("ZOS_READ_ENABLED=true refused without ZOS_READ_PIPE_SECRET: the agent reads z/OS only for "
                         "requests that carry the docs Pipe's secret (ADR-0012 D3(e), #1400). Create the Secret (key "
                         "pipe-secret) and set it, or keep ZOS_READ_ENABLED=false")
    if pipe_secret in (secret, token_secret, audit_secret):
        raise ValueError("ZOS_READ_PIPE_SECRET must differ from ZOS_READ_SECRET, ZOS_BRIDGE_TOKEN_SECRET and "
                         "ZOS_READ_AUDIT_SECRET: the Pipe secret has its own Secret, rotation and readers")
    if not mode and not over_zosmf:
        raise ValueError(mode_message)
    ca_file = values.get("ZOS_FTP_CA_FILE", "")
    # Either list admits reads; with both empty the existing message names the member list.
    required: dict[str, object] = {
        "ZOS_READ_SECRET": secret, "ZOS_READ_DATASET_ALLOWLIST": allowlist or libraries or "datasets" in open_kinds,
        "ZOS_FTP_HOST": host,
        "ZOS_FTP_HOST_IP": host_ip, "ZOS_FTP_PASSIVE_PORTS": passive,
    }
    if mode == "ftps":
        required["ZOS_FTP_CA_FILE"] = ca_file
    if over_zosmf:
        required = {**{key: held for key, held in required.items() if not key.startswith("ZOS_FTP_")},
                    "zosmf.host_ip": zosmf["hostIp"], "zosmf.ca_file": values.get("zosmf.ca_file", "")}
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise ValueError(f"ZOS_READ_ENABLED=true but required inputs are missing: {', '.join(missing)}. "
                         "Set them, or keep ZOS_READ_ENABLED=false")
    if _ipv4(host) and host != host_ip:
        raise ValueError("ZOS_FTP_HOST is an IPv4 address that differs from ZOS_FTP_HOST_IP: the bridge "
                         "reaches one z/OS host")
    if mode == "plain" and not plain_accepted and not over_zosmf:
        raise ValueError("ZOS_FTP_TRANSPORT_MODE=plain requires ZOS_FTP_PLAIN_ACCEPTED=true: the site security "
                         "owner's written acceptance of plain FTP (ADR-0012 D5)")
    ca_bundle = ""
    if over_zosmf:
        zosmf["caBundle"] = _zos_ca_bundle("zosmf.ca_file", values["zosmf.ca_file"])
    elif mode == "ftps":
        ca_bundle = _zos_ca_bundle("ZOS_FTP_CA_FILE", ca_file)
    if set(tools) & set(tool_names.JOB_TOOLS) and not job_prefixes and not owner_prefixes and "jobs" not in open_kinds:
        raise ValueError("ZOS_READ_ENABLED_TOOLS names a JES tool but ZOS_READ_JES_JOBNAME_PREFIXES and "
                         "ZOS_READ_JES_OWNER_PREFIXES are both empty: the bridge would deny every job")
    if "member_list" in tools and not libraries and "datasets" not in open_kinds:
        raise ValueError("ZOS_READ_ENABLED_TOOLS names member_list but ZOS_READ_LIBRARY_ALLOWLIST is empty: "
                         "the bridge would deny every listing")
    return {
        "enabled": True,
        "dryRun": dry_run,
        "secretName": secret,
        "auditKey": {"secretName": audit_secret, "key": audit_key},
        "bridgeToken": {"secretName": token_secret},
        "pipeSecret": {"secretName": pipe_secret},
        "datasetAllowlist": allowlist,
        "libraryAllowlist": libraries,
        "enabledTools": tools,
        # Written only when the operator wrote the word in place of a list.
        **({"securityProductDecides": open_kinds} if open_kinds else {}),
        # The chart renders MCP_DATASET_ATTRIBUTES only when true: false renders the bridge as before.
        "datasetAttributes": dataset_attributes,
        "jesJobnamePrefixes": job_prefixes,
        "jesOwnerPrefixes": owner_prefixes,
        **({"connection": "zosmf", "zosmf": zosmf} if over_zosmf else {"ftp": {
            "host": host,
            "port": port,
            "hostIp": host_ip,
            "passivePorts": passive,
            "transportMode": mode,
            "plainAccepted": mode == "plain",
            "caBundle": ca_bundle,
            "encoding": encoding,
            # Written only when set: unset, the bridge sends its corrected default forms.
            **({"datasetForm": dataset_form} if dataset_form else {}),
            **({"memberForm": member_form} if member_form else {}),
            # Written only when set: unset or 0, the bridge keeps no session limit.
            **({"maxSessions": max_sessions} if max_sessions else {}),
        }}),
        "resources": resources,
        # Written only when set, so an unpinned deployment's values stay as they were.
        **({"nodeNames": nodes} if nodes else {}),
    }


def _positive_float_or_default(values: Mapping[str, str], key: str, default: float) -> float:
    raw = values.get(key, "")
    if raw == "":
        return default
    if re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9})?", raw) is None or float(raw) <= 0:
        raise ValueError(f"{key} must be a positive number")
    return float(raw)


def require_zos_bridge_agent_bounds(values: Mapping[str, str]) -> None:
    """ADR-0012 D6 cross-process bounds when z/OS reads are on: ZOWE_MCP_TIMEOUT_S (operator
    tunable) stays strictly above rag-mcp-ftp's fixed MCP_FTP_SPOOL_STREAM_MAX_S runtime bound
    (8.0 s), and unwired bridge/agent cap overrides (ZOWE_MCP_MAX_BYTES, MCP_FTP_MAX_BYTES,
    MCP_FTP_SPOOL_STREAM_MAX_S) are refused rather than silently dropped. Diagnostics name keys
    only, never values."""
    if not parse_strict_bool("ZOS_READ_ENABLED", values.get("ZOS_READ_ENABLED", ""), False):
        return
    for unwired in _ZOS_UNWIRED_BOUND_KEYS:
        # limits.yaml sets the two byte caps together (zos.max_read_bytes).
        if values.get(unwired, "") != "" and unwired not in limits_file.from_file(values):
            raise ValueError(
                f"ZOS_READ_ENABLED=true refused: {unwired} is not wired to the rendered pods "
                f"(rag-mcp-ftp and rag-agent keep fixed {ZOS_BRIDGE_MAX_BYTES_DEFAULT}-byte / "
                f"{ZOS_BRIDGE_SPOOL_STREAM_MAX_S_DEFAULT:g} s bounds; ADR-0012 D6)"
            )
    agent_timeout_s = _positive_float_or_default(values, "ZOWE_MCP_TIMEOUT_S", ZOS_AGENT_TIMEOUT_DEFAULT_S)
    if ZOS_BRIDGE_SPOOL_STREAM_MAX_S_DEFAULT >= agent_timeout_s:
        raise ValueError(
            "ZOS_READ_ENABLED=true refused: MCP_FTP_SPOOL_STREAM_MAX_S must be strictly below "
            "ZOWE_MCP_TIMEOUT_S so the bridge stops streaming before the agent times out the call "
            "(ADR-0012 D6)"
        )


# Tool-directed research (ADR-0017 D10): the agent's own table of tools and their sources, which
# `operator_keys.py --write` writes into the chart. The guards below are per source, so a tool of a
# source that has them is covered by them.
TOOL_RESEARCH_TOOL_SOURCES = tool_names.SOURCES
TOOL_RESEARCH_TOOLS = tuple(TOOL_RESEARCH_TOOL_SOURCES)
TOOL_RESEARCH_QUALIFIED_TOOLS = tunables.QUALIFIED_TOOLS
# Whether listing a tool of each source closes the agent's caller paths in the deploy decision
# (map_values.observability: no agent ServiceMonitor; ADR-0017 D4). The Splunk and GitLab tools
# read through a gateway as its second caller. A z/OS tool needs ZOS_READ_ENABLED=true, whose own
# rule closes them (ADR-0012 D3(c)); the manuals search is the agent's own retrieval. A source
# missing here closes them.
TOOL_RESEARCH_SOURCE_CLOSES_CALLERS = {"zos": False, "manuals": False, "splunk": True, "gitlab": True}

# splunk_search's site names (ADR-0017 D3): one operator key per SMF source of the gateway's
# fixed templates, each comma-separated name=value pairs with exactly that source's names. No
# default: an unset key offers none of that source's templates. The names are site facts, so
# a refusal names the key and the rule, never a supplied name or value.
TOOL_RESEARCH_SPLUNK_SMF_KEYS: dict[str, str] = {
    "smf30": "TOOL_RESEARCH_SPLUNK_SMF30",
    "smf14_15": "TOOL_RESEARCH_SPLUNK_SMF14_15",
    "smf62_64": "TOOL_RESEARCH_SPLUNK_SMF62_64",
}
_SMF_COMMON = ("index", "sourcetype", "retention_days", "job")
TOOL_RESEARCH_SPLUNK_SMF_NAMES: dict[str, tuple[str, ...]] = {
    "smf30": (*_SMF_COMMON, "step", "procstep", "program", "completion", "abend", "subtype"),
    "smf14_15": (*_SMF_COMMON, "dataset", "record_type"),
    "smf62_64": (*_SMF_COMMON, "dataset", "record_type"),
}
# Names a source may add: the data file owns their patterns and defaults (`optional`); one without a
# pattern is a site field name.
TOOL_RESEARCH_SPLUNK_SMF_OPTIONAL: dict[str, tuple[str, ...]] = {
    "smf30": ("subtype_value", "good_code", "job_number"),
    "smf14_15": ("system",),
    "smf62_64": ("system", "opened", "opened_value"),
}
_SMF_INDEX = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,79}")
_SMF_SOURCETYPE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_SMF_RETENTION = re.compile(r"[0-9]{1,3}")
# The gateway's data file: its `site_field_names` is the one rule for a site field name, read
# here from the checkout as the gateway reads it from its package (gateways/smf.FieldRule).
SMF_TEMPLATES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir, os.pardir, "src",
                                  "rosetta", "gateways", "smf_templates.json")


def _smf_data(key: str) -> dict:
    """One block of the gateway's SMF data file."""
    try:
        with open(SMF_TEMPLATES_FILE, encoding="utf-8") as handle:
            return json.load(handle)[key]
    except (OSError, ValueError, KeyError):
        raise ValueError("the Splunk gateway's SMF templates file (src/rosetta/gateways/smf_templates.json) "
                         "is missing or unreadable in this checkout") from None


def smf_field_name_ok(field: str, value: str) -> bool:
    """Whether `value` may name the SMF site field `field` under the gateway's rule."""
    rule = _smf_data("site_field_names")
    if re.fullmatch(rule["pattern"], value) is None:
        return False
    lower = value.lower()
    if lower in rule["reserved"] or re.fullmatch(rule["reserved_pattern"], lower):
        return False
    return lower not in rule["template_names"] or lower == rule["own_names"].get(field)


def _smf_site_names(source: str, raw: str) -> dict[str, object] | None:
    """One SMF source's site names from its operator key, or None while it is unset."""
    if not raw.strip():
        return None
    key, wanted = TOOL_RESEARCH_SPLUNK_SMF_KEYS[source], TOOL_RESEARCH_SPLUNK_SMF_NAMES[source]
    optional = TOOL_RESEARCH_SPLUNK_SMF_OPTIONAL.get(source, ())
    names: dict[str, object] = {}
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        name, sep, value = item.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not name or not value:
            raise ValueError(f"{key} must be comma-separated name=value pairs; the value is not shown")
        if name not in (*wanted, *optional):
            also = f", and optionally {', '.join(optional)}" if optional else ""
            raise ValueError(f"{key} may name only {', '.join(wanted)}{also}; the other name is not shown")
        if name in names:
            raise ValueError(f"{key} names one of its site names twice; the value is not shown")
        if name == "index":
            if _SMF_INDEX.fullmatch(value) is None:
                raise ValueError(f"{key} index must be 1 to 80 of A-Z, a-z, 0-9, '_' or '-', not starting with "
                                 "'-'; the value is not shown")
        elif name == "sourcetype":
            if _SMF_SOURCETYPE.fullmatch(value) is None:
                raise ValueError(f"{key} sourcetype must be 1 to 128 of A-Z, a-z, 0-9, '_', '.', ':' or '-'; "
                                 "the value is not shown")
        elif name == "retention_days":
            if _SMF_RETENTION.fullmatch(value) is None or not 1 <= int(value) <= 366:
                raise ValueError(f"{key} retention_days must be an integer from 1 to 366; the value is not shown")
            names[name] = int(value)
            continue
        elif name in optional and (pattern := _smf_data("sources")[source]["optional"][name].get("pattern")):
            if re.fullmatch(pattern, value) is None:
                raise ValueError(f"{key} {name} must match {pattern}; the value is not shown")
        elif not smf_field_name_ok(name, value):
            raise ValueError(f"{key} {name} must be a field name: a letter, then up to 63 of A-Z, a-z, 0-9, "
                             "'_' or single dots between them, and none of the names the Splunk gateway refuses (site_field_names in "
                             "src/rosetta/gateways/smf_templates.json: search keywords, index and time "
                             "modifiers, and the templates' own names); the value is not shown")
        names[name] = value
    missing = [name for name in wanted if name not in names]
    if missing:
        raise ValueError(f"{key} must name each of {', '.join(wanted)}; missing: {', '.join(missing)}")
    return {name: names[name] for name in (*wanted, *optional) if name in names}


def smf_not_offered(values: Mapping[str, str]) -> str | None:
    """What validate says when the gateway leaves out built-in searches because a data set source
    does not give a name they need (gateways/smf.not_offered, the same text); no refusal. None when
    they are offered, or neither source is set."""
    given = {source: _smf_site_names(source, values.get(key, "")) or {}
             for source, key in TOOL_RESEARCH_SPLUNK_SMF_KEYS.items()}
    if not any(given.values()):
        return None   # nothing to read the gateway's data file for
    lacking = [source for template in _smf_data("templates") if template.get("needs")
               and any(given[source] for source in template["sources"])
               for source in template["sources"] if not set(template["needs"]) <= set(given[source])]
    keys = " and ".join(TOOL_RESEARCH_SPLUNK_SMF_KEYS[source] for source in dict.fromkeys(lacking))
    return str(_smf_data("not_offered")).replace("{keys}", keys) if lacking else None


# The operator's own Splunk templates offered to the agent (docs/team-tools.md#splunk-agent-templates).
# What each may hold and how many there may be is the gateway's own rule, run here (_splunk_backend). A
# planning prompt shows SPLUNK_TEMPLATES_WHOLE of them whole; one that does not hold that shows fewer, below
# SPLUNK_TEMPLATES_LEAST_WHOLE the others by name only, down to names alone before one is left out; the agent asks for
# splunk.max_rows of limits.yaml at most. The lines are built here as the agent writes them (agent/splunk_tool.py, held equal by a test).
SPLUNK_TEMPLATES_WHOLE = 12
SPLUNK_TEMPLATES_LEAST_WHOLE = 4
# This host has no tokenizer, so a size is two numbers. Characters a token, (fewest, most), counted with the
# tokenizers of Qwen3 and Gemma: value lists from 1.0 (numbers) and 1.2 (codes such as S0C4 or DB2P01) to 7.5
# (long words); other text from 2.7 (short lines) to 5.4 (sentences). And the tokens the rest of a planning
# prompt takes before the first read, (least, most): 2,000 of plain prose to 4,000 of dense excerpts.
SPLUNK_LIST_CHARS_PER_TOKEN = (1.0, 7.5)
SPLUNK_TEXT_CHARS_PER_TOKEN = (2.7, 5.4)
SPLUNK_PLANNING_REST_TOKENS = (2000, 4000)
# A ConfigMap holds at most 1 MiB, the CA bundle and the SMF names included.
SPLUNK_CONFIG_MAX_BYTES = 1000 * 1000
_TEMPLATE_KIND_TEXT = {
    "identifier": '"<1 to 64 of A-Z a-z 0-9 _ . : ->"',
    "mvs_name": '"<1 to 8 upper-case letters, digits, #, $ or @, starting with a letter, # $ or @>"',
    "mvs_dataset": '"<exact upper-case data set name without a member, for example HLQ.NAME.DATA>"',
}
_SENTENCE_END = re.compile(r"[.!?](?= +[A-Z0-9(]|$)")
_ABBREVIATED = re.compile(
    r"(?:^|[ (])(?:(?:[a-z]\.){2,}|(?:approx|cf|excl|incl|max|min|nos?|resp|vols?|vs)\.)$", re.IGNORECASE)


def _template_lines(template, rows: int) -> tuple[str, str, str]:  # type: ignore[no-untyped-def]
    """The whole line, the short one and the name alone of one marked template (the gateway's `Template`)
    in the agent's prompt."""
    required, optional, notes = [], "", []
    for param in template.params:
        text = (f'"<one of {", ".join(param.values)}>"' if param.kind == "enum"
                else f"<integer from {param.minimum} to {param.maximum}>" if param.kind == "integer"
                else _TEMPLATE_KIND_TEXT[param.kind])
        if param.default is None:
            required.append(f'"{param.name}": {text}')
        else:
            optional += f', optionally "{param.name}": {text}'
        if param.description:
            notes.append(f"{param.name}: {param.description}")
    head, description = f"  - {template.name}: ", template.description
    earliest = [f'Use "earliest": "{template.default_earliest}" unless the question needs a longer window.'
                ] if template.earliest_set else []
    lag = [f"Its data can lag by up to {template.lag_s} seconds."] if template.lag_s else []
    said = " ".join([f"The window spans at most {template.max_window_s} seconds.", *earliest, *lag,
                     *(["Parameter notes:", *notes] if notes else [])])
    given = ", ".join([*required, '"earliest": "<relative time>"', '"latest": "<relative time>"'])
    ends = (description[:at.end()] for at in _SENTENCE_END.finditer(description))
    first = next((one for one in ends if not _ABBREVIATED.search(one)), description)
    return (f'{head}{description} Parameters: {{{given}}}{optional}, optionally "rows": <1 to {rows}>. {said}',
            head + first, f"  - {template.name}")


def _marked_templates(values: Mapping[str, str]) -> tuple[int, int, tuple[int, int, int], int]:
    """(templates marked for the agent, the most characters they take of one planning prompt, their
    tokens, the gateway's row limit); zeros without the gateway. The tokens are three: shown the shortest
    way before one is left out at the most characters a token, then as usual at the most and at the
    least. Refused is what the gateway refuses to start with."""
    if not parse_strict_bool("SPLUNK_GATEWAY_ENABLED", values.get("SPLUNK_GATEWAY_ENABLED", ""), False):
        return 0, 0, (0, 0, 0), 0
    backend = _splunk_backend(values, _site_text("SPLUNK_GATEWAY_CONFIG_FILE",
                                                 values.get("SPLUNK_GATEWAY_CONFIG_FILE", "")))
    marked = [template for template in backend.templates if template.offer_to_agent]
    lines = [(_template_lines(template, min(backend.max_rows, int(limits_file.value("splunk.max_rows", values)))),
              sum(len(", ".join(param.values)) for param in template.params)) for template in marked]

    def taken(whole: int, short: int) -> tuple[int, int, int]:
        """The most characters of a prompt with `whole` whole lines and the others in the form `short`, then
        their tokens at the least and at the most: whole are those whose whole line adds most."""
        order = sorted(lines, key=lambda line: len(line[0][short]) - len(line[0][0]))
        listed = sum(size for _, size in order[:whole])
        chars = sum(len(forms[0 if at < whole else short]) + 1 for at, (forms, _) in enumerate(order))
        least, most = (math.ceil(listed / SPLUNK_LIST_CHARS_PER_TOKEN[kind]
                                 + (chars - listed) / SPLUNK_TEXT_CHARS_PER_TOKEN[kind]) for kind in (1, 0))
        return chars, least, most

    chars, least, most = taken(SPLUNK_TEMPLATES_WHOLE, 1)
    return len(marked), chars, (taken(0, 2)[1], least, most), backend.max_rows


def _plans_splunk(values: Mapping[str, str]) -> bool:
    """Whether this model's planning prompt lists the Splunk templates."""
    return (parse_strict_bool("TOOL_RESEARCH_ENABLED", values.get("TOOL_RESEARCH_ENABLED", ""), False)
            and "splunk_search" in _zos_items(values.get("TOOL_RESEARCH_TOOLS", ""))
            and "splunk_search" in (values.get("LLM_TOOLS") or "splunk_search").split(","))


def _model_window(values: Mapping[str, str]) -> int:
    """The model's window; the default for a malformed one, which its owner refuses."""
    raw = values.get("LLM_MAX_MODEL_LEN", "")
    return int(raw) if re.fullmatch(r"[0-9]{1,9}", raw) else int(CHAT_COMPACT_WINDOW_DEFAULTS["LLM_MAX_MODEL_LEN"])


def _splunk_room(values: Mapping[str, str]) -> int:
    """The tokens this model's window leaves a planning prompt beside its reply."""
    reply = int(tunables.effective(values)["tool_research_plan_max_tokens"])
    return _model_window(values) - reply - TOKEN_SAFETY_MARGIN


def require_splunk_templates_fit(values: Mapping[str, str]) -> None:
    """The gateway's own check of its file, then that the marked templates can fit the window of this
    model: refused only when they cannot in the shortest form the agent has before it leaves one out, even
    with the most characters a token. Call it after the
    owners of the keys it reads."""
    marked, _, (least, _, _), _ = _marked_templates(values)
    if not marked or not _plans_splunk(values):
        return
    room = _splunk_room(values) - SPLUNK_PLANNING_REST_TOKENS[0]
    if least > room:
        raise ValueError(f"the {marked} Splunk templates marked with offer_to_agent take at least "
                         f"{least} tokens of a planning prompt even when each is shown by "
                         "its name only, and this model's window "
                         f"(LLM_MAX_MODEL_LEN) leaves at most {max(0, room)}: the agent would leave some of them out. "
                         "Shorten descriptions and value lists, or mark fewer")


def splunk_templates_size(values: Mapping[str, str]) -> str | None:
    """What validate says of the marked templates' share of the smallest window that reads them."""
    marked, chars, (_, least, most), rows = _marked_templates(values)
    planning = [own for own in (values, *(own for _, own in other_model_values(values))) if _plans_splunk(own)]
    if not marked or not planning:
        return None
    window = min(map(_model_window, planning))
    room = min(map(_splunk_room, planning)) - SPLUNK_PLANNING_REST_TOKENS[1]
    share = " to ".join(f"{100 * tokens / window:.1f}%" for tokens in (least, most))
    asked = limits_file.value("splunk.max_rows", values)
    return (f"{marked} Splunk templates are offered to the agent (at most "
            f"{_splunk_file().agent_templates_max(values)}). They take up to {chars} characters of each planning "
            f"prompt, {least} to {most} tokens by the kind of text: {share} of the smallest window that reads them "
            f"({window} tokens)."
            + (f" WARNING: they may not fit: that model may have only {max(0, room)} tokens for them. The agent counts "
               f"at each step. A step they do not fit shows fewer whole lines ({SPLUNK_TEMPLATES_WHOLE} down to "
               f"{SPLUNK_TEMPLATES_LEAST_WHOLE}), then the others by name only, then names alone, and only then leaves out the "
               "last of the file, at the end all of them. It logs how many are whole, short and left out" if most > room else "")
            + (" " if most <= room else ". ")
            + "After adding templates, run the tool "
            "qualification again for each model and ask one question for each new template"
            + (f". The agent asks for at most {asked} rows of each, fewer than the gateway's max_rows "
               f"({rows}) allows" if rows > asked else ""))


# The general search's own lines in a planning prompt before its sources (the agent's EXPLORE_HEAD; pinned in
# tests/test_cross_process_contracts.py), in characters.
SPLUNK_EXPLORE_HEAD_CHARS = 1589


def splunk_explore_size(values: Mapping[str, str]) -> str | None:
    """What validate says of the general search's lines in the smallest window that plans with it, beside the
    marked templates as usual."""
    def plans(own: Mapping[str, str]) -> bool:
        return (parse_strict_bool("TOOL_RESEARCH_ENABLED", own.get("TOOL_RESEARCH_ENABLED", ""), False)
                and "splunk_explore" in _zos_items(own.get("TOOL_RESEARCH_TOOLS", ""))
                and "splunk_explore" in (own.get("LLM_TOOLS") or "splunk_explore").split(","))

    planning = [own for own in (values, *(own for _, own in other_model_values(values))) if plans(own)]
    if not planning or not parse_strict_bool("SPLUNK_GATEWAY_ENABLED", values.get("SPLUNK_GATEWAY_ENABLED", ""), False):
        return None
    text = _site_text("SPLUNK_GATEWAY_CONFIG_FILE", values.get("SPLUNK_GATEWAY_CONFIG_FILE", ""))
    catalogue = _splunk_backend(values, text).catalogue
    if catalogue is None:
        return None
    import splunk_catalogue  # loaded with the gateway's rules just now (_splunk_file)

    listed, hidden = splunk_catalogue.describe(catalogue)
    # Each source's line stands behind "  - ".
    chars = SPLUNK_EXPLORE_HEAD_CHARS + len(listed) + 5 * len(catalogue.sources)
    least, most = (math.ceil(chars / SPLUNK_TEXT_CHARS_PER_TOKEN[kind]) for kind in (1, 0))
    window, room = min(map(_model_window, planning)), min(map(_splunk_room, planning)) - SPLUNK_PLANNING_REST_TOKENS[1]
    templates = _marked_templates(values)[2][2]
    return (f"The general Splunk search (splunk_explore) adds {chars} characters to each planning prompt, {least} to {most} "
            f"tokens by the kind of text; its catalogue holds {len(catalogue.sources)} sources."
            + (f" {hidden} open fields are not listed for lack of room: shorten the about texts or hide fields nobody asks about."
               if hidden else "")
            + (f" WARNING: it may not fit the smallest window that plans with it ({window} tokens). The agent counts at each "
               "step. A step it does not fit shows each source with its field names only, then less of each template, and only then "
               "does not offer the general search. It logs tool_research_splunk_explore_does_not_fit. Shorten the catalogue, or "
               "give that model fewer tools" if most + templates > room else ""))


TOOL_RESEARCH_SPLUNK_D6_REFUSAL = (
    "TOOL_RESEARCH_TOOLS names splunk_search before ADR-0017 D6's precondition holds: a Splunk search needs an "
    "answer that may take longer than 300 s (D10 step 5). It needs LONG_ANSWER_CHECK_PASSED=true (set it once "
    "sh scripts/airgap/long_answer_check.sh has passed) and an operation "
    "deadline above 300 s and below ROUTE_TIMEOUT_S: set ROUTE_TIMEOUT_S to 302 or more and "
    "TOOL_RESEARCH_DEADLINE_S above 300 and below it, or remove splunk_search from TOOL_RESEARCH_TOOLS")


def _tool_research_splunk(values: Mapping[str, str], secret: str,
                          smf: dict[str, dict[str, object]]) -> dict[str, object]:
    """ADR-0017 D4's render guards of splunk_search, in the chart helper's order: the gateway
    is deployed, the agent has a bearer Secret of its own, at least one SMF source has its site
    names or the site marks a template of its own for the agent, and each SMF index is one the gateway may search. Who may use the tool is
    SPLUNK_TOOL_GROUPS, which the gateway's own check requires (require_tool_groups)."""
    if not parse_strict_bool("SPLUNK_GATEWAY_ENABLED", values.get("SPLUNK_GATEWAY_ENABLED", ""), False):
        raise ValueError("TOOL_RESEARCH_TOOLS names splunk_search without SPLUNK_GATEWAY_ENABLED=true: the tool "
                         "reads through the Splunk gateway, as its second caller (ADR-0017 D4; ADR-0015). Set "
                         "SPLUNK_GATEWAY_ENABLED=true, or remove splunk_search from TOOL_RESEARCH_TOOLS")
    # The caller paths of ADR-0012 D3 guard (c) are closed for this tool too (ADR-0017 D4).
    paths = ("the agent's callers are limited to this namespace while it can search Splunk (ADR-0017 D4; "
             "ADR-0012 D3 guard (c)); change it, or remove splunk_search from TOOL_RESEARCH_TOOLS")
    policy_enabled, policy_namespaces = network_policy(values)
    if not policy_enabled:
        raise ValueError(f"TOOL_RESEARCH_TOOLS names splunk_search with AGENT_NETWORK_POLICY=false: {paths}")
    if policy_namespaces:
        raise ValueError(f"TOOL_RESEARCH_TOOLS names splunk_search with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES set: {paths}")
    if not secret:
        raise ValueError("TOOL_RESEARCH_TOOLS names splunk_search without TOOL_RESEARCH_SPLUNK_SECRET: the agent "
                         "calls the Splunk gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 "
                         "D4). Create the Secret (key agent-secret) and set it, or remove splunk_search from "
                         "TOOL_RESEARCH_TOOLS")
    others = ("SPLUNK_GATEWAY_SECRET", "TOOL_RESEARCH_PIPE_SECRET", "TOOL_RESEARCH_AUDIT_SECRET", "ZOS_READ_SECRET",
              "ZOS_BRIDGE_TOKEN_SECRET", "ZOS_READ_PIPE_SECRET", "ZOS_READ_AUDIT_SECRET")
    if secret in [values.get(key, "") for key in others]:
        raise ValueError("TOOL_RESEARCH_SPLUNK_SECRET must differ from SPLUNK_GATEWAY_SECRET, "
                         "TOOL_RESEARCH_PIPE_SECRET, TOOL_RESEARCH_AUDIT_SECRET and every z/OS read Secret: the "
                         "agent's gateway secret has its own Secret, rotation and readers")
    try:
        doc = json.loads(_site_text("SPLUNK_GATEWAY_CONFIG_FILE", values.get("SPLUNK_GATEWAY_CONFIG_FILE", "")))
        backend = doc["backend"]
        allowed, templates = backend["allowed_indexes"], backend.get("templates")
    except (ValueError, KeyError, TypeError, AttributeError):
        backend, allowed, templates = {}, [], None
    own = isinstance(templates, list) and any(
        isinstance(t, dict) and t.get("offer_to_agent") is True for t in templates)
    if not smf and not own:
        raise ValueError("TOOL_RESEARCH_TOOLS names splunk_search with nothing to search with: set one of "
                         "TOOL_RESEARCH_SPLUNK_SMF30, TOOL_RESEARCH_SPLUNK_SMF14_15 and "
                         "TOOL_RESEARCH_SPLUNK_SMF62_64 (the gateway's SMF templates have no default site names, "
                         "ADR-0017 D3), or mark a template of your own with offer_to_agent in "
                         "SPLUNK_GATEWAY_CONFIG_FILE, or remove splunk_search from TOOL_RESEARCH_TOOLS")
    # The gateway searches only its allowed indexes and refuses to start with an SMF index
    # outside them (one replica: the Team model's tools would go down with it).
    for source, site_names in smf.items():
        if not isinstance(allowed, list) or site_names["index"] not in allowed:
            raise ValueError(f"{TOOL_RESEARCH_SPLUNK_SMF_KEYS[source]} index must be listed in backend.allowed_indexes "
                             "of SPLUNK_GATEWAY_CONFIG_FILE: the gateway refuses to start otherwise (ADR-0015 D2); "
                             "the value is not shown")
    if smf and isinstance(backend.get("max_window_s"), int) and backend["max_window_s"] < 86400:
        raise ValueError("SPLUNK_GATEWAY_CONFIG_FILE backend.max_window_s must be at least one day (86400) while a "
                         "TOOL_RESEARCH_SPLUNK_SMF key is set: the gateway refuses to start otherwise")
    return {"secretName": secret, "smf": smf}


def _tool_research_explore(values: Mapping[str, str], tools: list[str]) -> None:
    """splunk_explore beside splunk_search, whose guards it shares, and with a catalogue in the gateway's
    configuration. What the catalogue holds the gateway's own rules have checked by now (_splunk_backend); what it claims
    of Splunk only --check-catalogue --run compares."""
    if "splunk_search" not in tools:
        raise ValueError("TOOL_RESEARCH_TOOLS names splunk_explore without splunk_search: the general search is offered "
                         "beside the fixed ones, whose checks it shares. Add splunk_search to TOOL_RESEARCH_TOOLS, or "
                         "remove splunk_explore from it")
    try:
        catalogue = json.loads(_site_text("SPLUNK_GATEWAY_CONFIG_FILE", values.get("SPLUNK_GATEWAY_CONFIG_FILE", "")))["backend"]["catalogue"]
    except (ValueError, KeyError, TypeError):
        catalogue = None
    if not isinstance(catalogue, dict):
        raise ValueError("TOOL_RESEARCH_TOOLS names splunk_explore without a catalogue: the general search may read only "
                         "what backend.catalogue of SPLUNK_GATEWAY_CONFIG_FILE names. Write one "
                         "(docs/team-tools.md#splunk-explore), or remove splunk_explore from TOOL_RESEARCH_TOOLS")


def _tool_research_gitlab(values: Mapping[str, str], secret: str) -> None:
    """ADR-0017 D4's render guards of the GitLab reads, in the chart helper's order:
    the agent is the GitLab gateway's second caller (ADR-0014 D4 as amended), with a bearer
    Secret of its own, closed caller paths and listed sign-in roles. Who may use the tools is
    GITLAB_TOOL_GROUPS, which the gateway's own check requires (require_tool_groups)."""
    named = f"TOOL_RESEARCH_TOOLS names {tool_names.listed(tool_names.of('gitlab'), 'or')}"
    remove = f"or remove {tool_names.listed(tool_names.of('gitlab'))} from TOOL_RESEARCH_TOOLS"
    if not parse_strict_bool("GITLAB_GATEWAY_ENABLED", values.get("GITLAB_GATEWAY_ENABLED", ""), False):
        raise ValueError(f"{named} without GITLAB_GATEWAY_ENABLED=true: the "
                         "tools read through the GitLab gateway, as its second caller (ADR-0017 D4; ADR-0014). Set "
                         f"GITLAB_GATEWAY_ENABLED=true, {remove}")
    paths = ("the agent's callers are limited to this namespace while it can read GitLab (ADR-0017 D4; ADR-0012 D3 "
             f"guard (c)); change it, {remove}")
    policy_enabled, policy_namespaces = network_policy(values)
    if not policy_enabled:
        raise ValueError(f"{named} with AGENT_NETWORK_POLICY=false: {paths}")
    if policy_namespaces:
        raise ValueError(f"{named} with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES set: {paths}")
    if not secret:
        raise ValueError(f"{named} without TOOL_RESEARCH_GITLAB_SECRET: the "
                         "agent calls the GitLab gateway with a bearer secret of its own, never Open WebUI's (ADR-0017 "
                         f"D4). Create the Secret (key agent-secret) and set it, {remove}")
    others = ("GITLAB_GATEWAY_SECRET", "TOOL_RESEARCH_SPLUNK_SECRET", "TOOL_RESEARCH_PIPE_SECRET",
              "TOOL_RESEARCH_AUDIT_SECRET", "ZOS_READ_SECRET", "ZOS_BRIDGE_TOKEN_SECRET", "ZOS_READ_PIPE_SECRET",
              "ZOS_READ_AUDIT_SECRET")
    if secret in [values.get(key, "") for key in others]:
        raise ValueError("TOOL_RESEARCH_GITLAB_SECRET must differ from GITLAB_GATEWAY_SECRET, "
                         "TOOL_RESEARCH_SPLUNK_SECRET, TOOL_RESEARCH_PIPE_SECRET, TOOL_RESEARCH_AUDIT_SECRET and every "
                         "z/OS read Secret: the agent's gateway secret has its own Secret, rotation and readers")
    allowed = [role.strip() for role in values.get("OPENWEBUI_OIDC_ALLOWED_ROLES", "").split(",") if role.strip()]
    if not allowed:
        raise ValueError(f"{named} without OPENWEBUI_OIDC_ALLOWED_ROLES: no "
                         "listed sign-in role establishes who reaches the tools (ADR-0017 D4; ADR-0014 D4 guard (b)). "
                         f"Set the sign-in roles, {remove}")


# The agent's start-up rule for the mode (config.Settings._tool_research_bounds), restated:
# these scripts run on the bastion without the agent package (`python3 -I`), so they cannot
# ask it. Its numbers, by the agent's Setting names, are site tunables: `tunables.effective`
# gives each as the agent pod will hold it, the operator's value when the key is set and the
# agent's default otherwise (the registry holds the defaults, and its tests check them
# against the agent's Settings). No tool timeout is among them: the agent's rule counts none
# (at run time it cuts a call still running when the answer's reserved time begins). Tests
# drive this rule and the agent's Settings with one table.
TOOL_RESEARCH_RULE_SETTINGS = (
    "tool_research_stage_budget_s", "tool_research_answer_reserve_s", "tool_research_deadline_s")
# The chart's requestDeadlineSeconds, which the agent gets while REQUEST_DEADLINE_S is unset.
REQUEST_DEADLINE_DEFAULT_S = 270


def lenient_bool(raw: str) -> bool:
    """Operator flags without shell validation: only truthy spellings enable
    (the agent treats any non-"true" rendering as off)."""
    return raw.lower() in ("true", "1", "yes")


def _tool_research_numbers(settings: Mapping[str, float]) -> dict[str, float]:
    """The agent's defaults with `settings` in place of some, by Setting name; a name that
    is not a number of the rule is a programming error."""
    unknown = sorted(set(settings) - set(TOOL_RESEARCH_RULE_SETTINGS))
    if unknown:
        raise TypeError(f"not a number of the tool-research start-up rule: {', '.join(unknown)}")
    defaults = tunables.effective({})
    return {**{name: float(defaults[name]) for name in TOOL_RESEARCH_RULE_SETTINGS}, **settings}


def tool_research_needed_s(**settings: float) -> float:
    """Seconds the mode needs strictly below its deadline: the stage budget and the answer
    reserve, whatever tools are listed. `settings` replaces the agent's defaults, by Setting
    name."""
    use = _tool_research_numbers(settings)
    return float(use["tool_research_stage_budget_s"] + use["tool_research_answer_reserve_s"])


def tool_research_starts(request_deadline_s: float, **settings: float) -> bool:
    """Whether the agent starts with the mode on: the request deadline is set, and the seconds
    the mode needs are strictly below the mode's own deadline when one is set, else below the
    request deadline."""
    own = _tool_research_numbers(settings)["tool_research_deadline_s"]
    deadline = own if own > 0 else request_deadline_s
    return request_deadline_s > 0 and tool_research_needed_s(**settings) < deadline


def tool_research_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `toolResearch` values, or None while the mode is off (off writes nothing but
    the paced-check record, which the mode deadline's lifted range needs at every layer).
    ADR-0017 D10 refuses a tool switch without the mode switch or without its render guards
    (D4); dataset_read's guards are the z/OS read's, which `zos_read_config` owns, so call
    that owner first. A name outside the closed list is refused whatever the switch says.
    A listed tool needs the entry's own Secret, whatever the z/OS read's switch says, and
    one audit-tag key: the z/OS read's while reads are on, the entry's own otherwise.
    splunk_search's guards are the gateway's caller rules (_tool_research_splunk), and the
    GitLab reads' the GitLab gateway's (_tool_research_gitlab).
    A selection the agent would refuse to start with is refused here, before any change."""
    enabled = parse_strict_bool("TOOL_RESEARCH_ENABLED", values.get("TOOL_RESEARCH_ENABLED", ""), False)
    pipe_secret = values.get("TOOL_RESEARCH_PIPE_SECRET", "")
    if pipe_secret and (len(pipe_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(pipe_secret) is None):
        raise ValueError("TOOL_RESEARCH_PIPE_SECRET must be a DNS-subdomain Secret name")
    audit_secret = values.get("TOOL_RESEARCH_AUDIT_SECRET", "")
    if audit_secret and (len(audit_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(audit_secret) is None):
        raise ValueError("TOOL_RESEARCH_AUDIT_SECRET must be a DNS-subdomain Secret name")
    audit_key = values.get("TOOL_RESEARCH_AUDIT_SECRET_KEY", "") or ZOS_DEFAULT_AUDIT_KEY
    if len(audit_key) > 253 or re.fullmatch(r"[-._a-zA-Z0-9]+", audit_key) is None:
        raise ValueError("TOOL_RESEARCH_AUDIT_SECRET_KEY must be a Secret data key (letters, digits, '-', '_', '.')")
    # splunk_search's inputs are checked and written whenever set; the chart renders them only
    # while the tool is listed (and refuses the listing until ADR-0017 D6's precondition holds).
    splunk_secret = values.get("TOOL_RESEARCH_SPLUNK_SECRET", "")
    paced_check = tunables.long_answers_allowed(values)
    if splunk_secret and (len(splunk_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(splunk_secret) is None):
        raise ValueError("TOOL_RESEARCH_SPLUNK_SECRET must be a DNS-subdomain Secret name")
    gitlab_secret = values.get("TOOL_RESEARCH_GITLAB_SECRET", "")
    if gitlab_secret and (len(gitlab_secret) > 253 or _DNS_SUBDOMAIN.fullmatch(gitlab_secret) is None):
        raise ValueError("TOOL_RESEARCH_GITLAB_SECRET must be a DNS-subdomain Secret name")
    smf: dict[str, dict[str, object]] = {}
    for source, smf_key in TOOL_RESEARCH_SPLUNK_SMF_KEYS.items():
        site_names = _smf_site_names(source, values.get(smf_key, ""))
        if site_names is not None:
            smf[source] = site_names
    tools = list(dict.fromkeys(_zos_items(values.get("TOOL_RESEARCH_TOOLS", ""))))
    if any(tool not in TOOL_RESEARCH_TOOL_SOURCES for tool in tools):
        raise ValueError(f"TOOL_RESEARCH_TOOLS must be a subset of {', '.join(TOOL_RESEARCH_TOOLS)} "
                         "(ADR-0017 D3); tool names are not shown")
    if tools and not enabled:
        raise ValueError("TOOL_RESEARCH_TOOLS is set while TOOL_RESEARCH_ENABLED=false: a tool switch needs the "
                         "mode switch (ADR-0017 D10). Set TOOL_RESEARCH_ENABLED=true, or clear TOOL_RESEARCH_TOOLS")
    # Each guard is its source's, so it holds for every tool of that source.
    sources = {TOOL_RESEARCH_TOOL_SOURCES[tool] for tool in tools}
    if "zos" in sources and not parse_strict_bool(
            "ZOS_READ_ENABLED", values.get("ZOS_READ_ENABLED", ""), False):
        raise ValueError(f"TOOL_RESEARCH_TOOLS names {tool_names.listed(tool_names.ZOS_TOOLS, 'or')} without "
                         "ZOS_READ_ENABLED=true: the tools' render guards are the z/OS read's (ADR-0017 D4, D10; "
                         "ADR-0012 D3). Set ZOS_READ_ENABLED=true, or remove "
                         f"{tool_names.listed(tool_names.ZOS_TOOLS)} from TOOL_RESEARCH_TOOLS")
    # The agent offers the whole list only when the bridge registers every z/OS tool on it, else
    # nothing (ADR-0017 D3, answer_tools.start_catalogue): both lists are known here, so a list
    # the bridge's would leave empty is refused instead of deployed as a mode that refuses
    # every turn. The bridge's list is the effective one, its default set when the key is unset.
    registered = zos_bridge_tools(values)
    unregistered = {tool for tool in tools if TOOL_RESEARCH_TOOL_SOURCES[tool] == "zos" and tool not in registered}
    if unregistered:
        raise ValueError(f"TOOL_RESEARCH_TOOLS names {tool_names.listed(tool_names.ZOS_TOOLS, 'or')} that "
                         "ZOS_READ_ENABLED_TOOLS does not name (dataset_read when unset): the agent offers the whole list only when the bridge "
                         "registers every z/OS tool on it, else no tool, and refuses every tool-research turn "
                         "(ADR-0017 D3); tool names are not shown. Add the tool to ZOS_READ_ENABLED_TOOLS, or "
                         "remove it from TOOL_RESEARCH_TOOLS")
    if not enabled:
        # The paced-check record lifts the mode deadline's range (tunables.py) whatever the
        # switch says, so the chart and the agent get it too: the ingest and generations
        # renders switch the mode off and keep the deadline keys.
        return {"splunk": {"pacedCheck": True}} if paced_check else None
    # The mode's own secret and one audit tag are what the agent takes a tool-research request
    # by (app.require_tool_research, live_state.entry_tag), with z/OS reads on or
    # off. A z/OS tool is the only tool that also needs the read's own switch and guards, and
    # those are all a read in the mode needs: the refusal above is what keeps it behind them.
    if tools:
        zos_on = parse_strict_bool("ZOS_READ_ENABLED", values.get("ZOS_READ_ENABLED", ""), False)
        if not pipe_secret:
            raise ValueError("TOOL_RESEARCH_TOOLS lists a tool without TOOL_RESEARCH_PIPE_SECRET: the agent answers "
                             "a tool-research request only with the entry's own Pipe-held secret (ADR-0017 D4). "
                             "Create the Secret (key pipe-secret) and set it, or clear TOOL_RESEARCH_TOOLS")
        others = [values.get(key, "") for key in ("ZOS_READ_SECRET", "ZOS_BRIDGE_TOKEN_SECRET",
                                                 "ZOS_READ_PIPE_SECRET", "ZOS_READ_AUDIT_SECRET")]
        if pipe_secret in (*others, audit_secret):
            raise ValueError("TOOL_RESEARCH_PIPE_SECRET must differ from ZOS_READ_SECRET, ZOS_BRIDGE_TOKEN_SECRET, "
                             "ZOS_READ_PIPE_SECRET, ZOS_READ_AUDIT_SECRET and TOOL_RESEARCH_AUDIT_SECRET: the "
                             "entry's secret has its own Secret, rotation and readers")
        if zos_on:
            # One audit tag for a user on every audit line: the read's key, named again or not.
            zos_key = values.get("ZOS_READ_AUDIT_SECRET_KEY", "") or ZOS_DEFAULT_AUDIT_KEY
            if audit_secret and (audit_secret, audit_key) != (values.get("ZOS_READ_AUDIT_SECRET", ""), zos_key):
                raise ValueError("TOOL_RESEARCH_AUDIT_SECRET must be empty or name ZOS_READ_AUDIT_SECRET, with the "
                                 "same data key, while ZOS_READ_ENABLED=true: a user has one audit tag on every "
                                 "audit line (ADR-0017 D4). Clear TOOL_RESEARCH_AUDIT_SECRET, or set it and "
                                 "TOOL_RESEARCH_AUDIT_SECRET_KEY to the z/OS read's")
        elif not audit_secret and parse_strict_bool("OPENWEBUI_ENABLED", values.get("OPENWEBUI_ENABLED", ""), True):
            raise ValueError("TOOL_RESEARCH_TOOLS lists a tool without TOOL_RESEARCH_AUDIT_SECRET while "
                             "ZOS_READ_ENABLED=false: the docs Pipe tags every tool-research call with a keyed "
                             "audit tag (ADR-0017 D4) and makes no such call without its key. Create the Secret "
                             "and set it, or clear TOOL_RESEARCH_TOOLS")
    if "splunk" in sources:
        _tool_research_splunk(values, splunk_secret, smf)
    if "gitlab" in sources:
        _tool_research_gitlab(values, gitlab_secret)
    splunk = {**({"secretName": splunk_secret} if splunk_secret else {}), **({"smf": smf} if smf else {}),
              **({"pacedCheck": True} if paced_check else {})}
    # The deadline as the agent pod will get it: the operator's key, else the chart default.
    # `request_overrides` keeps its own refusals of a malformed key.
    deadline = request_overrides(values).get("requestDeadlineSeconds", REQUEST_DEADLINE_DEFAULT_S)
    # The rule's own numbers as the pod will hold them; a set key outside its range is
    # refused here with its fixed message.
    held = tunables.effective(values)
    rule = {name: float(held[name]) for name in TOOL_RESEARCH_RULE_SETTINGS}
    # Either deadline of a tool-research turn stays below the route timeout and, until the
    # paced check is recorded, below ADR-0017 D6's interim 300 s, whichever is lower; the
    # recorded check lifts the interim bound (decided 2026-12-10).
    ceiling = route_timeout(values) if paced_check else min(route_timeout(values), OPERATION_DEADLINE_INTERIM_S)
    if not paced_check and rule["tool_research_deadline_s"] <= 0 and deadline >= OPERATION_DEADLINE_INTERIM_S:
        raise ValueError(
            f"TOOL_RESEARCH_ENABLED=true needs an operation deadline below {OPERATION_DEADLINE_INTERIM_S}: with "
            "TOOL_RESEARCH_DEADLINE_S unset a tool-research turn runs under REQUEST_DEADLINE_S, and an answer may "
            f"take {OPERATION_DEADLINE_INTERIM_S} s or more only where sh scripts/airgap/long_answer_check.sh has "
            "passed (ADR-0017 D6). Then set LONG_ANSWER_CHECK_PASSED=true; else set TOOL_RESEARCH_DEADLINE_S, lower "
            "REQUEST_DEADLINE_S, or set TOOL_RESEARCH_ENABLED=false")
    if not tool_research_starts(deadline, **rule):
        stage, reserve = rule["tool_research_stage_budget_s"], rule["tool_research_answer_reserve_s"]
        needed = tool_research_needed_s(**rule)
        own = rule["tool_research_deadline_s"]
        # The highest deadline either key takes: REQUEST_DEADLINE_S is whole seconds below the
        # ceiling, and TOOL_RESEARCH_DEADLINE_S ends at the same second. A sum that
        # reaches it fits under no deadline, so the refusal names the sum's keys instead.
        highest = ceiling - 1
        if needed >= highest:
            raise ValueError(
                "TOOL_RESEARCH_ENABLED=true needs TOOL_RESEARCH_STAGE_BUDGET_S plus TOOL_RESEARCH_ANSWER_RESERVE_S "
                f"below {highest}: the agent refuses to start unless its stage budget ({stage:g} s) plus its "
                f"answer reserve ({reserve:g} s) is strictly below the operation deadline (ADR-0017 D2, D6), and "
                f"no deadline above {highest} can be set. Lower TOOL_RESEARCH_STAGE_BUDGET_S or "
                "TOOL_RESEARCH_ANSWER_RESERVE_S, or set TOOL_RESEARCH_ENABLED=false")
        if own > 0 and deadline <= 0:
            raise ValueError(
                "TOOL_RESEARCH_ENABLED=true needs REQUEST_DEADLINE_S above 0: the agent refuses to start with the "
                "mode on and no request deadline, whatever TOOL_RESEARCH_DEADLINE_S is (ADR-0017 D2, D6). Set "
                "REQUEST_DEADLINE_S, or set TOOL_RESEARCH_ENABLED=false")
        if own > 0:
            raise ValueError(
                f"TOOL_RESEARCH_ENABLED=true needs TOOL_RESEARCH_DEADLINE_S above {needed:g}: the agent refuses "
                f"to start unless its stage budget ({stage:g} s) plus its answer reserve ({reserve:g} s) is "
                "strictly below the mode's own deadline (ADR-0017 D2, D6). Set TOOL_RESEARCH_DEADLINE_S, or set "
                "TOOL_RESEARCH_ENABLED=false")
        raise ValueError(
            f"TOOL_RESEARCH_ENABLED=true needs REQUEST_DEADLINE_S above {needed:g}: the agent "
            f"refuses to start unless its stage budget ({stage:g} s) plus its answer reserve ({reserve:g} s) is "
            f"strictly below the request deadline (ADR-0017 D2, D6), and REQUEST_DEADLINE_S stays below "
            f"{ceiling}. Set REQUEST_DEADLINE_S, or set TOOL_RESEARCH_ENABLED=false")
    # ADR-0017 D6 and D10 step 5: no Splunk tool before the paced check and an approved
    # operation deadline above 300 s. The recorded check lifts the interim bound above, so the
    # deadline then lies between 300 s and the route timeout (ROUTE_TIMEOUT_S of 302 or more).
    operation_deadline = rule["tool_research_deadline_s"] or deadline
    if "splunk" in sources and not (paced_check and operation_deadline > OPERATION_DEADLINE_INTERIM_S):
        raise ValueError(TOOL_RESEARCH_SPLUNK_D6_REFUSAL)
    if "splunk_explore" in tools:
        _tool_research_explore(values, tools)
    if any(tool not in TOOL_RESEARCH_QUALIFIED_TOOLS for tool in tools):
        raise ValueError("TOOL_RESEARCH_TOOLS names a tool with no scenarios in the site qualification command "
                         "(ADR-0017 D8, D10): it cannot be listed until its scenarios exist; tool names are not "
                         "shown. Remove it from TOOL_RESEARCH_TOOLS")
    # A Secret reference is written only when the operator names one, so a selection
    # without one writes what it did.
    return {
        "enabled": True, "tools": tools,
        **({"pipeSecret": {"secretName": pipe_secret}} if pipe_secret else {}),
        **({"auditKey": {"secretName": audit_secret, "key": audit_key}} if audit_secret else {}),
        **({"splunk": splunk} if splunk else {}),
        **({"gitlab": {"secretName": gitlab_secret}} if gitlab_secret else {}),
    }


# The agent's start-up rule for research mode (config.Settings._research_mode_bounds, ADR-0013
# D4), restated for the same reason as the tool-research one: the stage budget plus the
# timeouts of one search must be strictly below the request deadline. The stage budget and the
# rerank timeout, candidate count and batch size are site tunables, read through
# `tunables.effective` as the agent pod will hold them; with rerank on, the rule counts the rerank
# timeout once per sequential rerank request of one search but one (at least one). One search's other timeouts are the agent's embed and Qdrant timeouts. Neither has an
# operator key for the agent pod and the chart renders neither into it (EMBED_TIMEOUT_S reaches
# the ingest Job only), so the pod holds the agent's defaults: they are kept here by Setting
# name, and tests check each against the agent's Settings and drive this rule and the agent's
# Settings, built from the rendered pod, with one table.
RESEARCH_SEARCH_TIMEOUTS_S: dict[str, float] = {"embed_timeout_s": 60.0, "qdrant_timeout_s": 30.0}
# The agent's default hit limit, for the second half of the rule: the first search counts toward the
# packed cap and is never dropped, so a hit limit at or above the cap would end the mode before its
# first planning call.
ANSWER_HIT_LIMIT_DEFAULT = 16
_RERANK_TIMEOUT_DEFAULT_S = float(tunables.BY_NAME["RERANK_TIMEOUT_S"].default)
_RERANK_CANDIDATES_DEFAULT = int(tunables.BY_NAME["RERANK_CANDIDATES"].default)
_RERANK_BATCH_SIZE_DEFAULT = int(tunables.BY_NAME["RERANK_BATCH_SIZE"].default)


def research_search_overrun_s(rerank_enabled: bool, rerank_timeout_s: float = _RERANK_TIMEOUT_DEFAULT_S,
                              rerank_candidates: int = _RERANK_CANDIDATES_DEFAULT,
                              rerank_batch_size: int = _RERANK_BATCH_SIZE_DEFAULT) -> float:
    """Seconds of one search in flight the rule counts past the stage budget (the agent's
    Settings.research_search_overrun_s): embed plus Qdrant, and while rerank is on the rerank
    timeout for each of the search's sequential rerank requests but one, at least one."""
    overrun = RESEARCH_SEARCH_TIMEOUTS_S["embed_timeout_s"] + RESEARCH_SEARCH_TIMEOUTS_S["qdrant_timeout_s"]
    if rerank_enabled:
        requests = math.ceil(rerank_candidates / rerank_batch_size)
        overrun += rerank_timeout_s * max(1, requests - 1)
    return overrun


def research_mode_starts(request_deadline_s: float, stage_budget_s: float, rerank_enabled: bool,
                         rerank_timeout_s: float = _RERANK_TIMEOUT_DEFAULT_S,
                         rerank_candidates: int = _RERANK_CANDIDATES_DEFAULT,
                         rerank_batch_size: int = _RERANK_BATCH_SIZE_DEFAULT) -> bool:
    """Whether the agent starts with research mode on: the request deadline is set, and the
    stage budget plus the counted timeouts of one search is strictly below it."""
    overrun = research_search_overrun_s(rerank_enabled, rerank_timeout_s, rerank_candidates, rerank_batch_size)
    return request_deadline_s > 0 and stage_budget_s + overrun < request_deadline_s


def require_research_mode_starts(values: Mapping[str, str]) -> None:
    """Refuse, before any change, a research-mode selection the agent would refuse to start
    with. Off (the default) checks nothing. Call it after the owners of the keys it reads
    (`request_overrides`, the tunables, the operator booleans), which keep their own refusals
    of a malformed key."""
    if not parse_strict_bool(RESEARCH_MODE_KEY, values.get(RESEARCH_MODE_KEY, ""), False):
        return
    # Each number as the agent pod will get it: the operator's key, else the chart default
    # (the deadline) or the agent's default (the stage budget); rerank as the mapper renders it.
    deadline = request_overrides(values).get("requestDeadlineSeconds", REQUEST_DEADLINE_DEFAULT_S)
    held = tunables.effective(values)
    stage = float(held["research_stage_budget_s"])
    rerank_numbers = (float(held["rerank_timeout_s"]), int(held["rerank_candidates"]), int(held["rerank_batch_size"]))
    rerank = lenient_bool(values.get("RERANK_ENABLED", ""))
    # What search.qdrant_timeout_s of limits.yaml adds to the release's.
    longer = float(limits_file.value("search.qdrant_timeout_s", values)) - RESEARCH_SEARCH_TIMEOUTS_S["qdrant_timeout_s"]
    if not research_mode_starts(deadline, stage + longer, rerank, *rerank_numbers):
        overrun = research_search_overrun_s(rerank, *rerank_numbers) + longer
        # With ROUTE_TIMEOUT_S set, a sum that no whole-second deadline below the route can
        # clear names the route instead; unset keeps the text below byte for byte.
        lowest = math.floor(stage + overrun) + 1
        route = route_timeout(values)
        if values.get(ROUTE_TIMEOUT_KEY, "") and lowest >= route:
            raise ValueError(
                f"{RESEARCH_MODE_KEY}=true needs ROUTE_TIMEOUT_S of at least {lowest + 1}: the agent refuses to "
                f"start unless its research stage budget ({stage:g} s) plus the timeouts of one search "
                f"({overrun:g} s) is strictly below the request deadline (ADR-0013 D4), and the request deadline "
                "stays below the route timeout. Raise ROUTE_TIMEOUT_S and REQUEST_DEADLINE_S, lower "
                f"RESEARCH_STAGE_BUDGET_S, or set {RESEARCH_MODE_KEY}=false")
        raise ValueError(
            f"{RESEARCH_MODE_KEY}=true needs REQUEST_DEADLINE_S above {stage + overrun:g}: the agent refuses to "
            f"start unless its research stage budget ({stage:g} s) plus the timeouts of one search ({overrun:g} s) "
            "is strictly below the request deadline (ADR-0013 D4), and REQUEST_DEADLINE_S stays below "
            f"{route_timeout(values)}. Set REQUEST_DEADLINE_S, or set {RESEARCH_MODE_KEY}=false")
    hit_limit = _bounded_integers(
        values, {"ANSWER_HIT_LIMIT": REASONING_INTEGER_FIELDS["ANSWER_HIT_LIMIT"]}
    ).get("answerHitLimit", ANSWER_HIT_LIMIT_DEFAULT)
    cap = held["research_max_packed_excerpts"]
    if int(str(hit_limit)) >= int(cap):
        raise ValueError(
            f"{RESEARCH_MODE_KEY}=true needs RESEARCH_MAX_PACKED_EXCERPTS above ANSWER_HIT_LIMIT: the agent refuses "
            f"to start with a packed cap ({cap}) at or below the hit limit ({hit_limit}), because a full first "
            "search would leave no follow-up search a place (ADR-0013 D4). Raise RESEARCH_MAX_PACKED_EXCERPTS, "
            f"lower ANSWER_HIT_LIMIT, or set {RESEARCH_MODE_KEY}=false")


def require_one_text_around_hits(values: Mapping[str, str]) -> None:
    """The agent's start-up rule (config.Settings): the near passages and the reading window are two
    ways to add the text around the hits, and one answer takes one of them."""
    held = tunables.effective(values)
    if held["answer_near_tokens"] and held["answer_window_enabled"]:
        raise ValueError(
            "ANSWER_NEAR_TOKENS above 0 and ANSWER_WINDOW_ENABLED=true cannot both be on: the agent refuses to "
            "start. Each adds text around the hits; set ANSWER_NEAR_TOKENS=0 or ANSWER_WINDOW_ENABLED=false"
            + presets.origin("ANSWER_NEAR_TOKENS", values))


def validate_operator_booleans(values: Mapping[str, str]) -> None:
    require_no_retired_keys(values)
    for name in OPERATOR_BOOL_KEYS:
        parse_strict_bool(name, values.get(name, ""), False)


def _yaml_escapes(encoded: str) -> str:
    """ASCII JSON with each surrogate pair in YAML's 8-digit form: the chart's YAML reader refuses JSON's."""

    def pair(match: re.Match[str]) -> str:
        if match.group(1) is None:
            return match.group(0)  # an escaped backslash, kept as is
        high, low = int(match.group(1), 16), int(match.group(2), 16)
        return f"\\U{0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00):08X}"

    return re.sub(r"\\\\|\\u(d[89ab][0-9a-f]{2})\\u(d[c-f][0-9a-f]{2})", pair, encoded)


def yaml_json_string(text: str) -> str:
    """`text` as a JSON string YAML reads back byte-exact (`_yaml_escapes`), DEL escaped too."""
    return _yaml_escapes(json.dumps(text, ensure_ascii=True)).replace("\x7f", "\\u007f")


class JsonObject(dict):
    """An operator-supplied JSON object carried into the release values: arbitrary text, so the
    values serializer writes it as one JSON flow mapping (YAML reads JSON), not block keys."""

    def flow(self) -> str:
        """ASCII JSON with each surrogate-pair escape in YAML's 8-digit form."""
        return _yaml_escapes(json.dumps(self, ensure_ascii=True))


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result or not key:
            raise ValueError("duplicate or empty key")
        result[key] = value
    return result


def _reject_json_constant(_name: str) -> object:
    raise ValueError("non-finite number")


def _finite_json(value: object) -> bool:
    """Finite, and integers exact through the chart: Helm reads every number
    as a 64-bit float, which would silently change a larger integer."""
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return abs(value) <= 2**53
    if isinstance(value, dict):
        return all(_finite_json(item) for item in value.values())
    if isinstance(value, list):
        return all(_finite_json(item) for item in value)
    return True


def model_argument_overrides(values: Mapping[str, str]) -> dict[str, object]:
    """Model request arguments as chart values (empty omitted), by rosetta.model_args' rules
    so a refusal stops at preflight, not pod startup. Diagnostics never echo the supplied text."""
    result: dict[str, object] = {}
    transport = values.get(EFFORT_TRANSPORT_KEY, "")
    if transport != "":
        if transport not in EFFORT_TRANSPORTS:
            raise ValueError(f"{EFFORT_TRANSPORT_KEY} must be top_level, chat_template or none")
        result["effortTransport"] = transport
    raw = values.get(EXTRA_BODY_KEY, "").strip()
    if raw != "":
        shape = (f"{EXTRA_BODY_KEY} must be one JSON object with unique, nonempty keys and finite numbers"
                 " (integers within 2^53)")
        if len(raw) > EXTRA_BODY_MAX_CHARS:
            raise ValueError(f"{EXTRA_BODY_KEY} must be at most {EXTRA_BODY_MAX_CHARS} characters")
        try:
            body = json.loads(raw, object_pairs_hook=_unique_json_object, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            raise ValueError(shape) from None
        if not isinstance(body, dict) or not _finite_json(body):
            raise ValueError(shape)
        try:
            # An unpaired surrogate escape cannot be sent as a request body.
            json.dumps(body, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError(shape) from None
        for key in EXTRA_BODY_PROTECTED_KEYS:
            if key in body:
                raise ValueError(f"{EXTRA_BODY_KEY} must not set the protected field {key}")
        for key, owner in EXTRA_BODY_OWNED_KEYS.items():
            if key in body:
                raise ValueError(f"{EXTRA_BODY_KEY} must not set {key}; use {owner}")
        kwargs = body.get("chat_template_kwargs", {})
        if not isinstance(kwargs, dict):
            raise ValueError(f"{EXTRA_BODY_KEY} chat_template_kwargs must be a JSON object")
        if "reasoning_effort" in kwargs and transport != "none":
            raise ValueError(
                f"{EXTRA_BODY_KEY} chat_template_kwargs.reasoning_effort requires {EFFORT_TRANSPORT_KEY}=none")
        if body:
            result["extraBody"] = JsonObject(body)
    return result


def _bounded_integers(
    values: Mapping[str, str], fields: Mapping[str, tuple[str, int, int]]
) -> dict[str, object]:
    """Explicit integer selections as chart fields; empty/unset stays omitted.
    Field-only errors never echo supplied text."""
    result: dict[str, object] = {}
    for name, (field, minimum, maximum) in fields.items():
        raw = values.get(name, "")
        if raw == "":
            continue
        message = f"{name} must be an integer from {minimum} to {maximum}"
        if not re.fullmatch(r"[0-9]+", raw):
            raise ValueError(message)
        try:
            number = int(raw)
        except ValueError:
            raise ValueError(message) from None
        if not minimum <= number <= maximum:
            raise ValueError(message)
        result[field] = number
    return result


def ingest_overrides(values: Mapping[str, str]) -> dict[str, object]:
    """Explicit ingest Job selections; unset keeps the Settings
    defaults. Seconds take up to three decimals; diagnostics never echo input."""
    result = _bounded_integers(values, INGEST_INTEGER_FIELDS)
    for name, (field, minimum, maximum) in INGEST_SECONDS_FIELDS.items():
        raw = values.get(name, "")
        if raw == "":
            continue
        if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3})?", raw) or not minimum <= float(raw) <= maximum:
            raise ValueError(f"{name} must be a number from {minimum} to {maximum}")
        result[field] = float(raw) if "." in raw else int(raw)
    return result


def embedding_overrides(values: Mapping[str, str]) -> dict[str, object]:
    """Explicit models.embedding selections, read by the agent and the
    ingest Job alike; unset keeps the Settings default (0 = unbounded)."""
    return _bounded_integers(values, EMBEDDING_INTEGER_FIELDS)


def served_efforts(values: Mapping[str, str]) -> list[str]:
    """LLM_REASONING_EFFORTS as listed (its default while unset); refuses unknown or repeated entries."""
    raw = values.get("LLM_REASONING_EFFORTS", "")
    parts = [part.strip() for part in (raw or REASONING_EFFORT_DEFAULTS["LLM_REASONING_EFFORTS"]).split(",")]
    if any(part not in REASONING_EFFORTS for part in parts) or len(set(parts)) != len(parts):
        raise ValueError("LLM_REASONING_EFFORTS must list distinct low/medium/high/xhigh values")
    return parts


def require_plan_effort_sent(values: Mapping[str, str]) -> None:
    """The agent's start-up rule for TOOL_RESEARCH_PLAN_EFFORT (config.Settings), restated word for
    word: an effort other than lowest is one LLM_REASONING_EFFORTS lists, and one the transport
    sends. A word outside the vocabulary is the tunable's own refusal (tunables.py), made first."""
    plan = values.get(PLAN_EFFORT_KEY, "")
    if plan not in REASONING_EFFORTS:
        return
    if plan not in served_efforts(values):
        raise ValueError(f"{PLAN_EFFORT_KEY} must be one of LLM_REASONING_EFFORTS or lowest")
    if values.get(EFFORT_TRANSPORT_KEY, "") == "none":
        raise ValueError(f"{PLAN_EFFORT_KEY} other than lowest needs {EFFORT_TRANSPORT_KEY} top_level or "
                         "chat_template: with none no effort is sent")


# config.Settings' defaults of the keys CHAT_COMPACT_AT_TOKENS is held against, and its token
# safety margin, which no operator key sets; tests compare the two rules at the boundary.
CHAT_COMPACT_KEY = "CHAT_COMPACT_AT_TOKENS"
CHAT_COMPACT_WINDOW_DEFAULTS = {
    "LLM_MAX_MODEL_LEN": 262144, "LLM_RESERVED_OUTPUT_TOKENS": 2560,
    "LLM_THINKING_RESERVE_TOKENS_SIMPLE": 8192, "LLM_THINKING_RESERVE_TOKENS_COMPLEX": 8192,
}
TOKEN_SAFETY_MARGIN = 128


def require_chat_compact_fits(values: Mapping[str, str]) -> None:
    """The agent's start-up rule for CHAT_COMPACT_AT_TOKENS (config.Settings), with the highest
    value this window can hold. Unset checks nothing. Call it after the owners of the keys it
    reads, which keep their own refusals of a malformed key."""
    threshold = int(tunables.effective(values)["chat_compact_at_tokens"])
    if not threshold:
        return
    held = {name: int(values.get(name, "") or default) for name, default in CHAT_COMPACT_WINDOW_DEFAULTS.items()}
    most = held["LLM_MAX_MODEL_LEN"] - held["LLM_RESERVED_OUTPUT_TOKENS"] - TOKEN_SAFETY_MARGIN - max(
        held["LLM_THINKING_RESERVE_TOKENS_SIMPLE"], held["LLM_THINKING_RESERVE_TOKENS_COMPLEX"])
    if threshold > most:
        raise ValueError(
            f"{CHAT_COMPACT_KEY} must be at most {most}: LLM_MAX_MODEL_LEN less LLM_RESERVED_OUTPUT_TOKENS, "
            f"the larger thinking reserve and a margin of {TOKEN_SAFETY_MARGIN} tokens")


# Below this room for its prompt a model still answers, from few passages or none on a long question.
ANSWER_ROOM_LOW = 7000
# Below this room no question fits: the instructions alone take more (served_models.ANSWER_ROOM_LEAST).
ANSWER_ROOM_LEAST = 400


def _answer_room(values: Mapping[str, str]) -> tuple[dict[str, int], int, int]:
    """The window keys as they count, and the tokens they leave the prompt of a simple and of a
    complex question."""
    held = {name: int(values.get(name, "") or default) for name, default in CHAT_COMPACT_WINDOW_DEFAULTS.items()}
    left = held["LLM_MAX_MODEL_LEN"] - held["LLM_RESERVED_OUTPUT_TOKENS"] - TOKEN_SAFETY_MARGIN
    return (held, left - held["LLM_THINKING_RESERVE_TOKENS_SIMPLE"],
            left - held["LLM_THINKING_RESERVE_TOKENS_COMPLEX"])


def _disabled_models(values: Mapping[str, str]) -> set[str]:
    return {model["id"] for model in json.loads(values.get(tunables.MODELS_ENV) or "{}").get("disabled", ())}


def disabled_window_warnings(values: Mapping[str, str]) -> list[str]:
    """One line for each disabled model that require_answer_window would refuse: nobody can choose it, so
    it does not stop the release of the others."""
    disabled = _disabled_models(values)
    lines = []
    for name, own in other_model_values(values) if disabled else ():
        if name in disabled:
            try:
                require_answer_window(own)
            except ValueError as exc:
                lines.append(f"models.{name} is disabled and would be refused if it were enabled: {exc}")
    return lines


def require_answer_window(values: Mapping[str, str]) -> None:
    """The agent's start-up rule for a model's window (served_models.require_answer_window): with no
    room left for any prompt every question is refused. Call it after the owners of the keys."""
    held, simple, complex_ = _answer_room(values)
    if values.get("LLM_MODEL_REASONING") and max(simple, complex_) < ANSWER_ROOM_LEAST:
        raise ValueError(
            f"LLM_MAX_MODEL_LEN is {held['LLM_MAX_MODEL_LEN']}, and the reserves leave no room in it for a "
            f"question, whose instructions take at least {ANSWER_ROOM_LEAST} tokens: "
            f"LLM_RESERVED_OUTPUT_TOKENS {held['LLM_RESERVED_OUTPUT_TOKENS']}, "
            f"LLM_THINKING_RESERVE_TOKENS_SIMPLE {held['LLM_THINKING_RESERVE_TOKENS_SIMPLE']}, "
            f"LLM_THINKING_RESERVE_TOKENS_COMPLEX {held['LLM_THINKING_RESERVE_TOKENS_COMPLEX']} and a margin of "
            f"{TOKEN_SAFETY_MARGIN}. Set LLM_MAX_MODEL_LEN to the window the model is served with, or lower "
            "the reserves")


def answer_window_notices(values: Mapping[str, str]) -> list[str]:
    """One line for each model whose window answers, but badly; a refused one has none."""
    lines = []
    for name, own in (("", values), *other_model_values(values)):
        _, simple, complex_ = _answer_room(own)
        where = f"models.{name}: " if name else ""
        if not own.get("LLM_MODEL_REASONING") or max(simple, complex_) < ANSWER_ROOM_LEAST:
            continue
        if min(simple, complex_) < ANSWER_ROOM_LEAST:
            kind, key = (("simple", "LLM_THINKING_RESERVE_TOKENS_SIMPLE") if simple < ANSWER_ROOM_LEAST
                         else ("complex", "LLM_THINKING_RESERVE_TOKENS_COMPLEX"))
            lines.append(f"{where}LLM_MAX_MODEL_LEN leaves no room for a {kind} question, so each of them is "
                         f"refused: raise it, or lower {key}")
        elif min(simple, complex_) < ANSWER_ROOM_LOW:
            lines.append(f"{where}LLM_MAX_MODEL_LEN leaves {min(simple, complex_)} tokens for the question, the "
                         "chat and the passages: answers rest on few passages, and a long question is refused")
    return lines


def selection_notices(values: Mapping[str, str]) -> list[str]:
    """One line for each model whose search offers no more passages than an answer takes: candidate
    selection then has nothing to choose and makes no call (docs/agent.md#candidate-selection)."""
    lines = []
    for name, own in (("", values), *other_model_values(values)):
        taken = int(own.get("ANSWER_HIT_LIMIT", "") or ANSWER_HIT_LIMIT_DEFAULT)
        offered = int(tunables.effective(own)["answer_select_candidates"])
        if (own.get("LLM_MODEL_REASONING") and taken >= offered
                and parse_strict_bool(SELECT_KEY, own.get(SELECT_KEY, ""), True)):
            where = f"models.{name}: " if name else ""
            lines.append(f"{where}ANSWER_HIT_LIMIT ({taken}) is not below ANSWER_SELECT_CANDIDATES ({offered}), so the "
                         "selection call never runs: the answer takes the passages in the order of the search. Lower "
                         f"ANSWER_HIT_LIMIT or raise ANSWER_SELECT_CANDIDATES; {SELECT_KEY}=false says that it is meant "
                         "and ends this notice")
    return lines


def require_callers_keys_encrypted(values: Mapping[str, str]) -> None:
    """The agent's start-up rule for CALLER_MODEL_KEYS_ENABLED (config.Settings), restated word for
    word: a caller's key reaches the model gateway over TLS only. One address serves every model of
    the models file. common.sh filled an empty LLM_BASE_URL from GATEWAY_BASE_URL."""
    if (values.get("CALLER_MODEL_KEYS_ENABLED") == "true" and values.get("LLM_MODEL_REASONING")
            and not values.get("LLM_BASE_URL", "").startswith("https://")):
        raise ValueError(
            "CALLER_MODEL_KEYS_ENABLED=true needs an https:// LLM_BASE_URL (or GATEWAY_BASE_URL): the model "
            "keys of users and departments would cross the network unencrypted. Set the gateway's https:// "
            "address, with GATEWAY_CA_CONFIGMAP for a site CA, or CALLER_MODEL_KEYS_ENABLED=false")


def reasoning_overrides(values: Mapping[str, str]) -> dict[str, object]:
    """Bound explicit app settings (limits match config.Settings) without inventing deployment
    defaults. Empty stays omitted; zero and false are explicit. Errors never echo supplied text."""
    result: dict[str, object] = model_argument_overrides(values)
    result.update(_bounded_integers(values, REASONING_INTEGER_FIELDS))
    for name, field in REASONING_EFFORT_FIELDS.items():
        raw = values.get(name, "")
        if raw == "":
            continue
        if raw not in REASONING_EFFORTS:
            raise ValueError(f"{name} must be low/medium/high/xhigh")
        result[field] = raw
    # The served template's effort domain; both efforts, explicit or default,
    # must be members so neither the default nor the complex path sends another.
    raw = values.get("LLM_REASONING_EFFORTS", "")
    parts = served_efforts(values)
    if raw != "":
        # Canonical ascending form: whatever preflight accepts, the chart schema accepts.
        result["reasoningEfforts"] = ",".join(effort for effort in REASONING_EFFORTS if effort in parts)
    for name in REASONING_EFFORT_FIELDS:
        if (values.get(name, "") or REASONING_EFFORT_DEFAULTS[name]) not in parts:
            raise ValueError(f"{name} must be one of LLM_REASONING_EFFORTS")
    for name in ("LLM_REASONING_EFFORT_QUICK", "LLM_REASONING_EFFORT_THOROUGH"):
        if values.get(name, "") not in ("", "lowest", "highest", *parts):
            raise ValueError(f"{name} must be one of LLM_REASONING_EFFORTS")
    if values.get("LLM_STREAM", "") != "":
        result["stream"] = parse_strict_bool("LLM_STREAM", values["LLM_STREAM"], False)
    if values.get(FOLLOWUP_ANCHOR_KEY, "") != "":
        result["followupAnchorEnabled"] = parse_strict_bool(FOLLOWUP_ANCHOR_KEY, values[FOLLOWUP_ANCHOR_KEY], False)
    if values.get(CODING_MODE_KEY, "") != "":
        result["codingModeEnabled"] = parse_strict_bool(CODING_MODE_KEY, values[CODING_MODE_KEY], True)
    if values.get(SPL_MODE_KEY, "") != "":
        result["splModeEnabled"] = parse_strict_bool(SPL_MODE_KEY, values[SPL_MODE_KEY], False)
    if values.get(CHAT_IMAGES_KEY, "") != "":
        result["chatImagesEnabled"] = parse_strict_bool(CHAT_IMAGES_KEY, values[CHAT_IMAGES_KEY], False)
    if values.get(RESEARCH_MODE_KEY, "") != "":
        result["researchModeEnabled"] = parse_strict_bool(RESEARCH_MODE_KEY, values[RESEARCH_MODE_KEY], False)
    if values.get(SELECT_KEY, "") != "":
        result["answerSelectEnabled"] = parse_strict_bool(SELECT_KEY, values[SELECT_KEY], True)
    if values.get(EXPAND_KEY, "") != "":
        result["answerExpandEnabled"] = parse_strict_bool(EXPAND_KEY, values[EXPAND_KEY], True)
    source = values.get(TOKEN_COUNT_SOURCE_KEY, "")
    if source != "":
        if source not in TOKEN_COUNT_SOURCES:
            raise ValueError(f"{TOKEN_COUNT_SOURCE_KEY} must be tokenize, completion_usage, auto or estimate")
        result["tokenCountSource"] = source
    return result


def route_timeout(values: Mapping[str, str]) -> int:
    """The route timeout the chart will render: ROUTE_TIMEOUT_S, else 300. A set key is
    refused outside its range, and while the tool-research deadline is set at or above it
    (without the paced check every accepted value of that key is below 300, so unset needs no
    check then). Errors name the keys, never the supplied text."""
    raw = values.get(ROUTE_TIMEOUT_KEY, "")
    # With the paced check recorded (ADR-0017 D6) the key's range passes 299, so unset is checked too.
    if raw == "" and not tunables.long_answers_allowed(values):
        return ROUTE_TIMEOUT_SECONDS
    minimum, maximum = ROUTE_TIMEOUT_RANGE
    if raw and (not re.fullmatch(r"[0-9]{1,10}", raw) or not minimum <= int(raw) <= maximum):
        raise ValueError(f"{ROUTE_TIMEOUT_KEY} must be an integer from {minimum} to {maximum}")
    route = int(raw) if raw else ROUTE_TIMEOUT_SECONDS
    if float(tunables.effective(values)["tool_research_deadline_s"]) >= route:
        raise ValueError("TOOL_RESEARCH_DEADLINE_S must be below ROUTE_TIMEOUT_S: a tool-research turn's own "
                         "deadline must end before the route cut (ADR-0017 D6). Lower TOOL_RESEARCH_DEADLINE_S, "
                         "or raise ROUTE_TIMEOUT_S")
    return route


def request_overrides(values: Mapping[str, str]) -> dict[str, int | float]:
    """Explicit request-bound selections as chart values; empty is omitted. A nonzero deadline stays
    below the route timeout so the agent's 504 fires before the route cut; with the deadline key
    unset, the chart's deadline must. Errors name the field."""
    result: dict[str, int | float] = {}
    for name, (field, minimum, maximum) in REQUEST_INTEGER_FIELDS.items():
        raw = values.get(name, "")
        if raw == "":
            continue
        if not re.fullmatch(r"[0-9]{1,10}", raw) or not minimum <= int(raw) <= maximum:
            raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
        result[field] = int(raw)
    route = route_timeout(values)
    deadline = result.get("requestDeadlineSeconds")
    if deadline is not None and deadline >= route:
        raise ValueError(f"REQUEST_DEADLINE_S must be 0 or below the {route} s route timeout")
    if deadline is None and route <= REQUEST_DEADLINE_DEFAULT_S:
        raise ValueError(f"ROUTE_TIMEOUT_S must be above {REQUEST_DEADLINE_DEFAULT_S} while REQUEST_DEADLINE_S is "
                         f"unset: the agent gets the chart's {REQUEST_DEADLINE_DEFAULT_S} s request deadline, which "
                         "must end before the route cut. Raise ROUTE_TIMEOUT_S, or set REQUEST_DEADLINE_S below it")
    body = {**REQUEST_BODY_DEFAULTS, **{k: v for k, v in result.items() if k in REQUEST_BODY_DEFAULTS}}
    if body["requestBodyBudgetBytes"] < body["requestMaxBodyBytes"]:
        raise ValueError("REQUEST_BODY_BUDGET_BYTES must be at least REQUEST_MAX_BODY_BYTES")
    raw = values.get(REQUEST_WAIT_KEY, "")
    if raw != "":
        if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3})?", raw) or float(raw) > 300:
            raise ValueError(f"{REQUEST_WAIT_KEY} must be a number from 0 to 300")
        result["requestQueueWaitSeconds"] = float(raw) if "." in raw else int(raw)
    # A body waiting for budget bytes outside /v1/chat* waits the full queue wait, not
    # capped by the deadline, before its fixed 503: the route must not cut it first.
    if result.get("requestQueueWaitSeconds", REQUEST_QUEUE_WAIT_DEFAULT_S) > route:
        raise ValueError(f"{REQUEST_WAIT_KEY} must not be above ROUTE_TIMEOUT_S: a request waiting for body "
                         "bytes waits that long before its 503, which must come before the route cut. Lower "
                         f"{REQUEST_WAIT_KEY}, or raise ROUTE_TIMEOUT_S")
    return result


# Site sizing: quota-bound sites fit the release with these keys (free-form overlays stay CI-only);
# unset keeps the chart default. SIZING_DEFAULTS mirrors charts/qdrant-openshift.values.yaml and
# charts/rosetta/values.yaml (a test pins both) so a lone limit or request is compared
# against the value that will render.
SIZING_DEFAULTS = {
    "QDRANT": {"requests": {"cpu": "4", "memory": "16Gi"}, "limits": {"cpu": "8", "memory": "32Gi"}},
    "INGEST": {"requests": {"cpu": "4", "memory": "8Gi"}, "limits": {"cpu": "16", "memory": "32Gi"}},
    "AGENT": {"requests": {"cpu": "250m", "memory": "512Mi"}, "limits": {"cpu": "2", "memory": "2Gi"}},
    # Splunk and GitLab gateway (teamTools.splunk/gitlab.resources) and z/OS FTP bridge
    # (zosRead.resources) containers: same rules, checked by team_tools_config and
    # zos_read_config even while the feature is off; rendered only while it is enabled.
    "SPLUNK_GATEWAY": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "512Mi"}},
    "GITLAB_GATEWAY": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "512Mi"}},
    "ZOS_BRIDGE": {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "512Mi"}},
}
SIZING_PREFIXES = ("QDRANT", "INGEST", "AGENT")
QDRANT_VOLUME_KEYS = {"QDRANT_DATA_SIZE": "persistence.size", "QDRANT_SNAPSHOT_SIZE": "snapshotPersistence.size"}
SIZING_ENV_KEYS = (
    *QDRANT_VOLUME_KEYS,
    *(f"{prefix}_{res}_{kind}" for prefix in SIZING_PREFIXES for kind in ("REQUEST", "LIMIT") for res in ("CPU", "MEMORY")),
)
_CPU_QUANTITY = re.compile(r"(?:[0-9]+(?:\.[0-9]{1,3})?|[0-9]+m)")
_BYTE_QUANTITY = re.compile(r"[0-9]+(?:\.[0-9]+)?(?:Ki|Mi|Gi|Ti)")
_BINARY_UNITS = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}


def _quantity(name: str, raw: str, cpu: bool) -> Fraction:
    """A positive CPU or byte quantity as an exact number; the message never echoes the value."""
    if cpu:
        if _CPU_QUANTITY.fullmatch(raw):
            number = Fraction(raw[:-1]) / 1000 if raw.endswith("m") else Fraction(raw)
            if number > 0:
                return number
        raise ValueError(f"{name} must be a positive CPU quantity (whole or decimal cores, or millicores with an m suffix)")
    if _BYTE_QUANTITY.fullmatch(raw):
        number = Fraction(raw[:-2]) * _BINARY_UNITS[raw[-2:]]
        if number > 0:
            return number
    raise ValueError(f"{name} must be a positive quantity with a unit (Ki, Mi, Gi or Ti)")


def sizing_resources(values: Mapping[str, str], prefix: str) -> dict[str, dict[str, str]]:
    """The explicitly selected requests/limits of one workload (`QDRANT`,
    `INGEST` or `AGENT`), validated against each other and the chart default of any side
    left unset. Unset keys are omitted."""
    chosen: dict[str, dict[str, str]] = {"requests": {}, "limits": {}}
    quantities: dict[tuple[str, str], Fraction] = {}
    for section, kind in (("requests", "REQUEST"), ("limits", "LIMIT")):
        for field, res in (("cpu", "CPU"), ("memory", "MEMORY")):
            name = f"{prefix}_{res}_{kind}"
            raw = values.get(name, "")
            if raw != "":
                chosen[section][field] = raw
            quantities[(section, field)] = _quantity(
                name, raw or SIZING_DEFAULTS[prefix][section][field], field == "cpu")
    for field, res in (("cpu", "CPU"), ("memory", "MEMORY")):
        if quantities[("limits", field)] < quantities[("requests", field)]:
            raise ValueError(f"{prefix}_{res}_LIMIT must not be below {prefix}_{res}_REQUEST")
    return {section: fields for section, fields in chosen.items() if fields}


def qdrant_sizing(values: Mapping[str, str]) -> list[str]:
    """`helm key=value` assignments for the Qdrant release, in a fixed order."""
    result = []
    for name, helm_key in QDRANT_VOLUME_KEYS.items():
        raw = values.get(name, "")
        if raw != "":
            _quantity(name, raw, False)
            result.append(f"{helm_key}={raw}")
    for section, fields in sizing_resources(values, "QDRANT").items():
        result.extend(f"resources.{section}.{field}={raw}" for field, raw in fields.items())
    return result


def _chart_resources(values: Mapping[str, str], prefix: str) -> dict[str, dict[str, str]]:
    merged = {section: dict(fields) for section, fields in SIZING_DEFAULTS[prefix].items()}
    for section, fields in sizing_resources(values, prefix).items():
        merged[section].update(fields)
    return merged


def ingest_resources(values: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """The chart's `ingest.resources` with the selected sizes applied over the defaults."""
    return _chart_resources(values, "INGEST")


def agent_resources(values: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """The chart's `resources.agent` (the agent container) with the selected sizes
    applied over the defaults."""
    return _chart_resources(values, "AGENT")


def require_model_tools_allowed(values: Mapping[str, str]) -> None:
    """A model's tools only narrow the site's: naming one the site does not allow is refused here,
    where the agent would leave it out without a word."""
    site = set()
    if parse_strict_bool("TOOL_RESEARCH_ENABLED", values.get("TOOL_RESEARCH_ENABLED", ""), False):
        site = {name.strip() for name in values.get("TOOL_RESEARCH_TOOLS", "").split(",")}
    if parse_strict_bool("ZOS_READ_ENABLED", values.get("ZOS_READ_ENABLED", ""), False):
        site.add("dataset_read")
    unknown = [name for name in (values.get("LLM_TOOLS") or "none").split(",") if name not in {*site, "none"}]
    if unknown:
        raise ValueError(f"tools (LLM_TOOLS) names {', '.join(unknown)}, which this site does not allow: "
                         "TOOL_RESEARCH_TOOLS with TOOL_RESEARCH_ENABLED=true allows a tool, and ZOS_READ_ENABLED "
                         "allows dataset_read. Add it there, or take it out of the model's list")


def require_model_modes_on(values: Mapping[str, str]) -> None:
    """A model's modes only narrow the site's, as its tools do."""
    for mode, key, default in (("research", RESEARCH_MODE_KEY, False), ("coding", CODING_MODE_KEY, True)):
        if mode in values.get("LLM_MODES", "").split(",") and not parse_strict_bool(key, values.get(key, ""), default):
            raise ValueError(f"modes (LLM_MODES) names {mode}, which this site has off ({key}): switch it on "
                             "there, or take it out of the model's list")


def require_plain_address(name: str, value: str) -> None:
    """A model's address stands in plain text in the rendered manifests, so it may not carry a sign-in."""
    if not value.startswith(("http://", "https://")):
        raise ValueError(f"{name} must begin with http:// or https://")
    if "@" in re.split(r"[/?#]", value.split("//", 1)[1], maxsplit=1)[0]:
        raise ValueError(f"{name} must not hold a user name or a password; store gateway keys in the cluster "
                         "Secret named by GATEWAY_API_KEY_SECRET")


def validate_model_config(values: Mapping[str, str]) -> None:
    require_model_tools_allowed(values)
    require_model_modes_on(values)
    reasoning_overrides(values)
    request_overrides(values)
    ingest_overrides(values)
    embedding_overrides(values)
    for name in MODEL_CONFIG_KEYS:
        if name.endswith("BASE_URL") and values.get(name):
            require_plain_address(name, values[name])
    for name in ("EMBED_MODEL", "EMBED_BASE_URL"):
        if not values.get(name):
            raise ValueError(f"{name} is required for deploy/ingest (see airgap.env.example)")
    if values.get("LLM_MODEL_REASONING") and not values.get("LLM_BASE_URL"):
        raise ValueError("LLM_BASE_URL is required when LLM_MODEL_REASONING is set")
    if parse_strict_bool("CONTEXTUAL_EMBED_ENABLED", values.get("CONTEXTUAL_EMBED_ENABLED", ""), False):
        for name in ("CONTEXT_LLM_BASE_URL", "CONTEXT_LLM_MODEL"):
            if not values.get(name):
                raise ValueError(f"{name} is required when CONTEXTUAL_EMBED_ENABLED is set")


def other_model_values(values: Mapping[str, str]) -> list[tuple[str, dict[str, str]]]:
    """Each model after the first served one, a disabled one too (common.sh resolved the models file), with the operator's
    keys as they stand for it: the site's, and of the model keys only the ones this model sets."""
    document = json.loads(values.get(tunables.MODELS_ENV) or '{"keys": [], "models": []}')
    shared = {key: value for key, value in values.items() if key not in document["keys"]}
    return [(model["id"], {**shared, **model["settings"]})
            for model in (*document["models"][1:], *document.get("disabled", ()))]


def unreached_models(values: Mapping[str, str]) -> str | None:
    """The served models of the models file that no answer level uses, None without one."""
    names = json.loads(values.get(tunables.MODELS_ENV) or "{}").get("unreached")
    if not names:
        return None
    return (f"no answer level uses {', '.join(names)}, so nobody can reach it from the model picker. Name it under "
            "levels in the models file, or give it enabled: false" if len(names) == 1 else
            f"no answer level uses {', '.join(names)}, so nobody can reach them from the model picker. Name them under "
            "levels in the models file, or give them enabled: false")


def require_every_model_starts(values: Mapping[str, str]) -> None:
    """The rules between keys, for every model after the first served one, whose checks are the
    ordinary ones; a disabled model's too, so that it can be enabled as it stands, but for a window without
    room (disabled_window_warnings). The agent would refuse to start on any of them.
    `values` must hold the site's own switches: call it at validate and for the deploy render only."""
    disabled = _disabled_models(values)
    for name, own in other_model_values(values):
        try:
            tunables.overrides(own)
            validate_model_config(own)
            require_research_mode_starts(own)
            require_one_text_around_hits(own)
            require_plan_effort_sent(own)
            require_chat_compact_fits(own)
            if name not in disabled:
                require_answer_window(own)
            require_splunk_templates_fit(own)
            limits_file.require_limits_fit(own)
        except ValueError as exc:
            raise ValueError(f"models.{name}: {exc}") from None


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    try:
        if args == ["--retired-keys"]:
            require_no_retired_keys(os.environ)
            # Every stage makes this call first, so a site tunable named on the task
            # command line is refused here too, before the stage does anything.
            tunables.refuse_task_variables(os.environ.get(tunables.TASK_VARIABLES_ENV, ""))
            return 0
        if args == ["--qdrant-sizing"]:
            require_no_retired_keys(os.environ)
            print("\n".join(qdrant_sizing(os.environ)))
            return 0
        validate_operator_booleans(os.environ)
        network_policy(os.environ)
        feedback_config(os.environ)
        openwebui_config(os.environ)
        team_tools_config(os.environ)
        zos_read_config(os.environ)
        group_statement(os.environ)
        tool_research_config(os.environ)
        site_eval_config(os.environ)
        # Site tunables (tunables.py): each set key against its own range.
        tunables.overrides(os.environ)
        # Cross-process bridge/agent byte-cap and timeout pairing (ADR-0012 D6),
        # after tunables so ZOWE_MCP_TIMEOUT_S keeps its own range refusal first.
        require_zos_bridge_agent_bounds(os.environ)
        validate_model_config(os.environ)
        # After the owners of the keys it reads, so each keeps its own refusal.
        require_research_mode_starts(os.environ)
        require_one_text_around_hits(os.environ)
        require_plan_effort_sent(os.environ)
        require_callers_keys_encrypted(os.environ)
        require_chat_compact_fits(os.environ)
        require_answer_window(os.environ)
        require_splunk_templates_fit(os.environ)
        # The rules of limits.yaml between its limits and the keys above.
        limits_file.require_limits_fit(os.environ)
        require_every_model_starts(os.environ)
        qdrant_sizing(os.environ)
        ingest_resources(os.environ)
        agent_resources(os.environ)
        if (said := smf_not_offered(os.environ)) is not None:
            print(f"    Notice: {said}")
        if (said := unreached_models(os.environ)) is not None:
            print(f"    Notice: {said}")
        for said in answer_window_notices(os.environ):
            print(f"    Notice: {said}")
        for said in selection_notices(os.environ):
            print(f"    Notice: {said}")
        for said in disabled_window_warnings(os.environ):
            print(f"    WARNING: {said}")
        if (said := splunk_templates_size(os.environ)) is not None:
            print(f"    Notice: {said}")
        if (said := splunk_explore_size(os.environ)) is not None:
            print(f"    Notice: {said}")
        for said in dict.fromkeys(said for own in (os.environ, *(values for _, values in other_model_values(os.environ)))
                                  for said in limits_file.notices(own)):
            print(f"    Notice: {said}")
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
