"""The checks of the operator's keys, for the air-gap launchers.

Each rule is a small function that yields the text of what it refuses (key_values.rule); each *_config gives
an area's chart values once its rules hold. validate.sh (this module's main), airgap:config check
(config_tool.py) and map_values.py share them. How one key is read is its row's (key_table.py, key_forms.py).
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit

try:
    from scripts.airgap import (
        key_forms,
        key_values,
        limits_file,
        models_file,
        presets,
        systems_file,
        tunables,
    )
    from scripts.airgap.key_table import OPERATOR_KEYS, OPERATOR_KEYS_BY_NAME
    from scripts.airgap.key_values import (
        Check,
        Keys,
        block,
        names_at,
        own,
        own_at,
        refusals,
        require,
        rule,
    )
except ModuleNotFoundError:
    # Run as a file (python3 -I): the sibling, searched after the standard library.
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import key_forms  # type: ignore[no-redef]
    import key_values  # type: ignore[no-redef]
    import limits_file  # type: ignore[no-redef]
    import models_file  # type: ignore[no-redef]
    import presets  # type: ignore[no-redef]
    import systems_file  # type: ignore[no-redef]
    import tunables  # type: ignore[no-redef]
    from key_table import OPERATOR_KEYS, OPERATOR_KEYS_BY_NAME  # type: ignore[no-redef]
    from key_values import (  # type: ignore[no-redef]
        Check,
        Keys,
        block,
        names_at,
        own,
        own_at,
        refusals,
        require,
        rule,
    )

tool_names = tunables.tool_names


def _ranges(kind: str, *places: str) -> dict[str, tuple[str, Any, Any]]:
    """The numbers at these places of the chart: each key's field and its lowest and highest value."""
    return {row.name: ((row.helm_path or "").rpartition(".")[2], row.min_value, row.max_value)
            for row in key_values.rows_at(*places) if row.key_type == kind}


def _default(key: str) -> Any:
    return OPERATOR_KEYS_BY_NAME[key].default


# What the rows say, by the names under which the tests hold it against the agent and the chart.
REASONING_INTEGER_FIELDS = _ranges("int", "models.reasoning.")
INGEST_INTEGER_FIELDS = _ranges("int", "ingest.embed", "ingest.qdrantIngest")
INGEST_SECONDS_FIELDS = _ranges("float", "ingest.embed")
EMBEDDING_INTEGER_FIELDS = _ranges("int", "models.embedding.max")
REQUEST_INTEGER_FIELDS = _ranges("int", "request")
SITE_EVAL_INTEGER_FIELDS, SITE_EVAL_SECONDS_FIELDS = _ranges("int", "siteEval."), _ranges("float", "siteEval.")
REASONING_EFFORTS = key_forms.REASONING_EFFORTS
REASONING_EFFORT_DEFAULTS = {key: _default(key) for key in (
    "LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX", "LLM_REASONING_EFFORTS")}
EXTRA_BODY_MAX_CHARS, EXTRA_BODY_PROTECTED_KEYS = key_forms.EXTRA_BODY_MAX_CHARS, key_forms.EXTRA_BODY_PROTECTED_KEYS
EXTRA_BODY_OWNED_KEYS = key_forms.EXTRA_BODY_OWNED_KEYS
EFFORT_TRANSPORTS = OPERATOR_KEYS_BY_NAME["LLM_EFFORT_TRANSPORT"].allowed_values
TOKEN_COUNT_SOURCES = OPERATOR_KEYS_BY_NAME["LLM_TOKEN_COUNT_SOURCE"].allowed_values
ROUTE_TIMEOUT_SECONDS, REQUEST_DEADLINE_DEFAULT_S = _default("ROUTE_TIMEOUT_S"), _default("REQUEST_DEADLINE_S")
REQUEST_BODY_DEFAULTS = {"requestMaxBodyBytes": _default("REQUEST_MAX_BODY_BYTES"),
                         "requestBodyBudgetBytes": _default("REQUEST_BODY_BUDGET_BYTES")}
# ADR-0017 D6's interim rule: a tool-research turn's operation deadline (its own deadline when
# set, else the request deadline) stays below 300 s until the paced slow-model check over the
# whole path; a raised route timeout alone does not lift it. LONG_ANSWER_CHECK_PASSED=true
# (the operator's record of the check, tunables.long_answers_allowed) lifts it, and the route timeout's bound is then the
# deadline's (decided 2026-12-10).
OPERATION_DEADLINE_INTERIM_S = 300

# The keys of one served model and of what every request to it needs.
MODEL_CONFIG_KEYS = ("GATEWAY_BASE_URL", "EMBED_BASE_URL", "EMBED_MODEL", "RERANK_BASE_URL", "ROUTE_TIMEOUT_S", *names_at(
    "models.reasoning.", "models.embedding.max", "request", "ingest.embed", "ingest.qdrantIngest", "ingest.context"))
# The switches of the chart that take only a boolean's spelling.
OPERATOR_BOOL_KEYS = tuple(row.name for row in OPERATOR_KEYS if row.key_type == "bool" and row.helm_path and not row.form)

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
        "set SPLUNK_TOOL_GROUPS and GITLAB_TOOL_GROUPS to group names, not ids, and remove it",
    ),
    (
        "ARGOCD_PROJECT",
        "02afbb7",
        ("remove it: every deploy goes through Helm now; if Argo CD deployed this namespace, first go back to Helm "
         "with the release that did (argo-cd in its own docs/deploy.md)"),
    ),
    (
        "TEAM_MODEL_EGRESS_CIDRS",
        "5bdb9d9",
        ("remove it; Open WebUI has no Team model any more: the docs model reads Splunk and GitLab with the tools in "
         "TOOL_RESEARCH_TOOLS, for the groups in SPLUNK_TOOL_GROUPS and GITLAB_TOOL_GROUPS (docs/deploy.md#one-agent). "
         "Open WebUI no longer trusts the bundle in GATEWAY_CA_CONFIGMAP either: if the CA of your identity provider "
         "was only there, name it in OPENWEBUI_IDP_CA_FILE, or nobody can sign in"),
    ),
    ("TEAM_MODEL_EGRESS_PORT", "5bdb9d9", "remove it with TEAM_MODEL_EGRESS_CIDRS"),
    (
        "SPLUNK_GATEWAY_AUTH_MODE",
        "65a8628",
        ("remove it; the agent is the gateway's one caller, with the Secret that TOOL_RESEARCH_SPLUNK_SECRET names "
         "(docs/deploy.md#one-agent)"),
    ),
    ("SPLUNK_GATEWAY_IDP_EGRESS_CIDRS", "65a8628", "remove it; the gateway verifies no user's token and never calls the IdP"),
    ("SPLUNK_GATEWAY_IDP_EGRESS_PORT", "65a8628", "remove it with SPLUNK_GATEWAY_IDP_EGRESS_CIDRS"),
    (
        "GITLAB_GATEWAY_AUTH_MODE",
        "65a8628",
        ("remove it; the agent is the gateway's one caller, with the Secret that TOOL_RESEARCH_GITLAB_SECRET names "
         "(docs/deploy.md#one-agent)"),
    ),
    ("GITLAB_GATEWAY_IDP_EGRESS_CIDRS", "65a8628", "remove it; the gateway verifies no user's token and never calls the IdP"),
    ("GITLAB_GATEWAY_IDP_EGRESS_PORT", "65a8628", "remove it with GITLAB_GATEWAY_IDP_EGRESS_CIDRS"),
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


# --- sizes: quota-bound sites fit the release with these keys (free-form overlays stay CI-only) ---

# The Qdrant chart's own values, which `--qdrant-sizing` prints in this order.
QDRANT_PATHS = {
    "QDRANT_DATA_SIZE": "persistence.size", "QDRANT_SNAPSHOT_SIZE": "snapshotPersistence.size",
    "QDRANT_CPU_REQUEST": "resources.requests.cpu", "QDRANT_MEMORY_REQUEST": "resources.requests.memory",
    "QDRANT_CPU_LIMIT": "resources.limits.cpu", "QDRANT_MEMORY_LIMIT": "resources.limits.memory",
}


def sized(prefix: str) -> Check:
    """The check of one workload's sizes: each is a quantity, and no limit is below its request, given or default."""
    pairs = [(f"{prefix}_{resource}_LIMIT", f"{prefix}_{resource}_REQUEST") for resource in ("CPU", "MEMORY")]

    @rule
    def check(keys: Keys) -> Iterator[str]:
        yield from refusals(keys.raw, own(*(name for pair in pairs for name in pair)))
        for limit, request in pairs:
            if len([*keys.readable(limit, request)]) == 2 and (
                    key_forms.quantity(keys[limit]) < key_forms.quantity(keys[request])):
                yield f"{limit} must not be below {request}"

    return check


def _chart_resources(values: Mapping[str, str], prefix: str) -> dict[str, dict[str, str]]:
    require(values, sized(prefix))
    keys = Keys(values)
    return {section: {field: keys[f"{prefix}_{field.upper()}_{kind}"] for field in ("cpu", "memory")}
            for section, kind in (("requests", "REQUEST"), ("limits", "LIMIT"))}


SIZING_DEFAULTS = {prefix: _chart_resources({}, prefix) for prefix in (
    "QDRANT", "INGEST", "AGENT", "SPLUNK_GATEWAY", "GITLAB_GATEWAY", "ZOS_BRIDGE", "DECOMPILER")}


def qdrant_sizing(values: Mapping[str, str]) -> list[str]:
    """`helm key=value` assignments for the Qdrant release, in a fixed order."""
    require(values, own("QDRANT_DATA_SIZE", "QDRANT_SNAPSHOT_SIZE"), sized("QDRANT"))
    return [f"{path}={values[name]}" for name, path in QDRANT_PATHS.items() if values.get(name)]


# --- the agent's callers, the feedback store (ADR-0005) and Open WebUI (ADR-0007) ---


@rule
def _allow_list_has_a_policy(keys: Keys) -> Iterator[str]:
    if keys["AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES"] and not keys["AGENT_NETWORK_POLICY"]:
        yield ("AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES requires AGENT_NETWORK_POLICY to be enabled: "
               "refusing an allow-list for a policy that is not rendered")


@rule
def _store_has_its_secret(keys: Keys) -> Iterator[str]:
    if keys["FEEDBACK_ENABLED"] and not keys["FEEDBACK_SECRET"]:
        yield "FEEDBACK_SECRET is required when FEEDBACK_ENABLED=true (operator-created Secret with data key service-token)"


@rule
def _store_is_closed(keys: Keys) -> Iterator[str]:
    if keys["FEEDBACK_ENABLED"] and not keys["AGENT_NETWORK_POLICY"]:
        yield ("FEEDBACK_ENABLED=true requires AGENT_NETWORK_POLICY to be enabled: the feedback store's agent-only ingress "
               "limit is the NetworkPolicy; refusing to expose it on a bearer token alone")


@rule
def _store_is_on(keys: Keys) -> Iterator[str]:
    """What only the store keeps: the agent does not start with it, nor the chart render it, while the store is off."""
    said = dict.fromkeys(("FEEDBACK_LIVE_AND_FAILED_ENABLED", "FEEDBACK_REPLAY_ENABLED"), "needs FEEDBACK_ENABLED=true")
    said["OPENWEBUI_RATINGS_ENABLED"] = ("requires FEEDBACK_ENABLED=true: Open WebUI ratings are stored only by the agent's "
                                         "feedback store (ADR-0005)")
    for name in keys.readable(*said):
        if keys[name] and not keys["FEEDBACK_ENABLED"]:
            yield f"{name}=true {said[name]}"


@rule
def _openwebui_is_whole(keys: Keys) -> Iterator[str]:
    """At least one CIDR: a network policy names the way to the IdP by its addresses, never by its name."""
    missing = keys.missing(
        "OPENWEBUI_SECRET", "OPENWEBUI_HOST", "OPENWEBUI_OIDC_PROVIDER_URL", "OPENWEBUI_OIDC_CLIENT_ID",
        "OPENWEBUI_OIDC_ALLOWED_ROLES", "OPENWEBUI_OIDC_ADMIN_ROLES", "OPENWEBUI_IDP_EGRESS_CIDRS")
    if keys["OPENWEBUI_ENABLED"] and missing:
        yield (f"Open WebUI is enabled by default (ADR-0008) but required inputs are missing: {', '.join(missing)}. "
               "Set them, or opt out with OPENWEBUI_ENABLED=false")


@rule
def _references_have_numbers(keys: Keys) -> Iterator[str]:
    """For every served model: its key decides whether an earlier answer enters its prompt without numbers."""
    name = "ANSWER_EXCERPT_NUMBERS_ENABLED"
    if not keys["OPENWEBUI_ENABLED"] or not keys["OPENWEBUI_REFERENCES_ENABLED"]:
        return
    models = models_of(keys.raw)["models"]
    without = [model["id"] for model in models if model["settings"].get(name) != "true"]
    if without or not (models or keys[name]):
        fix = f"evidence.excerpt_numbers: true for {', '.join(without)} in the models file" if without else f"{name}=true"
        yield (f"OPENWEBUI_REFERENCES_ENABLED=true needs {name}=true: without it the small numbers of earlier answers reach "
               f"the model, which can copy one that names another excerpt now. Set {fix}, or keep OPENWEBUI_REFERENCES_ENABLED=false")


OPENWEBUI_CHECKS = (own_at("openwebui."), _openwebui_is_whole, _references_have_numbers)
ACCESS_CHECKS = (own_at("networkPolicy.", "feedback."), _allow_list_has_a_policy, _store_has_its_secret,
                 _store_is_closed, _store_is_on, *OPENWEBUI_CHECKS)


def openwebui_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `openwebui` values, or None while Open WebUI is off. The IdP's certificates are the mapper's."""
    require(values, _store_is_on, *OPENWEBUI_CHECKS)
    return block(values, "openwebui.", without=("openwebui.oidc.caBundle",)).get("openwebui")


@rule
def _site_eval_admitted(keys: Keys) -> Iterator[str]:
    """The night's own agent process admits REQUEST_MAX_CONCURRENT requests (0: any number); wider batches would
    be refused, each refusal a failed call. Known here only when both keys are set; the night refuses the same
    plan with a record."""
    if keys.given("REQUEST_MAX_CONCURRENT") and keys.given("SITE_EVAL_CONCURRENCY") and (
            0 < keys["REQUEST_MAX_CONCURRENT"] < keys["SITE_EVAL_CONCURRENCY"]):
        yield "SITE_EVAL_CONCURRENCY must not exceed REQUEST_MAX_CONCURRENT when that is set"


def site_eval_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The scheduled site evaluation, default off: the keys the operator set, or None while none is, so an unset
    key renders nothing. A set key is checked whatever the switch says; SITE_EVAL_ARMS passes through as typed,
    because the arms check runs in preflight, before any render."""
    require(values, own(*names_at("siteEval.")), _site_eval_admitted)
    return block(values, "siteEval.").get("siteEval")


# --- the gateways between the agent and Splunk or GitLab (ADR-0015, ADR-0014) ---
# The chart mounts a gateway's configuration and CA at fixed paths, which the configuration must name. The checks
# that a gateway makes when it starts are repeated here, so that a refusal stops before any cluster change, not
# as a crash-looping pod. No text shows a value.
SPLUNK_GATEWAY_CA_PATH = "/etc/mainframe-rag/splunk-gateway/ca-bundle.crt"
GITLAB_GATEWAY_CA_PATH = "/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt"
# The gateways' own defaults, which the bastion cannot import: SplunkBackend.timeout_s, GitLabBackend.max_job_log_read_s
# and the tool_timeout_s of each one's limits (rosetta.gateways).
SPLUNK_BACKEND_TIMEOUT_DEFAULT, SPLUNK_TOOL_TIMEOUT_DEFAULT = 50, 60
GITLAB_JOB_LOG_READ_DEFAULT, GITLAB_TOOL_TIMEOUT_DEFAULT = 20, 30


class _Gateway(NamedTuple):
    """What differs between the gateways beside their names: how a text names it, the tools that read through it, what they
    do and its ADR; the key of the addresses that one reads from, its tools, its CA, and the seconds of its backend that must
    end before a tool call does, with the bound they have besides."""

    title: str
    reads: str
    does: str
    adr: str
    egress: str
    tools: tuple[str, ...]
    ca_path: str
    field: str
    seconds: int
    bound: str
    within: Callable[[float], bool]
    tool_timeout_s: int


GATEWAYS = {
    "SPLUNK": _Gateway("Splunk", "tool reads", "search Splunk", "ADR-0015",
                       "SPLUNK_EGRESS_CIDRS", ("splunk_search",), SPLUNK_GATEWAY_CA_PATH, "timeout_s",
                       SPLUNK_BACKEND_TIMEOUT_DEFAULT, "below 60", lambda s: s < 60, SPLUNK_TOOL_TIMEOUT_DEFAULT),
    "GITLAB": _Gateway("GitLab", "tools read", "read GitLab", "ADR-0014",
                       "GITLAB_GATEWAY_EGRESS_CIDRS", tuple(tool_names.of("gitlab")), GITLAB_GATEWAY_CA_PATH, "max_job_log_read_s",
                       GITLAB_JOB_LOG_READ_DEFAULT, "at most 120", lambda s: s <= 120, GITLAB_TOOL_TIMEOUT_DEFAULT),
}


def _positive_number(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _gateway_file(name: str, text: str) -> Iterator[str]:
    """What the site's configuration must say for the chart to run this gateway."""
    key, gateway = f"{name}_GATEWAY_CONFIG_FILE", GATEWAYS[name]
    try:
        doc = json.loads(text, object_pairs_hook=key_forms.unique_json_object, parse_constant=key_forms.reject_json_constant)
    except (ValueError, RecursionError):
        doc = None
    if not isinstance(doc, dict):
        yield f"{key} must hold one JSON object with unique, nonempty keys"
        return
    if doc.get("gateway") != name.lower():
        yield f'{key} must set "gateway" to "{name.lower()}"'
    backend = doc["backend"] if isinstance(doc.get("backend"), dict) else {}
    if backend.get("ca_file") != gateway.ca_path:
        yield f"{key} backend.ca_file must be {gateway.ca_path} (where the chart mounts {name}_GATEWAY_CA_FILE)"
    limits = {} if doc.get("limits") is None else doc["limits"]
    if not isinstance(limits, dict):
        yield f"{key} limits must be an object"
        limits = {}
    tool_timeout, seconds = limits.get("tool_timeout_s", gateway.tool_timeout_s), backend.get(gateway.field, gateway.seconds)
    if not _positive_number(tool_timeout):
        yield f"{key} limits.tool_timeout_s must be a positive number"
    elif not _positive_number(seconds) or not gateway.within(seconds) or not seconds < tool_timeout:
        yield (f"{key} backend.{gateway.field} must be above 0, {gateway.bound} and below limits.tool_timeout_s "
               f"(defaults {gateway.seconds} and {gateway.tool_timeout_s})")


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


def _splunk_backend(keys: Keys):  # type: ignore[no-untyped-def]
    """The site's file as the gateway loads it when it starts, or the gateway's refusal with the name
    of the template it is about. Not checked here: what only the running gateway sees, the Splunk
    server and the definitions of the macros."""
    key, rules = "SPLUNK_GATEWAY_CONFIG_FILE", _splunk_file()
    text = keys[key]
    if len(text.encode("utf-8")) > SPLUNK_CONFIG_MAX_BYTES:
        raise ValueError(f"{key} is larger than {SPLUNK_CONFIG_MAX_BYTES} bytes, more than the "
                         "cluster keeps in one ConfigMap: use fewer templates, or shorter searches and value lists")
    if faults := list(_gateway_file("SPLUNK", text)):
        raise tunables.Refusals(faults)
    doc = json.loads(text)
    try:
        return rules.backend_from_document(doc, rules.agent_templates_max(keys.raw))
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


# The Secret both pods read the group statement's key from (docs/agent.md#user-groups): one fixed
# name, so it is no operator key.
GROUP_STATEMENT_SECRET = "rag-group-statement"
# What decides by the user's groups: a key here that is neither empty nor `false` needs the statement.
# common.sh GROUP_STATEMENT_USERS is the same list.
GROUP_STATEMENT_USERS = ("ZOS_READ_ENABLED", "SPLUNK_GATEWAY_ENABLED", "GITLAB_GATEWAY_ENABLED", "DEPARTMENT_KEY_GROUPS",
                         "SITE_TOOL_AUTHOR_GROUPS", "MANUAL_ACCESS_FILE")


def group_statement(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `groupStatement` values while a key of GROUP_STATEMENT_USERS is set: without the
    signed statement of a user's groups the agent permits nobody."""
    needed = any(values.get(key, "") not in ("", "false") for key in GROUP_STATEMENT_USERS)
    if not needed or not Keys(values)["OPENWEBUI_ENABLED"]:
        return None
    if any(value == GROUP_STATEMENT_SECRET for key, value in values.items() if key.endswith("_SECRET")):
        raise ValueError(f"no *_SECRET key may name {GROUP_STATEMENT_SECRET}: the group statement's key has its own "
                         "Secret, rotation and readers")
    return {"secretName": GROUP_STATEMENT_SECRET}


def _groups_are_named(keys: Keys, switch: str, key: str) -> Iterator[str]:
    """Who may use the live source that `switch` turns on (docs/agent.md#tool-groups): `key` alone states it for the
    agent, which asks for the user's groups on every request. Sign-in may be wider, but an Open WebUI admin can install code in that pod. The chart repeats both rules (rosetta.toolGroups)."""
    if not keys.given(key):
        yield (f"{switch}=true refused without {key}: a live source is permitted only to the Open WebUI groups the operator "
               f"names, and to nobody by default. Set {key} to those groups, or keep {switch}=false (docs/deploy.md#tool-groups)")
    elif not {role for role in keys["OPENWEBUI_OIDC_ADMIN_ROLES"].split(",") if role} <= set(keys[key].split(",")):
        yield (f"{switch}=true refused: every role in OPENWEBUI_OIDC_ADMIN_ROLES must be listed in {key}, because an Open WebUI "
               "admin can install code in that pod and reach the source whatever is granted; names are not shown. List the "
               f"admin role, or keep {switch}=false (docs/deploy.md#tool-groups)")


def _gateway_has_groups(keys: Keys, name: str) -> Iterator[str]:
    return _groups_are_named(keys, f"{name}_GATEWAY_ENABLED", f"{name}_TOOL_GROUPS")


def _gateway_has_openwebui(keys: Keys, name: str) -> Iterator[str]:
    if not keys["OPENWEBUI_ENABLED"]:
        yield (f"{name}_GATEWAY_ENABLED=true requires OPENWEBUI_ENABLED=true: team tools are reached only through "
               "Open WebUI")


def _agent_calls(keys: Keys, *tools: str) -> bool:
    """Whether tool research lists one of `tools`: the agent is then a caller of their gateway."""
    return any(tool in keys["TOOL_RESEARCH_TOOLS"] for tool in tools)


def _gateway_has_its_caller(keys: Keys, name: str) -> Iterator[str]:
    """No tool that reads through it: nobody could use it, as after an upgrade from a release whose Team model did."""
    if not _agent_calls(keys, *GATEWAYS[name].tools):
        yield (f"{name}_GATEWAY_ENABLED=true without {tool_names.listed(GATEWAYS[name].tools, 'or')} in TOOL_RESEARCH_TOOLS: the "
               f"agent is the gateway's one caller. List one, or keep {name}_GATEWAY_ENABLED=false (docs/deploy.md#one-agent)")


def _gateway_is_whole(keys: Keys, name: str) -> Iterator[str]:
    missing = keys.missing(f"{name}_GATEWAY_SECRET", f"{name}_GATEWAY_CONFIG_FILE", f"{name}_GATEWAY_CA_FILE",
                           GATEWAYS[name].egress, "LLM_MODEL_REASONING")
    if missing:
        yield (f"{name}_GATEWAY_ENABLED=true but required inputs are missing: {', '.join(missing)}. "
               f"Set them, or keep {name}_GATEWAY_ENABLED=false")


def _gateway_starts(keys: Keys, name: str) -> Iterable[str]:
    """With the site's configuration."""
    text = keys[f"{name}_GATEWAY_CONFIG_FILE"]
    if text and name == "SPLUNK":
        _splunk_backend(keys)
        return ()
    return _gateway_file(name, text) if text else ()


def _while_on(switch: str, texts: Callable[..., Iterable[str]], *of: str) -> Check:
    return rule(lambda keys: texts(keys, *of) if keys[switch] else ())


TEAM_CHECKS = (own_at("teamTools."), *(sized(f"{name}_GATEWAY") for name in GATEWAYS), *(
    _while_on(f"{name}_GATEWAY_ENABLED", texts, name) for name in GATEWAYS for texts in (
        _gateway_has_openwebui, _gateway_has_groups, _gateway_has_its_caller, _gateway_is_whole, _gateway_starts)))


def team_tools_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `teamTools` values, or None while every gateway is off."""
    require(values, *TEAM_CHECKS)
    return block(values, "teamTools.").get("teamTools")


def gateway_keys_not_read(values: Mapping[str, str]) -> Iterator[str]:
    """What validate says of a gateway's file that still holds what an earlier release read for a second caller."""
    keys = Keys(values)
    for name in GATEWAYS:
        if not keys[f"{name}_GATEWAY_ENABLED"]:
            continue
        _splunk_file()
        import config_file  # loaded with the gateway's rules just now

        if unread := config_file.unread_keys(json.loads(keys[f"{name}_GATEWAY_CONFIG_FILE"])):
            yield (f"{name}_GATEWAY_CONFIG_FILE holds {', '.join(unread)}, which the gateway does not read: who may use it is "
                   f"{name}_TOOL_GROUPS alone. The release before reads them: remove them when you no longer need the way back")


# --- reads from z/OS (ADR-0012 D3 (b)(c), D5 and D7, repeated by the chart) ---
# No text shows a role, a data set, an address or a path.
ZOS_DEFAULT_TOOLS, ZOS_APPROVED_TOOLS, ZOS_LISTING_TOOLS = (
    key_forms.ZOS_DEFAULT_TOOLS, key_forms.ZOS_APPROVED_TOOLS, key_forms.ZOS_LISTING_TOOLS)
ZOS_ADMITTED = key_forms.ZOS_ADMITTED
zos_dataset_allowlist, zos_library_allowlist, zos_jes_prefixes = key_forms.data_sets, key_forms.libraries, key_forms.job_prefixes
# Cross-process bridge/agent defaults (rosetta.config.Settings and rosetta.mcp.bridge.FTPConfig;
# the bastion cannot import them; tests/test_cross_process_contracts.py pins both sides).
ZOS_BRIDGE_MAX_BYTES_DEFAULT = 262144
ZOS_BRIDGE_SPOOL_STREAM_MAX_S_DEFAULT = 8.0
ZOS_AGENT_TIMEOUT_DEFAULT_S = 15.0
_ZOS_UNWIRED_BOUND_KEYS = ("ZOWE_MCP_MAX_BYTES", "MCP_FTP_MAX_BYTES", "MCP_FTP_SPOOL_STREAM_MAX_S")


def zos_name_form(key: str, raw: str, *, member: bool) -> str:
    """A wire name form; empty when unset, so that the bridge keeps its default."""
    form: str = key_forms.READERS["member form" if member else "data set form"](key, raw)
    return form


def _security_product_decides(keys: Keys) -> list[str]:
    """The kinds of name that are left to the site's security product."""
    kinds = {"datasets": "ZOS_READ_DATASET_ALLOWLIST", "jobs": "ZOS_READ_JES_JOBNAME_PREFIXES"}
    return [kind for kind, key in kinds.items() if keys.raw.get(key, "").strip() == key_forms.SECURITY_PRODUCT]


@rule
def _one_of_both_decides(keys: Keys) -> Iterator[str]:
    for key, other in (("ZOS_READ_DATASET_ALLOWLIST", "ZOS_READ_LIBRARY_ALLOWLIST"),
                       ("ZOS_READ_JES_JOBNAME_PREFIXES", "ZOS_READ_JES_OWNER_PREFIXES")):
        if keys.raw.get(key, "").strip() == key_forms.SECURITY_PRODUCT and keys.given(other):
            yield (f"{key}={key_forms.SECURITY_PRODUCT} needs an empty {other}: either the security product "
                   "alone decides, or a list narrows what it permits")


def _zos_callers_are_ours(keys: Keys) -> Iterator[str]:
    """Guard (c): no Route reaches the agent (ADR-0018), and no other namespace may."""
    guard = ("z/OS reads are limited to signed-in team members (ADR-0012 D3 guard (c)); change it, "
             "or keep ZOS_READ_ENABLED=false")
    if not keys["AGENT_NETWORK_POLICY"]:
        yield f"ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY=false: {guard}"
    if keys["AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES"]:
        yield f"ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES set: {guard}"


def _zos_users_are_known(keys: Keys) -> Iterator[str]:
    """Guard (b): the groups that may read are named, and the docs Pipe tags each call. Without Open WebUI: a dry run."""
    if keys["OPENWEBUI_ENABLED"]:
        yield from _groups_are_named(keys, "ZOS_READ_ENABLED", "ZOS_TOOL_GROUPS")
    elif not keys["ZOS_READ_DRY_RUN"]:
        yield ("ZOS_READ_ENABLED=true with OPENWEBUI_ENABLED=false is accepted only with ZOS_READ_DRY_RUN=true: live reads "
               "need the docs Pipe's sign-in role list and audit tag (ADR-0012 D3). Set ZOS_READ_DRY_RUN=true, or turn "
               "Open WebUI on")


def _zos_calls_are_tagged(keys: Keys) -> Iterator[str]:
    if keys["OPENWEBUI_ENABLED"] and not keys["ZOS_READ_AUDIT_SECRET"]:
        yield ("ZOS_READ_ENABLED=true refused without ZOS_READ_AUDIT_SECRET: the docs Pipe tags every agent call with a keyed "
               "audit tag (ADR-0012 D3(d)) and answers nothing without its key. Create the Secret and set it, or keep "
               "ZOS_READ_ENABLED=false")
    elif keys["OPENWEBUI_ENABLED"] and keys["ZOS_READ_AUDIT_SECRET"] == keys["ZOS_READ_SECRET"]:
        yield ("ZOS_READ_AUDIT_SECRET must not be ZOS_READ_SECRET: the Open WebUI pod must not reference the Secret that "
               "holds the z/OS ID")


def _zos_bridge_has_its_token(keys: Keys) -> Iterator[str]:
    if not keys["ZOS_BRIDGE_TOKEN_SECRET"]:
        yield ("ZOS_READ_ENABLED=true refused without ZOS_BRIDGE_TOKEN_SECRET: the bridge admits only callers with its bearer "
               "(ADR-0012 D4). Create the Secret (key bridge-token) and set it, or keep ZOS_READ_ENABLED=false")
    elif keys["ZOS_BRIDGE_TOKEN_SECRET"] in (keys["ZOS_READ_SECRET"], keys["ZOS_READ_AUDIT_SECRET"]):
        yield ("ZOS_BRIDGE_TOKEN_SECRET must differ from ZOS_READ_SECRET and ZOS_READ_AUDIT_SECRET: the bearer has its own "
               "Secret, rotation and readers")


def _zos_pipe_has_its_secret(keys: Keys) -> Iterator[str]:
    """In a dry run too: the agent and Open WebUI both reference it."""
    if not keys["ZOS_READ_PIPE_SECRET"]:
        yield ("ZOS_READ_ENABLED=true refused without ZOS_READ_PIPE_SECRET: the agent reads z/OS only for "
               "requests that carry the docs Pipe's secret (ADR-0012 D3(e), #1400). Create the Secret (key "
               "pipe-secret) and set it, or keep ZOS_READ_ENABLED=false")
    elif keys["ZOS_READ_PIPE_SECRET"] in (keys["ZOS_READ_SECRET"], keys["ZOS_BRIDGE_TOKEN_SECRET"], keys["ZOS_READ_AUDIT_SECRET"]):
        yield ("ZOS_READ_PIPE_SECRET must differ from ZOS_READ_SECRET, ZOS_BRIDGE_TOKEN_SECRET and ZOS_READ_AUDIT_SECRET: the "
               "Pipe secret has its own Secret, rotation and readers")


def _over_zosmf(keys: Keys) -> bool:
    return keys.raw.get("connection") == "zosmf"


def _zos_is_whole(keys: Keys) -> Iterator[str]:
    """Either list of names admits reads; with both empty the text names the first one."""
    missing = keys.missing("ZOS_READ_SECRET")
    lists = keys.missing("ZOS_READ_DATASET_ALLOWLIST", "ZOS_READ_LIBRARY_ALLOWLIST")
    if len(lists) == 2 and "datasets" not in _security_product_decides(keys):
        missing += lists[:1]
    host, wanted = "ZOS_FTP_HOST", ["ZOS_FTP_HOST", "ZOS_FTP_HOST_IP", "ZOS_FTP_PASSIVE_PORTS"]
    if _over_zosmf(keys):
        host, wanted = "zosmf.host", ["zosmf.host_ip", "zosmf.ca_file"]
    elif keys.raw.get("ZOS_FTP_TRANSPORT_MODE") == "ftps":
        wanted.append("ZOS_FTP_CA_FILE")
    # An IPv4 host is its own address.
    missing += [name for name in keys.missing(*wanted) if not (name.lower().endswith("host_ip") and key_forms.is_ipv4(keys.raw.get(host, "")))]
    if missing:
        yield (f"ZOS_READ_ENABLED=true but required inputs are missing: {', '.join(missing)}. "
               "Set them, or keep ZOS_READ_ENABLED=false")


@rule
def _zosmf_is_one_host(keys: Keys) -> Iterator[str]:
    """The connection that an entry does not name may stand in the file, for the day it changes."""
    if key_forms.is_ipv4(keys["zosmf.host"]) and keys["zosmf.host_ip"] not in ("", keys["zosmf.host"]):
        yield "zosmf.host is an IPv4 address that differs from zosmf.host_ip: the bridge reaches one z/OS host"


def _zos_ftp_is_one_host(keys: Keys) -> Iterator[str]:
    if key_forms.is_ipv4(keys["ZOS_FTP_HOST"]) and keys["ZOS_FTP_HOST_IP"] not in ("", keys["ZOS_FTP_HOST"]):
        yield ("ZOS_FTP_HOST is an IPv4 address that differs from ZOS_FTP_HOST_IP: the bridge "
               "reaches one z/OS host")


def _zos_transport_is_pinned(keys: Keys) -> Iterator[str]:
    mode = keys["ZOS_FTP_TRANSPORT_MODE"]
    if not mode and not _over_zosmf(keys):
        key_forms.READERS["transport"]("ZOS_FTP_TRANSPORT_MODE", "unset")
    if mode == "plain" and not keys["ZOS_FTP_PLAIN_ACCEPTED"] and not _over_zosmf(keys):
        yield ("ZOS_FTP_TRANSPORT_MODE=plain requires ZOS_FTP_PLAIN_ACCEPTED=true: the site security "
               "owner's written acceptance of plain FTP (ADR-0012 D5)")


def _zos_certificates(keys: Keys) -> str:
    """Of the connection in use: the bridge sends a password to a server that it has verified, or over accepted plain FTP."""
    if _over_zosmf(keys):
        return str(keys["zosmf.ca_file"])
    path = keys["ZOS_FTP_CA_FILE"] if keys["ZOS_FTP_TRANSPORT_MODE"] == "ftps" else ""
    return str(key_forms.READERS["certificates"]("ZOS_FTP_CA_FILE", path))


def _zos_server_is_verified(keys: Keys) -> Iterable[str]:
    _zos_certificates(keys)
    return ()


def _zos_tools_have_names(keys: Keys) -> Iterator[str]:
    tools, decided = keys["ZOS_READ_ENABLED_TOOLS"], _security_product_decides(keys)
    if set(tools) & set(tool_names.JOB_TOOLS) and "jobs" not in decided and not (
            keys["ZOS_READ_JES_JOBNAME_PREFIXES"] or keys["ZOS_READ_JES_OWNER_PREFIXES"]):
        yield ("ZOS_READ_ENABLED_TOOLS names a JES tool but ZOS_READ_JES_JOBNAME_PREFIXES and "
               "ZOS_READ_JES_OWNER_PREFIXES are both empty: the bridge would deny every job")
    if "member_list" in tools and "datasets" not in decided and not keys["ZOS_READ_LIBRARY_ALLOWLIST"]:
        yield ("ZOS_READ_ENABLED_TOOLS names member_list but ZOS_READ_LIBRARY_ALLOWLIST is empty: "
               "the bridge would deny every listing")
    if not set(tools).isdisjoint(tool_names.FILE_TOOLS) and "datasets" not in decided:
        yield (f"ZOS_READ_ENABLED_TOOLS names {tool_names.listed([name for name in tools if name in tool_names.FILE_TOOLS])}, for which the site's "
               f"security product alone must decide (ZOS_READ_DATASET_ALLOWLIST={key_forms.SECURITY_PRODUCT}): no list names a z/OS UNIX path")


ZOS_CHECKS = (
    own_at("zosRead."), own("zosmf.host", "zosmf.host_ip", "zosmf.port", "zosmf.code_page"), sized("ZOS_BRIDGE"),
    _one_of_both_decides, _zosmf_is_one_host, *(_while_on("ZOS_READ_ENABLED", texts) for texts in (
        _zos_callers_are_ours, _zos_users_are_known, _zos_calls_are_tagged, _zos_bridge_has_its_token, _zos_pipe_has_its_secret,
        _zos_transport_is_pinned, _zos_is_whole, _zos_ftp_is_one_host, _zos_server_is_verified, _zos_tools_have_names)))


def _zos_values(values: Mapping[str, str]) -> dict[str, Any] | None:
    """The `zosRead` values of one z/OS user whose checks hold, None while z/OS reads are off."""
    keys, one = Keys(values), block(values, "zosRead.").get("zosRead")
    if one is None:
        return None
    if decided := _security_product_decides(keys):
        one["securityProductDecides"] = decided
    if _over_zosmf(keys):
        del one["ftp"]
        page = keys["zosmf.code_page"]  # written only when set: unset, z/OSMF's own default holds
        one.update(connection="zosmf", zosmf={
            "host": keys["zosmf.host"], "port": keys["zosmf.port"], "hostIp": keys["zosmf.host_ip"] or keys["zosmf.host"],
            "caBundle": _zos_certificates(keys), **({"codePage": page} if page else {})})
    else:
        one["ftp"].update(hostIp=one["ftp"]["hostIp"] or one["ftp"]["host"], caBundle=_zos_certificates(keys),
                          plainAccepted=one["ftp"]["transportMode"] == "plain")
    return one


def _connector_faults(values: Mapping[str, str], entry: Mapping[str, Any], others: Mapping[str, str], held: Mapping[str, Any]) -> list[str]:
    """What the entry's own rules and those between it and the rest of the site refuse."""

    @rule
    def of_its_own(keys: Keys) -> Iterator[str]:
        for key in ("ZOS_READ_SECRET", "ZOS_BRIDGE_TOKEN_SECRET"):
            if keys.raw[key] in others:
                yield f"{key} is the Secret of {others[keys.raw[key]]}: it must have its own"

    return refusals({**values, **entry["settings"]}, *ZOS_CHECKS, of_its_own,
                    lambda _: _programs(values, systems_file.programs_of(entry), others, held))


def zos_read_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `zosRead` values, or None while z/OS reads are off. With a systems file
    (docs/deploy.md#systems-file) each entry is judged by the rules of a site with one system, and what
    differs between entries is written under `connectors`."""
    entries = systems_file.connectors(values)
    if not entries:
        require(values, *ZOS_CHECKS)
        return _zos_values(values)
    held = systems_file.resolved(values)
    others = {values[key]: key for key in values if key.endswith("_SECRET") and values[key]}
    said: list[str] = []
    heard: set[str] = set()
    for entry in entries:
        faults = _connector_faults(values, entry, others, held)
        # A fault of the site's own keys is said once, for the first connector.
        said += [f"{held['file']}: connectors.{entry['id']}: {systems_file.in_fields(text)}" for text in faults
                 if text not in heard or systems_file.in_fields(text) != text]
        heard.update(faults)
    if said:
        raise tunables.Refusals(said)
    shared: dict[str, object] | None = None
    connectors = []
    for entry in entries:
        own_values = {**values, **entry["settings"]}
        one = _zos_values(own_values)
        if one is None:
            return None
        jobs = {**{key: value for key, value in entry["jobs"].items() if key not in ("enabled", "programs", "dumps")},
                **({"dumps": dumps} if (dumps := systems_file.dumps_of(entry)) else {}),
                **_programs(values, systems_file.programs_of(entry), others, held)} if entry.get("jobs", {}).get("enabled") else None
        connectors.append({"id": entry["id"], "systems": entry["systems"],
                           "groups": own_values[systems_file.GROUPS_KEY].split(","), "hints": entry["hints"],
                           **({"jobs": jobs} if jobs else {}),
                           **{key: one.pop(key) for key in list(one)
                              if key in ("secretName", "bridgeToken", "spoolDds", "programReader", "javaReader", "programMap", "ftp", "connection", "zosmf")}})
        shared = one
    return {**(shared or {}), "defaultSystem": held["default"], "connectors": connectors}


def _programs(
    values: Mapping[str, str], held: Mapping[str, Any] | None, others: Mapping[str, str], file: Mapping[str, Any],
) -> dict[str, object]:
    """The `programs` of a connector's jobs (ADR-0028), with the languages that are described in a file. Its worker calls the
    gateway of LLM_BASE_URL, and the network policy names its addresses and that port."""
    if held is None:
        return {}
    secret, addresses = held["key_secret"], held["gateway_ip"]
    key_forms.READERS["secret-ref"]("jobs.programs.key_secret", secret or "-")  # an empty one is no name either
    if secret in others:
        raise ValueError(f"jobs.programs.key_secret is the Secret of {others[secret]}: it must have its own")
    url = urlsplit(values.get("LLM_BASE_URL", ""))
    host = url.hostname or ""
    if not host:
        raise ValueError("jobs.programs needs LLM_BASE_URL (or GATEWAY_BASE_URL): a model writes the programs")
    if key_forms.is_ipv4(host) and addresses and host not in addresses:
        raise ValueError("jobs.programs.gateway_ip lacks the address in LLM_BASE_URL: the programs' model is called there")
    if not addresses and not key_forms.is_ipv4(host):
        raise ValueError("jobs.programs must set gateway_ip, each IPv4 address behind the host name in LLM_BASE_URL: a network "
                         "policy cannot match a name")
    return {"programs": {**{key: value for key, value in held.items() if key != "enabled"}, "gateway_ip": addresses or [host],
                         "gateway_port": url.port or (443 if url.scheme == "https" else 80),
                         "described": {name: one for name, one in file["described"].items() if name in held["languages"]},
                         "own": [name for name in file["own"] if name in held["languages"]]}}


def goals_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `goals` values, or None where no worker reaches goals (ADR-0029)."""
    secret = systems_file.goals_secret(values)
    if not secret:
        return None
    at = f"{systems_file.resolved(values)['file']}: goals.secret"
    key_forms.READERS["secret-ref"](at, secret)
    if other := next((key for key in values if key.endswith("_SECRET") and values[key] == secret), ""):
        raise ValueError(f"{at} is the Secret of {other}: it must have its own")
    held = systems_file.resolved(values)["goals"]
    served = [model["id"] for model in models_of(values).get("models", ())]
    if held["model"] and held["model"] not in served:
        raise ValueError(f"{systems_file.resolved(values)['file']}: goals.model must be the id of an enabled model of LLM_MODELS_FILE: "
                         f"{', '.join(served) or 'no such file is set'}")
    return {"secretName": secret, **({"keepReads": True} if held["keep_reads"] else {}), **({"model": held["model"]} if held["model"] else {})}


def _decompiler_has_programs(keys: Keys) -> Iterator[str]:
    """C is made of what a connector has read as a load module."""
    entries = systems_file.connectors(keys.raw)
    if not keys["ZOS_READ_ENABLED"]:
        yield "DECOMPILER_ENABLED=true needs ZOS_READ_ENABLED=true: it gets its programs from the z/OS connector"
    elif entries and not any(entry["settings"].get("ZOS_READ_PROGRAM_READER") == "true" for entry in entries):
        yield (f"DECOMPILER_ENABLED=true needs program_reader: true in an enabled entry of {systems_file.resolved(keys.raw)['file']}: "
               "C is made only of a load module that a connector may read")
    elif not entries and not keys["ZOS_READ_PROGRAM_READER"]:
        yield "DECOMPILER_ENABLED=true needs ZOS_READ_PROGRAM_READER=true: C is made only of a load module that the connector may read"


def _decompiler_has_its_token(keys: Keys) -> Iterator[str]:
    """Of its own: the pod reads foreign programs, and what it holds must open nothing else."""
    own_name = keys["DECOMPILER_SECRET"]
    others = {keys.raw[key]: key for key in keys.raw if key.endswith("_SECRET") and key != "DECOMPILER_SECRET" and keys.raw[key]}
    others |= {entry["settings"][key]: key for entry in systems_file.connectors(keys.raw) for key in ("ZOS_READ_SECRET", "ZOS_BRIDGE_TOKEN_SECRET")}
    if not own_name:
        yield ("DECOMPILER_ENABLED=true needs DECOMPILER_SECRET: create a Secret with data key decompiler-token, at least 32 "
               "characters of A-Z a-z 0-9 _ -, and set its name (docs/deploy.md#decompiler)")
    elif own_name in others:
        yield f"DECOMPILER_SECRET is the Secret of {others[own_name]}: it must have its own"


DECOMPILER_CHECKS = (own_at("decompiler."), sized("DECOMPILER"), *(
    _while_on("DECOMPILER_ENABLED", texts) for texts in (_decompiler_has_programs, _decompiler_has_its_token)))


def decompiler_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `decompiler` values, or None while it is off. common.sh has found and checked the profile's file."""
    require(values, *DECOMPILER_CHECKS)
    one: dict[str, Any] | None = block(values, "decompiler.").get("decompiler")
    if one and (path := values.get("AIRGAP_DECOMPILER_PROFILE", "")):
        one["profile"]["content"] = Path(path).read_text(encoding="utf-8")
    return one


def _site_tools_have_reads(keys: Keys) -> Iterator[str]:
    if not (keys["TOOL_RESEARCH_ENABLED"] and keys["TOOL_RESEARCH_TOOLS"]):
        yield ("SITE_TOOLS_ENABLED=true needs TOOL_RESEARCH_ENABLED=true and TOOL_RESEARCH_TOOLS: only tool research calls the "
               "site's own tools, and they are offered only with reads of that list")


def _site_tools_fit(keys: Keys) -> Iterator[str]:
    names = ("SITE_TOOLS_CPU_LIMIT", "SITE_TOOLS_CPU_REQUEST", "SITE_TOOLS_MEMORY_REQUEST")
    yield from refusals(keys.raw, own(*names))
    if len([*keys.readable(*names)]) == len(names):
        limit, request, memory = (key_forms.quantity(keys[name]) for name in names)
        if limit < request:
            yield "SITE_TOOLS_CPU_LIMIT must not be below SITE_TOOLS_CPU_REQUEST"
        if memory > 1 << 30:
            yield "SITE_TOOLS_MEMORY_REQUEST must not be above 1Gi, the pod's limit"


SITE_TOOLS_CHECKS = (own_at("siteTools."), rule(_site_tools_fit), _while_on("SITE_TOOLS_ENABLED", _site_tools_have_reads))


def site_tools_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `siteTools` values, or None while they are off."""
    require(values, *SITE_TOOLS_CHECKS)
    one: dict[str, Any] | None = block(values, "siteTools.").get("siteTools")
    return one


def _positive_float_or_default(values: Mapping[str, str], key: str, default: float) -> float:
    raw = values.get(key, "")
    if raw == "":
        return default
    if re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9})?", raw) is None or float(raw) <= 0:
        raise ValueError(f"{key} must be a positive number")
    return float(raw)


@rule
def require_zos_bridge_agent_bounds(keys: Keys) -> Iterator[str]:
    """ADR-0012 D6 while z/OS reads are on: ZOWE_MCP_TIMEOUT_S stays strictly above rag-mcp-ftp's fixed
    MCP_FTP_SPOOL_STREAM_MAX_S, and the caps that no rendered pod reads are refused rather than silently dropped."""
    if not keys["ZOS_READ_ENABLED"]:
        return
    for unwired in _ZOS_UNWIRED_BOUND_KEYS:
        # limits.yaml sets the two byte caps together (zos.max_read_bytes).
        if keys.given(unwired) and unwired not in limits_file.from_file(keys.raw):
            yield (f"ZOS_READ_ENABLED=true refused: {unwired} is not wired to the rendered pods (rag-mcp-ftp and rag-agent "
                   f"keep fixed {ZOS_BRIDGE_MAX_BYTES_DEFAULT}-byte / {ZOS_BRIDGE_SPOOL_STREAM_MAX_S_DEFAULT:g} s bounds; ADR-0012 D6)")
    if _positive_float_or_default(keys.raw, "ZOWE_MCP_TIMEOUT_S", ZOS_AGENT_TIMEOUT_DEFAULT_S) <= ZOS_BRIDGE_SPOOL_STREAM_MAX_S_DEFAULT:
        yield ("ZOS_READ_ENABLED=true refused: MCP_FTP_SPOOL_STREAM_MAX_S must be strictly below ZOWE_MCP_TIMEOUT_S so the "
               "bridge stops streaming before the agent times out the call (ADR-0012 D6)")


# Tool-directed research (ADR-0017 D10): the agent's own table of tools and their sources, which
# `operator_keys.py --write` writes into the chart. The guards below are per source, so a tool of a
# source that has them is covered by them.
TOOL_RESEARCH_TOOL_SOURCES = tool_names.SOURCES
TOOL_RESEARCH_TOOLS = tuple(TOOL_RESEARCH_TOOL_SOURCES)
TOOL_RESEARCH_QUALIFIED_TOOLS = tunables.QUALIFIED_TOOLS
# Whether listing a tool of each source closes the agent's caller paths in the deploy decision
# (map_values.observability: no agent ServiceMonitor; ADR-0017 D4). The Splunk and GitLab tools
# read through a gateway as its one caller. A z/OS tool needs ZOS_READ_ENABLED=true, whose own
# rule closes them (ADR-0012 D3(c)); the manuals search is the agent's own retrieval. A source
# missing here closes them.
TOOL_RESEARCH_SOURCE_CLOSES_CALLERS = {"zos": False, "manuals": False, "splunk": True, "gitlab": True}

smf_field_name_ok = key_forms.smf_field_name_ok


def smf_not_offered(values: Mapping[str, str]) -> str | None:
    """What validate says when the gateway leaves out built-in searches because a data set source
    does not give a name they need (gateways/smf.not_offered, the same text); no refusal. None when
    they are offered, or neither source is set."""
    given = {source: Keys(values)[key] or {} for source, key in key_forms.SMF_KEYS.items()}
    if not any(given.values()):
        return None   # nothing to read the gateway's data file for
    lacking = [source for template in key_forms.smf_data("templates") if template.get("needs")
               and any(given[source] for source in template["sources"])
               for source in template["sources"] if not set(template["needs"]) <= set(given[source])]
    keys = " and ".join(key_forms.SMF_KEYS[source] for source in dict.fromkeys(lacking))
    return str(key_forms.smf_data("not_offered")).replace("{keys}", keys) if lacking else None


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
    if not parse_strict_bool("SPLUNK_GATEWAY_ENABLED", values.get("SPLUNK_GATEWAY_ENABLED", ""), False) or (
            not values.get("SPLUNK_GATEWAY_CONFIG_FILE")):
        return 0, 0, (0, 0, 0), 0
    backend = _splunk_backend(Keys(values))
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


def _plans(keys: Keys, tool: str) -> bool:
    """Whether this model's planning prompt lists `tool`."""
    return keys["TOOL_RESEARCH_ENABLED"] and _agent_calls(keys, tool) and tool in (keys["LLM_TOOLS"] or tool).split(",")


def _planning(values: Mapping[str, str], tool: str) -> list[Keys]:
    """The keys of each model whose planning prompt lists `tool`."""
    models = [Keys(values), *(Keys(own_values) for _, own_values in other_model_values(values))]
    return [keys for keys in models if _plans(keys, tool)]


def _splunk_room(keys: Keys) -> int:
    """The tokens this model's window leaves a planning prompt beside its reply."""
    return int(keys["LLM_MAX_MODEL_LEN"] - keys["TOOL_RESEARCH_PLAN_MAX_TOKENS"] - TOKEN_SAFETY_MARGIN)


@rule
def require_splunk_templates_fit(keys: Keys) -> Iterator[str]:
    """The gateway's own check of its file, then that the marked templates can fit the window of this
    model: refused only when they cannot in the shortest form the agent has before it leaves one out, even
    with the most characters a token."""
    marked, _, (least, _, _), _ = _marked_templates(keys.raw)
    if not marked or not _plans(keys, "splunk_search"):
        return
    room = _splunk_room(keys) - SPLUNK_PLANNING_REST_TOKENS[0]
    if least > room:
        yield (f"the {marked} Splunk templates marked with offer_to_agent take at least {least} tokens of a planning prompt "
               "even when each is shown by its name only, and this model's window (LLM_MAX_MODEL_LEN) leaves at most "
               f"{max(0, room)}: the agent would leave some of them out. Shorten descriptions and value lists, or mark fewer")


def splunk_templates_size(values: Mapping[str, str]) -> str | None:
    """What validate says of the marked templates' share of the smallest window that reads them."""
    marked, chars, (_, least, most), rows = _marked_templates(values)
    planning = _planning(values, "splunk_search")
    if not marked or not planning:
        return None
    window = min(keys["LLM_MAX_MODEL_LEN"] for keys in planning)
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
    planning = _planning(values, "splunk_explore")
    if not planning or not Keys(values)["SPLUNK_GATEWAY_ENABLED"]:
        return None
    catalogue = _splunk_backend(Keys(values)).catalogue
    if catalogue is None:
        return None
    import splunk_catalogue  # loaded with the gateway's rules just now (_splunk_file)

    listed, hidden = splunk_catalogue.describe(catalogue)
    # Each source's line stands behind "  - ".
    chars = SPLUNK_EXPLORE_HEAD_CHARS + len(listed) + 5 * len(catalogue.sources)
    least, most = (math.ceil(chars / SPLUNK_TEXT_CHARS_PER_TOKEN[kind]) for kind in (1, 0))
    window, room = min(keys["LLM_MAX_MODEL_LEN"] for keys in planning), min(map(_splunk_room, planning)) - SPLUNK_PLANNING_REST_TOKENS[1]
    templates = _marked_templates(values)[2][2]
    return (f"The general Splunk search (splunk_explore) adds {chars} characters to each planning prompt, {least} to {most} "
            f"tokens by the kind of text; its catalogue holds {len(catalogue.sources)} sources."
            + (f" {hidden} open fields are not listed for lack of room: shorten the about texts or hide fields nobody asks about."
               if hidden else "")
            + (f" WARNING: it may not fit the smallest window that plans with it ({window} tokens). The agent counts at each "
               "step. A step it does not fit shows each source with its field names only, then less of each template, and only then "
               "does not offer the general search. It logs tool_research_splunk_explore_does_not_fit. Shorten the catalogue, or "
               "give that model fewer tools" if most + templates > room else ""))


def research_sources(keys: Keys) -> set[str]:
    """What the site's tools read. A guard is its source's, so it holds for every tool of that source."""
    return {TOOL_RESEARCH_TOOL_SOURCES[tool] for tool in keys["TOOL_RESEARCH_TOOLS"] if tool in TOOL_RESEARCH_TOOL_SOURCES}


@rule
def _tools_are_ours(keys: Keys) -> Iterator[str]:
    """ADR-0017 D10: a name outside the closed list is refused whatever the switch says, and a tool without the mode."""
    tools = keys["TOOL_RESEARCH_TOOLS"]
    if any(tool not in TOOL_RESEARCH_TOOL_SOURCES for tool in tools):
        yield (f"TOOL_RESEARCH_TOOLS must be a subset of {', '.join(TOOL_RESEARCH_TOOLS)} (ADR-0017 D3); tool names are not "
               "shown")
    if tools and not keys["TOOL_RESEARCH_ENABLED"]:
        yield ("TOOL_RESEARCH_TOOLS is set while TOOL_RESEARCH_ENABLED=false: a tool switch needs the "
               "mode switch (ADR-0017 D10). Set TOOL_RESEARCH_ENABLED=true, or clear TOOL_RESEARCH_TOOLS")


@rule
def _zos_tools_can_read(keys: Keys) -> Iterator[str]:
    """The agent offers the whole list only when the bridge registers every z/OS tool on it, else nothing (ADR-0017 D3,
    answer_tools.start_catalogue). Both lists are known here, so a list that the bridge's would leave empty is refused
    instead of deployed as a mode that refuses every turn."""
    tools = [tool for tool in keys["TOOL_RESEARCH_TOOLS"] if TOOL_RESEARCH_TOOL_SOURCES.get(tool) == "zos"]
    named = f"TOOL_RESEARCH_TOOLS names {tool_names.listed(tool_names.ZOS_TOOLS, 'or')}"
    if tools and not keys["ZOS_READ_ENABLED"]:
        yield (f"{named} without ZOS_READ_ENABLED=true: the tools' render guards are the z/OS read's (ADR-0017 D4, D10; "
               f"ADR-0012 D3). Set ZOS_READ_ENABLED=true, or remove {tool_names.listed(tool_names.ZOS_TOOLS)} from "
               "TOOL_RESEARCH_TOOLS")
    if not set(tools) <= set(keys["ZOS_READ_ENABLED_TOOLS"]):
        yield (f"{named} that ZOS_READ_ENABLED_TOOLS does not name (dataset_read when unset): the agent offers the whole list "
               "only when the bridge registers every z/OS tool on it, else no tool, and refuses every tool-research turn "
               "(ADR-0017 D3); tool names are not shown. Add the tool to ZOS_READ_ENABLED_TOOLS, or "
               "remove it from TOOL_RESEARCH_TOOLS")


# The mode's own secret and one audit tag are what the agent takes a tool-research request by
# (app.require_tool_research, live_state.entry_tag), with z/OS reads on or off.
_ZOS_SECRETS = ("ZOS_READ_SECRET", "ZOS_BRIDGE_TOKEN_SECRET", "ZOS_READ_PIPE_SECRET", "ZOS_READ_AUDIT_SECRET")


def _tools_have_the_pipes_secret(keys: Keys) -> Iterator[str]:
    others = (*_ZOS_SECRETS, "TOOL_RESEARCH_AUDIT_SECRET")
    if not keys["TOOL_RESEARCH_PIPE_SECRET"]:
        yield ("TOOL_RESEARCH_TOOLS lists a tool without TOOL_RESEARCH_PIPE_SECRET: the agent answers "
               "a tool-research request only with the entry's own Pipe-held secret (ADR-0017 D4). "
               "Create the Secret (key pipe-secret) and set it, or clear TOOL_RESEARCH_TOOLS")
    elif keys["TOOL_RESEARCH_PIPE_SECRET"] in [keys.raw.get(other) for other in others]:
        yield (f"TOOL_RESEARCH_PIPE_SECRET must differ from {tool_names.listed(others)}: the "
               "entry's secret has its own Secret, rotation and readers")


def _tools_have_one_tag(keys: Keys) -> Iterator[str]:
    """A user has one audit tag on every audit line: the z/OS read's while reads are on, the entry's own otherwise."""
    tag = keys["TOOL_RESEARCH_AUDIT_SECRET"], keys["TOOL_RESEARCH_AUDIT_SECRET_KEY"]
    if keys["ZOS_READ_ENABLED"]:
        if tag[0] and tag != (keys["ZOS_READ_AUDIT_SECRET"], keys["ZOS_READ_AUDIT_SECRET_KEY"]):
            yield ("TOOL_RESEARCH_AUDIT_SECRET must be empty or name ZOS_READ_AUDIT_SECRET, with the "
                   "same data key, while ZOS_READ_ENABLED=true: a user has one audit tag on every "
                   "audit line (ADR-0017 D4). Clear TOOL_RESEARCH_AUDIT_SECRET, or set it and "
                   "TOOL_RESEARCH_AUDIT_SECRET_KEY to the z/OS read's")
    elif not tag[0] and keys["OPENWEBUI_ENABLED"]:
        yield ("TOOL_RESEARCH_TOOLS lists a tool without TOOL_RESEARCH_AUDIT_SECRET while "
               "ZOS_READ_ENABLED=false: the docs Pipe tags every tool-research call with a keyed "
               "audit tag (ADR-0017 D4) and makes no such call without its key. Create the Secret "
               "and set it, or clear TOOL_RESEARCH_TOOLS")


def _tools_are_qualified(keys: Keys) -> Iterator[str]:
    if any(tool in TOOL_RESEARCH_TOOL_SOURCES and tool not in TOOL_RESEARCH_QUALIFIED_TOOLS for tool in keys["TOOL_RESEARCH_TOOLS"]):
        yield ("TOOL_RESEARCH_TOOLS names a tool with no scenarios in the site qualification command "
               "(ADR-0017 D8, D10): it cannot be listed until its scenarios exist; tool names are not "
               "shown. Remove it from TOOL_RESEARCH_TOOLS")


# ADR-0017 D4's guards of the tools that read through a gateway, whose one caller the agent is. Who may use them are the
# groups that the gateway's own rules require (_gateway_has_groups).


def _names_and_remedy(name: str) -> tuple[str, str]:
    tools = GATEWAYS[name].tools
    return (f"TOOL_RESEARCH_TOOLS names {tool_names.listed(tools, 'or')}",
            f"or remove {tool_names.listed(tools)} from TOOL_RESEARCH_TOOLS")


def _tools_have_their_gateway(keys: Keys, name: str) -> Iterator[str]:
    gateway, (named, remove) = GATEWAYS[name], _names_and_remedy(name)
    if not keys[f"{name}_GATEWAY_ENABLED"]:
        yield (f"{named} without {name}_GATEWAY_ENABLED=true: the {gateway.reads} through the {gateway.title} gateway "
               f"(ADR-0017 D4; {gateway.adr}). Set {name}_GATEWAY_ENABLED=true, {remove}")


def _tools_callers_are_ours(keys: Keys, name: str) -> Iterator[str]:
    named, remove = _names_and_remedy(name)
    paths = (f"the agent's callers are limited to this namespace while it can {GATEWAYS[name].does} (ADR-0017 D4; "
             f"ADR-0012 D3 guard (c)); change it, {remove}")
    if not keys["AGENT_NETWORK_POLICY"]:
        yield f"{named} with AGENT_NETWORK_POLICY=false: {paths}"
    if keys["AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES"]:
        yield f"{named} with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES set: {paths}"


def _agent_has_its_bearer(keys: Keys, name: str) -> Iterator[str]:
    named, remove = _names_and_remedy(name)
    key = f"TOOL_RESEARCH_{name}_SECRET"
    others = (f"{name}_GATEWAY_SECRET", *(("TOOL_RESEARCH_SPLUNK_SECRET",) if name == "GITLAB" else ()),
              "TOOL_RESEARCH_PIPE_SECRET", "TOOL_RESEARCH_AUDIT_SECRET")
    if not keys[key]:
        yield (f"{named} without {key}: the agent calls the {GATEWAYS[name].title} gateway with a bearer secret of its own "
               f"(ADR-0017 D4). Create the Secret (key agent-secret) and set it, {remove}")
    elif keys[key] in [keys.raw.get(other) for other in (*others, *_ZOS_SECRETS)]:
        yield (f"{key} must differ from {', '.join(others)} and every z/OS read Secret: the "
               "agent's gateway secret has its own Secret, rotation and readers")


def _gitlab_readers_sign_in(keys: Keys) -> Iterator[str]:
    named, remove = _names_and_remedy("GITLAB")
    if not key_forms.items(keys.raw.get("OPENWEBUI_OIDC_ALLOWED_ROLES", "")):
        yield (f"{named} without OPENWEBUI_OIDC_ALLOWED_ROLES: no listed sign-in role establishes who reaches the tools "
               f"(ADR-0017 D4; ADR-0014 D4 guard (b)). Set the sign-in roles, {remove}")


def _splunk_searches(keys: Keys) -> dict[str, Any] | None:
    """`backend` of the gateway's configuration; None for a file that is missing or that the gateway's own rules refuse,
    which say so: nothing is claimed of what such a file holds."""
    text = keys["SPLUNK_GATEWAY_CONFIG_FILE"]
    try:
        backend = json.loads(text)["backend"]
    except (ValueError, KeyError, TypeError):
        return None
    return backend if isinstance(backend, dict) else None


def _splunk_has_a_search(keys: Keys) -> Iterator[str]:
    backend = _splunk_searches(keys)
    if backend is None or any(keys.raw.get(key, "").strip() for key in key_forms.SMF_KEYS.values()):
        return
    templates = backend.get("templates")
    if not isinstance(templates, list) or not any(isinstance(one, dict) and one.get("offer_to_agent") is True for one in templates):
        yield ("TOOL_RESEARCH_TOOLS names splunk_search with nothing to search with: set one of "
               f"{tool_names.listed(key_forms.SMF_KEYS.values())} (the gateway's SMF templates have no default site names, "
               "ADR-0017 D3), or mark a template of your own with offer_to_agent in "
               "SPLUNK_GATEWAY_CONFIG_FILE, or remove splunk_search from TOOL_RESEARCH_TOOLS")


def _smf_is_admitted(keys: Keys) -> Iterator[str]:
    """The gateway searches only its allowed indexes and refuses to start with an SMF index outside them."""
    backend = _splunk_searches(keys)
    sources = {key: keys[key] for key in keys.readable(*key_forms.SMF_KEYS.values()) if keys[key]}
    if backend is None:
        return
    allowed, window = backend.get("allowed_indexes"), backend.get("max_window_s")
    for key, names in sources.items():
        if not isinstance(allowed, list) or names["index"] not in allowed:
            yield (f"{key} index must be listed in backend.allowed_indexes of SPLUNK_GATEWAY_CONFIG_FILE: the gateway refuses to "
                   "start otherwise (ADR-0015 D2); the value is not shown")
    if sources and isinstance(window, int) and window < 86400:
        yield ("SPLUNK_GATEWAY_CONFIG_FILE backend.max_window_s must be at least one day (86400) while a "
               "TOOL_RESEARCH_SPLUNK_SMF key is set: the gateway refuses to start otherwise")


def _splunk_may_take_long(keys: Keys) -> Iterator[str]:
    """ADR-0017 D6 and D10 step 5: the recorded check lifts the interim bound of the deadline, which then lies between 300 s
    and the route timeout."""
    if not (tunables.long_answers_allowed(keys.raw) and (
            keys["TOOL_RESEARCH_DEADLINE_S"] or keys["REQUEST_DEADLINE_S"]) > OPERATION_DEADLINE_INTERIM_S):
        yield ("TOOL_RESEARCH_TOOLS names splunk_search before ADR-0017 D6's precondition holds: a Splunk search needs an "
               "answer that may take longer than 300 s (D10 step 5). It needs LONG_ANSWER_CHECK_PASSED=true (set it once "
               "sh scripts/airgap/long_answer_check.sh has passed) and an operation "
               "deadline above 300 s and below ROUTE_TIMEOUT_S: set ROUTE_TIMEOUT_S to 302 or more and "
               "TOOL_RESEARCH_DEADLINE_S above 300 and below it, or remove splunk_search from TOOL_RESEARCH_TOOLS")


def _explore_has_a_catalogue(keys: Keys) -> Iterator[str]:
    """splunk_explore stands beside splunk_search, whose guards it shares. What the catalogue holds are the gateway's own rules
    (_splunk_backend); what it claims of Splunk only --check-catalogue --run compares."""
    if not _agent_calls(keys, "splunk_explore"):
        return
    backend = _splunk_searches(keys)
    if not _agent_calls(keys, "splunk_search"):
        yield ("TOOL_RESEARCH_TOOLS names splunk_explore without splunk_search: the general search is offered "
               "beside the fixed ones, whose checks it shares. Add splunk_search to TOOL_RESEARCH_TOOLS, or "
               "remove splunk_explore from it")
    if backend is not None and not isinstance(backend.get("catalogue"), dict):
        yield ("TOOL_RESEARCH_TOOLS names splunk_explore without a catalogue: the general search may read only "
               "what backend.catalogue of SPLUNK_GATEWAY_CONFIG_FILE names. Write one "
               "(docs/team-tools.md#splunk-explore), or remove splunk_explore from TOOL_RESEARCH_TOOLS")


# The agent's start-up rule for the mode (config.Settings._tool_research_bounds), restated:
# these scripts run on the bastion without the agent package (`python3 -I`), so they cannot
# ask it. Its numbers, by the agent's Setting names, are site tunables, each as the agent pod will
# hold it. No tool timeout is among them: the agent's rule counts none
# (at run time it cuts a call still running when the answer's reserved time begins). Tests
# drive this rule and the agent's Settings with one table.
TOOL_RESEARCH_RULE_SETTINGS = (
    "tool_research_stage_budget_s", "tool_research_answer_reserve_s", "tool_research_deadline_s")


def _tool_research_numbers(settings: Mapping[str, float]) -> dict[str, float]:
    """The agent's defaults with `settings` in place of some, by Setting name; a name that
    is not a number of the rule is a programming error."""
    unknown = sorted(set(settings) - set(TOOL_RESEARCH_RULE_SETTINGS))
    if unknown:
        raise TypeError(f"not a number of the tool-research start-up rule: {', '.join(unknown)}")
    return {**{name: float(Keys({})[name.upper()]) for name in TOOL_RESEARCH_RULE_SETTINGS}, **settings}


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
    own_deadline = _tool_research_numbers(settings)["tool_research_deadline_s"]
    deadline = own_deadline if own_deadline > 0 else request_deadline_s
    return request_deadline_s > 0 and tool_research_needed_s(**settings) < deadline


def _research_is_below_the_interim_bound(keys: Keys) -> Iterator[str]:
    if (not tunables.long_answers_allowed(keys.raw) and keys["TOOL_RESEARCH_DEADLINE_S"] <= 0
            and keys["REQUEST_DEADLINE_S"] >= OPERATION_DEADLINE_INTERIM_S):
        yield (f"TOOL_RESEARCH_ENABLED=true needs an operation deadline below {OPERATION_DEADLINE_INTERIM_S}: with "
               "TOOL_RESEARCH_DEADLINE_S unset a tool-research turn runs under REQUEST_DEADLINE_S, and an answer may "
               f"take {OPERATION_DEADLINE_INTERIM_S} s or more only where sh scripts/airgap/long_answer_check.sh has "
               "passed (ADR-0017 D6). Then set LONG_ANSWER_CHECK_PASSED=true; else set TOOL_RESEARCH_DEADLINE_S, lower "
               "REQUEST_DEADLINE_S, or set TOOL_RESEARCH_ENABLED=false")


def _research_starts(keys: Keys) -> Iterator[str]:
    """A selection that the agent would refuse to start with. Either deadline of a turn stays below the route timeout and,
    until the paced check is recorded, below ADR-0017 D6's interim 300 s."""
    held = {name: float(keys[name.upper()]) for name in TOOL_RESEARCH_RULE_SETTINGS}
    stage, reserve, own_deadline = held.values()
    route, deadline, needed = keys["ROUTE_TIMEOUT_S"], keys["REQUEST_DEADLINE_S"], tool_research_needed_s(**held)
    ceiling = route if tunables.long_answers_allowed(keys.raw) else min(route, OPERATION_DEADLINE_INTERIM_S)
    if tool_research_starts(deadline, **held):
        return
    # REQUEST_DEADLINE_S is whole seconds below the ceiling, and TOOL_RESEARCH_DEADLINE_S ends at the same second. A sum
    # that reaches it fits under no deadline, so the refusal names the sum's keys instead.
    highest = ceiling - 1
    if needed >= highest:
        yield ("TOOL_RESEARCH_ENABLED=true needs TOOL_RESEARCH_STAGE_BUDGET_S plus TOOL_RESEARCH_ANSWER_RESERVE_S "
               f"below {highest}: the agent refuses to start unless its stage budget ({stage:g} s) plus its "
               f"answer reserve ({reserve:g} s) is strictly below the operation deadline (ADR-0017 D2, D6), and "
               f"no deadline above {highest} can be set. Lower TOOL_RESEARCH_STAGE_BUDGET_S or "
               "TOOL_RESEARCH_ANSWER_RESERVE_S, or set TOOL_RESEARCH_ENABLED=false")
    elif own_deadline > 0 and deadline <= 0:
        yield ("TOOL_RESEARCH_ENABLED=true needs REQUEST_DEADLINE_S above 0: the agent refuses to start with the "
               "mode on and no request deadline, whatever TOOL_RESEARCH_DEADLINE_S is (ADR-0017 D2, D6). Set "
               "REQUEST_DEADLINE_S, or set TOOL_RESEARCH_ENABLED=false")
    elif own_deadline > 0:
        yield (f"TOOL_RESEARCH_ENABLED=true needs TOOL_RESEARCH_DEADLINE_S above {needed:g}: the agent refuses "
               f"to start unless its stage budget ({stage:g} s) plus its answer reserve ({reserve:g} s) is "
               "strictly below the mode's own deadline (ADR-0017 D2, D6). Set TOOL_RESEARCH_DEADLINE_S, or set "
               "TOOL_RESEARCH_ENABLED=false" + presets.origin("TOOL_RESEARCH_DEADLINE_S", keys.raw))
    else:
        yield (f"TOOL_RESEARCH_ENABLED=true needs REQUEST_DEADLINE_S above {needed:g}: the agent "
               f"refuses to start unless its stage budget ({stage:g} s) plus its answer reserve ({reserve:g} s) is "
               f"strictly below the request deadline (ADR-0017 D2, D6), and REQUEST_DEADLINE_S stays below "
               f"{ceiling}. Set REQUEST_DEADLINE_S, or set TOOL_RESEARCH_ENABLED=false")


def _while_it_reads(source: str, texts: Callable[..., Iterable[str]], *of: str) -> Check:
    """`texts` while the mode is on with a tool of `source`, "" for any tool."""
    return rule(lambda keys: texts(keys, *of) if keys["TOOL_RESEARCH_ENABLED"] and (
        source in research_sources(keys) if source else keys["TOOL_RESEARCH_TOOLS"]) else ())


RESEARCH_CHECKS = (
    own_at("toolResearch."), _tools_are_ours, _zos_tools_can_read,
    *(_while_it_reads("", texts) for texts in (_tools_have_the_pipes_secret, _tools_have_one_tag)),
    *(_while_it_reads(name.lower(), texts, name) for name in GATEWAYS for texts in (
        _tools_have_their_gateway, _tools_callers_are_ours, _agent_has_its_bearer)),
    _while_it_reads("gitlab", _gitlab_readers_sign_in),
    *(_while_it_reads("splunk", texts) for texts in (_splunk_has_a_search, _smf_is_admitted)),
    *(_while_on("TOOL_RESEARCH_ENABLED", texts) for texts in (
        lambda keys: refusals(keys.raw, *REQUEST_CHECKS), _research_is_below_the_interim_bound, _research_starts)),
    *(_while_it_reads("splunk", texts) for texts in (_splunk_may_take_long, _explore_has_a_catalogue)),
    _while_it_reads("", _tools_are_qualified))


def tool_research_config(values: Mapping[str, str]) -> dict[str, object] | None:
    """The chart's `toolResearch` values, or None while the mode is off. Off writes nothing but the paced-check record, which
    lifts the mode deadline's range (tunables.py) at every layer: the ingest and generations renders switch the mode off and
    keep the deadline keys."""
    require(values, *RESEARCH_CHECKS)
    paced = {"pacedCheck": True} if tunables.long_answers_allowed(values) else {}
    one = block(values, "toolResearch.", without=("toolResearch.splunk.pacedCheck",)).get("toolResearch")
    if one is None:
        return {"splunk": paced} if paced else None
    if "secretName" not in one["auditKey"]:
        del one["auditKey"]
    if paced or "splunk" in one:
        one["splunk"] = {**one.get("splunk", {}), **paced}
    return dict(one)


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


@rule
def require_research_mode_starts(keys: Keys) -> Iterator[str]:
    """A research-mode selection the agent would refuse to start with (config.Settings). Off, the default,
    checks nothing. Each number is the one the agent pod will get."""
    if not keys["RESEARCH_MODE_ENABLED"]:
        return
    deadline, stage, route = keys["REQUEST_DEADLINE_S"], float(keys["RESEARCH_STAGE_BUDGET_S"]), keys["ROUTE_TIMEOUT_S"]
    rerank = (keys["RERANK_ENABLED"], keys["RERANK_TIMEOUT_S"], keys["RERANK_CANDIDATES"], keys["RERANK_BATCH_SIZE"])
    # What search.qdrant_timeout_s of limits.yaml adds to the release's.
    longer = float(limits_file.value("search.qdrant_timeout_s", keys.raw)) - RESEARCH_SEARCH_TIMEOUTS_S["qdrant_timeout_s"]
    if not research_mode_starts(deadline, stage + longer, *rerank):
        overrun = research_search_overrun_s(*rerank) + longer
        # With ROUTE_TIMEOUT_S set, a sum that no whole-second deadline below the route can clear names the route.
        lowest = math.floor(stage + overrun) + 1
        if keys.given("ROUTE_TIMEOUT_S") and lowest >= route:
            yield (f"RESEARCH_MODE_ENABLED=true needs ROUTE_TIMEOUT_S of at least {lowest + 1}: the agent refuses to "
                   f"start unless its research stage budget ({stage:g} s) plus the timeouts of one search "
                   f"({overrun:g} s) is strictly below the request deadline (ADR-0013 D4), and the request deadline "
                   "stays below the route timeout. Raise ROUTE_TIMEOUT_S and REQUEST_DEADLINE_S, lower "
                   "RESEARCH_STAGE_BUDGET_S, or set RESEARCH_MODE_ENABLED=false")
        else:
            yield (f"RESEARCH_MODE_ENABLED=true needs REQUEST_DEADLINE_S above {stage + overrun:g}: the agent refuses to "
                   f"start unless its research stage budget ({stage:g} s) plus the timeouts of one search ({overrun:g} s) "
                   "is strictly below the request deadline (ADR-0013 D4), and REQUEST_DEADLINE_S stays below "
                   f"{route}. Set REQUEST_DEADLINE_S, or set RESEARCH_MODE_ENABLED=false")
    hit_limit, cap = keys["ANSWER_HIT_LIMIT"], keys["RESEARCH_MAX_PACKED_EXCERPTS"]
    if hit_limit >= cap:
        yield ("RESEARCH_MODE_ENABLED=true needs RESEARCH_MAX_PACKED_EXCERPTS above ANSWER_HIT_LIMIT: the agent refuses "
               f"to start with a packed cap ({cap}) at or below the hit limit ({hit_limit}), because a full first "
               "search would leave no follow-up search a place (ADR-0013 D4). Raise RESEARCH_MAX_PACKED_EXCERPTS, "
               "lower ANSWER_HIT_LIMIT, or set RESEARCH_MODE_ENABLED=false")


@rule
def require_one_text_around_hits(keys: Keys) -> Iterator[str]:
    """The agent's start-up rule (config.Settings): the near passages and the reading window are two
    ways to add the text around the hits, and one answer takes one of them."""
    if keys["ANSWER_NEAR_TOKENS"] and keys["ANSWER_WINDOW_ENABLED"]:
        yield ("ANSWER_NEAR_TOKENS above 0 and ANSWER_WINDOW_ENABLED=true cannot both be on: the agent refuses to "
               "start. Each adds text around the hits; set ANSWER_NEAR_TOKENS=0 or ANSWER_WINDOW_ENABLED=false"
               + presets.origin("ANSWER_NEAR_TOKENS", keys.raw))


def validate_operator_booleans(values: Mapping[str, str]) -> None:
    require(values, require_no_retired_keys, own(*OPERATOR_BOOL_KEYS))


@rule
def _efforts_served(keys: Keys) -> Iterator[str]:
    """The served template's effort domain: no effort that a question may ask for lies outside it, a default
    neither."""
    served = keys["LLM_REASONING_EFFORTS"].split(",")
    for name in keys.readable("LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX",
                              "LLM_REASONING_EFFORT_QUICK", "LLM_REASONING_EFFORT_THOROUGH"):
        if keys[name] not in ("lowest", "highest", *served):
            yield f"{name} must be one of LLM_REASONING_EFFORTS"


@rule
def _effort_sent_once(keys: Keys) -> Iterator[str]:
    body = keys["LLM_EXTRA_BODY"] or {}
    if "reasoning_effort" in body.get("chat_template_kwargs", {}) and keys["LLM_EFFORT_TRANSPORT"] != "none":
        yield "LLM_EXTRA_BODY chat_template_kwargs.reasoning_effort requires LLM_EFFORT_TRANSPORT=none"


@rule
def require_plan_effort_sent(keys: Keys) -> Iterator[str]:
    """The agent's start-up rule for TOOL_RESEARCH_PLAN_EFFORT (config.Settings), restated word for
    word: an effort other than lowest is one LLM_REASONING_EFFORTS lists, and one the transport sends."""
    plan = keys["TOOL_RESEARCH_PLAN_EFFORT"]
    if plan != "lowest" and plan not in keys["LLM_REASONING_EFFORTS"].split(","):
        yield "TOOL_RESEARCH_PLAN_EFFORT must be one of LLM_REASONING_EFFORTS or lowest"
    if plan != "lowest" and keys["LLM_EFFORT_TRANSPORT"] == "none":
        yield ("TOOL_RESEARCH_PLAN_EFFORT other than lowest needs LLM_EFFORT_TRANSPORT top_level or "
               "chat_template: with none no effort is sent")


# --- a request's deadline, its body and the route ---


@rule
def _research_ends_before_the_route(keys: Keys) -> Iterator[str]:
    if keys["TOOL_RESEARCH_DEADLINE_S"] >= keys["ROUTE_TIMEOUT_S"]:
        yield ("TOOL_RESEARCH_DEADLINE_S must be below ROUTE_TIMEOUT_S: a tool-research turn's own "
               "deadline must end before the route cut (ADR-0017 D6). Lower TOOL_RESEARCH_DEADLINE_S, "
               "or raise ROUTE_TIMEOUT_S")


@rule
def _requests_end_before_the_route(keys: Keys) -> Iterator[str]:
    """The agent's 504 fires before the route cut, also with the chart's own deadline."""
    route, deadline = keys["ROUTE_TIMEOUT_S"], keys["REQUEST_DEADLINE_S"]
    if deadline >= route and keys.given("REQUEST_DEADLINE_S"):
        yield f"REQUEST_DEADLINE_S must be 0 or below the {route} s route timeout"
    elif deadline >= route:
        yield (f"ROUTE_TIMEOUT_S must be above {deadline} while REQUEST_DEADLINE_S is "
               f"unset: the agent gets the chart's {deadline} s request deadline, which "
               "must end before the route cut. Raise ROUTE_TIMEOUT_S, or set REQUEST_DEADLINE_S below it")


@rule
def _bodies_fit_their_budget(keys: Keys) -> Iterator[str]:
    if keys["REQUEST_BODY_BUDGET_BYTES"] < keys["REQUEST_MAX_BODY_BYTES"]:
        yield "REQUEST_BODY_BUDGET_BYTES must be at least REQUEST_MAX_BODY_BYTES"


@rule
def _bodies_wait_less_than_the_route(keys: Keys) -> Iterator[str]:
    """A body waiting for budget bytes outside /v1/chat* waits the full queue wait, not capped by the
    deadline, before its fixed 503."""
    if keys["REQUEST_QUEUE_WAIT_S"] > keys["ROUTE_TIMEOUT_S"]:
        yield ("REQUEST_QUEUE_WAIT_S must not be above ROUTE_TIMEOUT_S: a request waiting for body "
               "bytes waits that long before its 503, which must come before the route cut. Lower "
               "REQUEST_QUEUE_WAIT_S, or raise ROUTE_TIMEOUT_S")


def route_timeout(values: Mapping[str, str]) -> int:
    """The timeout of the Open WebUI Route, which no turn's own deadline may reach."""
    require(values, own("ROUTE_TIMEOUT_S"), _research_ends_before_the_route)
    return int(Keys(values)["ROUTE_TIMEOUT_S"])


REQUEST_CHECKS: tuple[Check, ...] = (
    own("ROUTE_TIMEOUT_S", *names_at("request")), _research_ends_before_the_route, _requests_end_before_the_route,
    _bodies_fit_their_budget, _bodies_wait_less_than_the_route)


def request_overrides(values: Mapping[str, str]) -> dict[str, Any]:
    """The request bounds that the operator set, as chart values."""
    require(values, *REQUEST_CHECKS)
    return block(values, "request")


def ingest_overrides(values: Mapping[str, str]) -> dict[str, Any]:
    """The bounds of the ingest Job's requests that the operator set."""
    require(values, own(*names_at("ingest.embed", "ingest.qdrantIngest")))
    return dict(block(values, "ingest.embed", "ingest.qdrantIngest").get("ingest", {}))


def embedding_overrides(values: Mapping[str, str]) -> dict[str, Any]:
    require(values, own(*EMBEDDING_INTEGER_FIELDS))
    return dict(block(values, "models.embedding.max").get("models", {}).get("embedding", {}))


# --- the model's window ---

# The agent's token safety margin, which no operator key sets; tests compare the two rules at the boundary.
TOKEN_SAFETY_MARGIN = 128
# Below this room for its prompt a model still answers, from few passages or none on a long question.
ANSWER_ROOM_LOW = 7000
# Below this room no question fits: the instructions alone take more (served_models.ANSWER_ROOM_LEAST).
ANSWER_ROOM_LEAST = 400


def _answer_room(keys: Keys) -> tuple[int, int]:
    """The tokens that the window leaves the prompt of a simple and of a complex question."""
    left = keys["LLM_MAX_MODEL_LEN"] - keys["LLM_RESERVED_OUTPUT_TOKENS"] - TOKEN_SAFETY_MARGIN
    return left - keys["LLM_THINKING_RESERVE_TOKENS_SIMPLE"], left - keys["LLM_THINKING_RESERVE_TOKENS_COMPLEX"]


@rule
def require_chat_compact_fits(keys: Keys) -> Iterator[str]:
    """The agent's start-up rule for CHAT_COMPACT_AT_TOKENS (config.Settings), with the highest
    value this window can hold. Unset checks nothing."""
    threshold = keys["CHAT_COMPACT_AT_TOKENS"]
    if threshold and threshold > (most := min(_answer_room(keys))):
        yield (f"CHAT_COMPACT_AT_TOKENS must be at most {most}: LLM_MAX_MODEL_LEN less LLM_RESERVED_OUTPUT_TOKENS, "
               f"the larger thinking reserve and a margin of {TOKEN_SAFETY_MARGIN} tokens")


def task_compact_most(window: int, thinking: int) -> int:
    """The highest LLM_GOAL_COMPACT_AT_TOKENS in such a window (src/rosetta/goals/limits.py, Limits.fits; a test compares the two)."""
    share = window * 3 // 20
    return window - min(32_000 + thinking, share) - min(window, 262_144) * 3 // 20 * 4 // 5 - min(8_000 + thinking, share) - 1_000


@rule
def require_task_window_fits(keys: Keys) -> Iterator[str]:
    """The start-up rules of the goals' worker for a model's LLM_GOAL_WINDOW_TOKENS and LLM_GOAL_COMPACT_AT_TOKENS. Unset checks nothing."""
    window, served, at = keys["LLM_GOAL_WINDOW_TOKENS"], keys["LLM_MAX_MODEL_LEN"], keys["LLM_GOAL_COMPACT_AT_TOKENS"]
    if window > served:
        yield f"LLM_GOAL_WINDOW_TOKENS must be at most {served}, which is LLM_MAX_MODEL_LEN"
        return
    most = task_compact_most(window or min(served, 262_144), keys["LLM_THINKING_RESERVE_TOKENS_COMPLEX"])
    if at and at > most:
        yield (f"LLM_GOAL_COMPACT_AT_TOKENS must be at most {most}: the window of a goal less the longest answer, the results of one step and "
               "a summary")


@rule
def require_answer_window(keys: Keys) -> Iterator[str]:
    """The agent's start-up rule for a model's window (served_models.require_answer_window): with no
    room left for any prompt every question is refused."""
    if keys["LLM_MODEL_REASONING"] and max(_answer_room(keys)) < ANSWER_ROOM_LEAST:
        yield (f"LLM_MAX_MODEL_LEN is {keys['LLM_MAX_MODEL_LEN']}, and the reserves leave no room in it for a "
               f"question, whose instructions take at least {ANSWER_ROOM_LEAST} tokens: "
               f"LLM_RESERVED_OUTPUT_TOKENS {keys['LLM_RESERVED_OUTPUT_TOKENS']}, "
               f"LLM_THINKING_RESERVE_TOKENS_SIMPLE {keys['LLM_THINKING_RESERVE_TOKENS_SIMPLE']}, "
               f"LLM_THINKING_RESERVE_TOKENS_COMPLEX {keys['LLM_THINKING_RESERVE_TOKENS_COMPLEX']} and a margin of "
               f"{TOKEN_SAFETY_MARGIN}. Set LLM_MAX_MODEL_LEN to the window the model is served with, or lower "
               "the reserves")


def answer_window_notices(values: Mapping[str, str]) -> list[str]:
    """One line for each model whose window answers, but badly; a refused one has none."""
    lines = []
    for name, own_values in (("", values), *other_model_values(values)):
        simple, complex_ = _answer_room(Keys(own_values))
        where = f"models.{name}: " if name else ""
        if not own_values.get("LLM_MODEL_REASONING") or max(simple, complex_) < ANSWER_ROOM_LEAST:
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


@rule
def require_callers_keys_encrypted(keys: Keys) -> Iterator[str]:
    """The agent's start-up rule for CALLER_MODEL_KEYS_ENABLED (config.Settings), restated word for
    word: a caller's key reaches the model gateway over TLS only. One address serves every model of
    the models file. common.sh filled an empty LLM_BASE_URL from GATEWAY_BASE_URL."""
    if (keys["CALLER_MODEL_KEYS_ENABLED"] and keys["LLM_MODEL_REASONING"]
            and not keys["LLM_BASE_URL"].startswith("https://")):
        yield ("CALLER_MODEL_KEYS_ENABLED=true needs an https:// LLM_BASE_URL (or GATEWAY_BASE_URL): the model "
               "keys of users and departments would cross the network unencrypted. Set the gateway's https:// "
               "address, with GATEWAY_CA_CONFIGMAP for a site CA, or CALLER_MODEL_KEYS_ENABLED=false")


# --- what is watched and what is ingested ---


@rule
def monitor_has_metrics(keys: Keys) -> Iterator[str]:
    if keys["SERVICEMONITOR_ENABLED"] and not keys["METRICS_ENABLED"]:
        yield "SERVICEMONITOR_ENABLED=true requires METRICS_ENABLED=true: refusing to monitor a disabled endpoint"


@rule
def openobserve_is_bundled(keys: Keys) -> Iterator[str]:
    for name in ("OPENOBSERVE_RUN_AS_ID", "OPENOBSERVE_RETENTION_DAYS"):
        if keys.given(name) and keys.given("OTEL_EXPORTER_OTLP_ENDPOINT"):
            yield f"{name} requires the bundled OpenObserve (tracing on, empty OTEL_EXPORTER_OTLP_ENDPOINT)"


@rule
def catalog_authorizes_a_removal(keys: Keys) -> Iterator[str]:
    """The catalog authority only extends an explicit removal."""
    if keys["INGEST_AUTHORIZE_FROM_CATALOG"] and not keys["INGEST_RETIRE_DOCS"]:
        yield "INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS"


# --- the served models ---


@rule
def require_model_tools_allowed(keys: Keys) -> Iterator[str]:
    """A model's tools only narrow the site's: naming one the site does not allow is refused here,
    where the agent would leave it out without a word."""
    site = {"none"}
    if keys["TOOL_RESEARCH_ENABLED"]:
        site |= {name.strip() for name in keys.raw.get("TOOL_RESEARCH_TOOLS", "").split(",")}
    if keys["ZOS_READ_ENABLED"]:
        site.add("dataset_read")
    unknown = [name for name in (keys["LLM_TOOLS"] or "none").split(",") if name not in site]
    if unknown:
        yield (f"tools (LLM_TOOLS) names {', '.join(unknown)}, which this site does not allow: "
               "TOOL_RESEARCH_TOOLS with TOOL_RESEARCH_ENABLED=true allows a tool, and ZOS_READ_ENABLED "
               "allows dataset_read. Add it there, or take it out of the model's list")


@rule
def require_model_modes_on(keys: Keys) -> Iterator[str]:
    """A model's modes only narrow the site's, as its tools do."""
    for mode, key in (("research", "RESEARCH_MODE_ENABLED"), ("coding", "ANSWER_CODING_MODE_ENABLED")):
        if mode in keys["LLM_MODES"].split(",") and not keys[key]:
            yield (f"modes (LLM_MODES) names {mode}, which this site has off ({key}): switch it on "
                   "there, or take it out of the model's list")


@rule
def _embedding_is_named(keys: Keys) -> Iterator[str]:
    for name in ("EMBED_MODEL", "EMBED_BASE_URL"):
        if not keys.given(name):
            yield f"{name} is required for deploy/ingest (see airgap.env.example)"


@rule
def models_have_addresses(keys: Keys) -> Iterator[str]:
    if keys.given("LLM_MODEL_REASONING") and not keys.given("LLM_BASE_URL"):
        yield "LLM_BASE_URL is required when LLM_MODEL_REASONING is set"
    for name in ("CONTEXT_LLM_BASE_URL", "CONTEXT_LLM_MODEL"):
        if not keys.given(name) and keys["CONTEXTUAL_EMBED_ENABLED"]:
            yield f"{name} is required when CONTEXTUAL_EMBED_ENABLED is set"


REASONING_CHECKS = (own(*names_at("models.reasoning.")), _efforts_served, _effort_sent_once)
# Of every render. What a model may do is held against the site's switches, which an ingest render has off.
MODEL_CHECKS = (own(*MODEL_CONFIG_KEYS), *REASONING_CHECKS, *REQUEST_CHECKS, _embedding_is_named, models_have_addresses)


def validate_model_config(values: Mapping[str, str]) -> None:
    require(values, *MODEL_CHECKS, require_model_tools_allowed, require_model_modes_on)


def models_of(values: Mapping[str, str]) -> dict[str, Any]:
    """The models file as common.sh resolved it."""
    return {"keys": [], "models": [], **json.loads(values.get(tunables.MODELS_ENV) or "{}")}


def _of_the_site(values: Mapping[str, str]) -> dict[str, str]:
    of_a_model = models_of(values)["keys"]
    return {key: value for key, value in values.items() if key not in of_a_model}


def other_model_values(values: Mapping[str, str]) -> list[tuple[str, dict[str, str]]]:
    """Each model after the first served one, a disabled one too, with the operator's
    keys as they stand for it: the site's, and of the model keys only the ones this model sets."""
    document, shared = models_of(values), _of_the_site(values)
    return [(model["id"], {**shared, **model["settings"]})
            for model in (*document["models"][1:], *document.get("disabled", ()))]


def unreached_models(values: Mapping[str, str]) -> str | None:
    """The served models of the models file that no answer level uses and its menu does not offer, None without one."""
    names = models_of(values).get("unreached")
    if not names:
        return None
    return (f"no answer level uses {', '.join(names)}, so nobody can reach it from the model picker. Name it under "
            "levels in the models file, or give it enabled: false" if len(names) == 1 else
            f"no answer level uses {', '.join(names)}, so nobody can reach them from the model picker. Name them under "
            "levels in the models file, or give them enabled: false")


def _sent_efforts(settings: Mapping[str, str], effort: str) -> list[str]:
    """What an answer level's `effort` comes to in this model's requests: one reasoning effort, two where the
    question's complexity chooses, none for a model that is sent none."""
    def of(key: str) -> str:
        return settings.get(key) or str(OPERATOR_KEYS_BY_NAME[key].default)

    if of("LLM_EFFORT_TRANSPORT") == "none":
        return []
    offered = [word for word in key_forms.REASONING_EFFORTS if word in of("LLM_REASONING_EFFORTS").split(",")]
    one = models_file.level_rule.depth_effort(
        effort, offered, of("LLM_REASONING_EFFORT_QUICK"), of("LLM_REASONING_EFFORT_THOROUGH"))
    return [one] if one is not None else list(dict.fromkeys(
        (of("LLM_REASONING_EFFORT_SIMPLE"), of("LLM_REASONING_EFFORT_COMPLEX"))))


def menu_entries(values: Mapping[str, str]) -> list[dict[str, Any]]:
    """The models file's `menu` as both pods get it: each model in the list's order, with its shown name, what
    the docs Pipe needs of it, and its levels, each with the reasoning efforts that are really `sent`."""
    document, rule = models_of(values), models_file.level_rule
    if not document.get("menu"):
        return []
    served = {model["id"]: model for model in document["models"]}
    meaning = rule.read(document["levels"], served) if document.get("levels") else rule.DEFAULTS
    return [{
        "id": name, "name": f"Rosetta \N{EN DASH} {served[name]['label']}",
        "images": served[name]["settings"].get("CHAT_IMAGES_ENABLED") == "true",
        "compact_at": int(served[name]["settings"].get("CHAT_COMPACT_AT_TOKENS") or 0),
        "window": int(served[name]["settings"]["LLM_MAX_MODEL_LEN"]),
        "levels": {level.name: {"effort": level.effort, "sent": _sent_efforts(served[name]["settings"], level.effort),
                                **({} if level.plan_steps is None else {"plan_steps": level.plan_steps})}
                   for level in levels.values()},
    } for name, levels in rule.read_menu(document["menu"], served, meaning).items()]


def _disabled_models(values: Mapping[str, str]) -> set[str]:
    return {model["id"] for model in models_of(values).get("disabled", ())}


def disabled_window_warnings(values: Mapping[str, str]) -> list[str]:
    """One line for each disabled model that require_answer_window would refuse: nobody can choose it, so
    it does not stop the release of the others."""
    disabled = _disabled_models(values)
    return [f"models.{name} is disabled and would be refused if it were enabled: {said}"
            for name, own_values in other_model_values(values) if name in disabled
            for said in refusals(own_values, require_answer_window)]


def require_every_model_starts(values: Mapping[str, str]) -> None:
    """The rules between keys, for every model after the first served one, whose checks are the
    ordinary ones; a disabled model's too, so that it can be enabled as it stands, but for a window without
    room (disabled_window_warnings). The agent would refuse to start on any of them. What the site's own keys
    are refused for names no model.
    `values` must hold the site's own switches: call it at validate and for the deploy render only."""
    checks = (tunables.overrides, validate_model_config, require_research_mode_starts, require_one_text_around_hits,
              require_plan_effort_sent, require_chat_compact_fits, require_task_window_fits, require_splunk_templates_fit,
              limits_file.require_limits_fit)
    others, disabled = other_model_values(values), _disabled_models(values)
    of_the_site = refusals(_of_the_site(values), *checks) if others else []
    said = [text if text in of_the_site else f"models.{name}: {text}" for name, own_values in others
            for text in refusals(own_values, *checks, *(() if name in disabled else (require_answer_window,)))]
    if said:
        raise tunables.Refusals(said)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    values = os.environ
    try:
        if args == ["--retired-keys"]:
            # Every stage makes this call first, so a site tunable named on the task
            # command line is refused here too, before the stage does anything.
            require(values, require_no_retired_keys,
                    lambda _: tunables.refuse_task_variables(values.get(tunables.TASK_VARIABLES_ENV, "")))
            return 0
        if args == ["--qdrant-sizing"]:
            require(values, require_no_retired_keys, qdrant_sizing)
            print("\n".join(qdrant_sizing(values)))
            return 0
        require(values, validate_operator_booleans, *ACCESS_CHECKS, *TEAM_CHECKS, zos_read_config, goals_config, decompiler_config, site_tools_config,
                group_statement, tool_research_config, site_eval_config, tunables.overrides,
                require_zos_bridge_agent_bounds, validate_model_config, require_research_mode_starts,
                require_one_text_around_hits, require_plan_effort_sent, require_callers_keys_encrypted,
                require_chat_compact_fits, require_task_window_fits, require_answer_window, require_splunk_templates_fit,
                limits_file.require_limits_fit, require_every_model_starts, qdrant_sizing, sized("INGEST"), sized("AGENT"))
        lines = [f"Notice: {said}" for said in (
            *gateway_keys_not_read(values), smf_not_offered(values), unreached_models(values), *answer_window_notices(values)) if said]
        lines += [f"WARNING: {said}" for said in disabled_window_warnings(values)]
        of_limits = [said for own_values in (values, *(own_values for _, own_values in other_model_values(values)))
                     for said in limits_file.notices(own_values)]
        lines += [f"Notice: {said}" for said in (
            splunk_templates_size(values), splunk_explore_size(values), *dict.fromkeys(of_limits)) if said]
        for line in lines:
            print(f"    {line}")
    except ValueError as exc:
        tunables.print_refusals(exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
