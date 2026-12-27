"""First-party Helm render contracts: independent expected behavior for the agent,
OAuth/Route, OpenObserve, collector, ServiceMonitor and explicit ingest profiles.
Operator-to-render round trips live in test_map_values and the airgap suites.
"""
import functools
import hashlib
import itertools
import json
import os
import re
import shutil
from pathlib import Path

import pytest
import yaml

from tests.helpers_helm import (
    CHART,
    FAKE_CA,
    IMAGE_SHA,
    REPO,
    _helm_template_with_values,
    base_values,
    container_map,
    env_map,
    ingest_env_map,
    merge_values,
    refusals,
    run,
    run_new_job_only,
    run_new_template,
    set_path,
)

FEEDBACK_ON = {"feedback": {"enabled": True, "secretName": "fb-secret"}}
TOOL_GROUP_KEYS = {"zos": "ZOS_TOOL_GROUPS", "splunk": "SPLUNK_TOOL_GROUPS", "gitlab": "GITLAB_TOOL_GROUPS"}


def _live_source_values() -> dict:
    """What every live source needs beside its own block: the groups that may use it (here every
    sign-in and admin role of OWUI_ON, and the gateways' own group) and the signed group statement."""
    return {"tunables": {"agent": dict.fromkeys(TOOL_GROUP_KEYS.values(), "staff,docs-admins,docs-owners,team-example")},
            "groupStatement": {"secretName": "rag-group-statement"}}


@pytest.mark.parametrize(("values", "grace"), [
    pytest.param({"requestDeadlineSeconds": 120}, 150, id="shorter-turn"),
    pytest.param({"requestDeadlineSeconds": 0, "route": {"timeoutSeconds": 400}}, 430, id="no-deadline"),
    # ADR-0017 D6: with the paced check the mode's own deadline may pass 299 s, up to the second below the route's cut.
    pytest.param({"route": {"timeoutSeconds": 600}, "toolResearch": {"splunk": {"pacedCheck": True}},
                  "tunables": {"agent": {"TOOL_RESEARCH_DEADLINE_S": 599.5}}}, 630, id="longer-tool-research"),
])
def test_agent_pod_outlives_its_longest_turn(values, grace):
    agent = run_new_template(values)["Deployment", "rag-agent"]
    spec = agent["spec"]
    if "tunables" in values:
        told = env_map(agent)
        assert (told["TOOL_RESEARCH_DEADLINE_S"]["value"], told["TOOL_RESEARCH_SPLUNK_PACED_CHECK"]["value"]) == ("599.5", "true")
    assert spec["template"]["spec"]["terminationGracePeriodSeconds"] == grace
    # Where a quota lets a new pod start only after an old one, that wait is progress, not a failure.
    assert spec["progressDeadlineSeconds"] == grace + 300


def _settings(monkeypatch, docs):
    """The agent's settings as the rendered pod's plain variables make them."""
    from rosetta.config import Settings

    with monkeypatch.context() as pod:
        for name, entry in env_map(docs["Deployment", "rag-agent"]).items():
            if "value" in entry:
                pod.setenv(name, entry["value"])
        return Settings(_env_file=None)


def test_base_contract_with_independent_controls(monkeypatch):
    """Agent defaults, types, probes and read-only credentials. The agent renders alone: no Route reaches it, no
    sidecar runs beside it, and ingest is the operator's, so no Job renders. A key that is not set renders nothing."""
    new = run_new_template({})
    new_dep = new["Deployment", "rag-agent"]
    new_svc = new["Service", "rag-agent"]
    assert new_dep["spec"]["replicas"] == 3
    assert new_dep["metadata"]["namespace"] == "ns"
    assert new_svc["metadata"]["namespace"] == "ns"
    agent = container_map(new_dep)["agent"]
    assert agent["image"] == f"reg.internal/rosetta-agent:{IMAGE_SHA}"
    assert agent["imagePullPolicy"] == "IfNotPresent"
    assert new_svc["spec"]["type"] == "ClusterIP"
    assert new_svc["spec"]["selector"] == {"app": "rag-agent"}
    assert new_svc["spec"]["ports"] == [{"name": "http", "port": 8080, "targetPort": "http"}]
    assert agent["readinessProbe"]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert agent["livenessProbe"] == {
        "httpGet": {"path": "/livez", "port": "http"},
        "initialDelaySeconds": 5, "periodSeconds": 20, "timeoutSeconds": 3, "failureThreshold": 3}
    # Decision of 2026-12-23: a slow dependency keeps the pod ready; no startupProbe (docs/agent.md#readiness-time).
    assert agent["readinessProbe"] == {
        "httpGet": {"path": "/healthz", "port": "http"}, "initialDelaySeconds": 5, "periodSeconds": 10, "timeoutSeconds": 12}
    assert "startupProbe" not in agent
    # A turn may take 270 s: a pod that is stopped finishes it (docs/deploy.md#agent-shutdown).
    assert new_dep["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 300
    assert new_dep["spec"]["progressDeadlineSeconds"] == 600
    assert agent["lifecycle"] == {"preStop": {"exec": {"command": ["sleep", "5"]}}}
    assert agent["resources"]["requests"] == {"cpu": "250m", "memory": "512Mi"}
    assert agent["resources"]["limits"] == {"cpu": "2", "memory": "2Gi"}
    new_env = env_map(new_dep)
    expected_scalars = {
        "QDRANT_URL": "http://qdrant:6333",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "EMBED_MODEL": "embed-model",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "LLM_BASE_URL": "",
        "LLM_MODEL_REASONING": "",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://openobserve:5080/api/default",
        "IMAGE_SHA": IMAGE_SHA,
        "OTEL_DEPLOYMENT_ENVIRONMENT": "",
        "METRICS_ENABLED": "false",
        "RERANK_ENABLED": "false",
        "RERANK_BASE_URL": "",
        "RERANK_MODEL": "BAAI/bge-reranker-v2-m3",
        "RERANK_ENDPOINT_ORDER": "score_first",
        "LLM_REASONING_EFFORT_SIMPLE": "medium",  # chart default
        "LLM_REASONING_EFFORT_COMPLEX": "medium",
        "REQUEST_DEADLINE_S": "270",  # chart default
        "REQUEST_MAX_CONCURRENT": "4",
        "REQUEST_QUEUE_MAX": "4",
        "REQUEST_QUEUE_WAIT_S": "30",
        "REQUEST_MAX_BODY_BYTES": "25165824",  # chart default
        "REQUEST_BODY_BUDGET_BYTES": "134217728",
        "MALLOC_ARENA_MAX": "2",
        "MALLOC_TRIM_THRESHOLD_": "131072",
        "MALLOC_MMAP_THRESHOLD_": "131072",
    }
    assert {key: env["value"] for key, env in new_env.items() if "value" in env} == expected_scalars
    assert set(new_env) == set(expected_scalars) | {"QDRANT_API_KEY", "OTEL_EXPORTER_OTLP_HEADERS"}
    assert new_env["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"] == {"key": "read-only-api-key", "name": "qdrant-apikey"}
    # What the shipped numbers change against the application's own defaults.
    assert [line for line in _settings(monkeypatch, new).away_from_default() if "=" in line] == [
        "DENSE_DIM=768", "REQUEST_MAX_CONCURRENT=4", "REQUEST_QUEUE_MAX=4", "REQUEST_QUEUE_WAIT_S=30.0", "REQUEST_DEADLINE_S=270.0"]
    pod = new_dep["spec"]["template"]["spec"]
    assert pod["imagePullSecrets"] == [] and "serviceAccountName" not in pod
    assert list(container_map(new_dep)) == ["agent"]
    assert not {kind for kind, _ in new} & {"Route", "ServiceAccount", "ServiceMonitor", "StatefulSet", "Job"}
    assert "helm.sh/hook" not in json.dumps(list(new.values()))


def test_operator_names_and_addresses_reach_the_agent():
    sha = "b" * 40
    new = run_new_template({
        "_namespace": "custom-ns",
        "images": {"agent": {"repository": "other.example/rr/rosetta-agent", "tag": sha}},
        "pullSecret": {"name": "ghcr-pull"},
        "gateway": {"apiKeySecretName": "gw-keys"},
        "tracing": {"enabled": False, "endpoint": "", "serviceName": "my-rag-prod"},
        "models": {"rerank": {"enabled": True, "baseUrl": "http://rerank:8002/v1", "model": "my-reranker",
                              "endpointOrder": "rerank_first"}},
    })
    deployment = new["Deployment", "rag-agent"]
    assert deployment["metadata"]["namespace"] == "custom-ns"
    assert container_map(deployment)["agent"]["image"] == f"other.example/rr/rosetta-agent:{sha}"
    assert deployment["spec"]["template"]["spec"]["imagePullSecrets"] == [{"name": "ghcr-pull"}]
    env = env_map(deployment)
    expected = {
        "OTEL_SERVICE_NAME": "my-rag-prod",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "",
        "RERANK_ENABLED": "true",
        "RERANK_BASE_URL": "http://rerank:8002/v1",
        "RERANK_MODEL": "my-reranker",
        "RERANK_ENDPOINT_ORDER": "rerank_first",
    }
    assert {name: env[name]["value"] for name in expected} == expected
    for name, key in (("LLM_API_KEY", "llm-api-key"), ("EMBED_API_KEY", "embed-api-key"),
                      ("RERANK_API_KEY", "rerank-api-key")):
        assert env[name]["valueFrom"]["secretKeyRef"] == {"key": key, "name": "gw-keys"}
    assert not [key for key in new if "openobserve" in key[1] or "otelcol" in key[1]]


def test_operator_numbers_stay_whole_and_only_ingest_learns_the_peers():
    """A tag of digits stays text. Reranking without an address renders it empty: HttpReranker then falls back to
    the embedding URL (retrieve/rerank.py), so the chart must not refuse it. Without admission the queue wait may
    be taken away with a null, and so may a container's CPU limit."""
    sha, peers, retired = "0" * 40, " http://peer-0:6333,\n\thttp://peer-1:6333 ", "SA22-0000-00@ibm|zos|2.5|abc"
    new = run_new_template({
        "images": {"agent": {"tag": sha}, "ingest": {"tag": sha}},
        "models": {"embedding": {"dimension": 8192}, "rerank": {"enabled": True, "baseUrl": ""}},
        "requestMaxConcurrent": 0, "requestQueueWaitSeconds": None, "resources": {"agent": {"limits": {"cpu": None}}},
        "ingest": {"enabled": True, "corpusPVC": "corpus", "workers": 64, "peerUrls": peers,
                   "retireDocs": [retired], "authorizeFromCatalog": True},
    })
    agent, job = env_map(new["Deployment", "rag-agent"]), new["Job", "ingest"]
    ingest = ingest_env_map(job)
    assert agent["IMAGE_SHA"]["value"] == ingest["IMAGE_SHA"]["value"] == sha
    assert (agent["DENSE_DIM"]["value"], ingest["INGEST_WORKERS"]["value"]) == ("8192", "64")
    assert (agent["RERANK_ENABLED"]["value"], agent["RERANK_BASE_URL"]["value"]) == ("true", "")
    assert agent["REQUEST_MAX_CONCURRENT"]["value"] == "0" and "REQUEST_QUEUE_WAIT_S" not in agent
    assert container_map(new["Deployment", "rag-agent"])["agent"]["resources"]["limits"] == {"memory": "2Gi"}
    assert ingest["QDRANT_PEER_URLS"]["value"] == peers and "QDRANT_PEER_URLS" not in agent
    assert container_map(job)["ingest"]["args"][-3:] == ["--retire-doc", retired, "--authorize-from-catalog"]


def test_ingest_job_contract_normal():
    """Private parse copies land on the sized work claim, never the node's /tmp or the read-only corpus."""
    new = run_new_job_only({"ingest": {"corpusPVC": "corpus-pvc"}})
    new_job = new["Job", "ingest"]
    new_c = container_map(new_job)["ingest"]
    assert new_c["image"] == f"reg.internal/rosetta-ingest:{IMAGE_SHA}"
    assert new_c["args"] == ["--src", "/corpus", "--progress", "/work/inventory.jsonl"]
    assert new_c["resources"] == {
        "requests": {"cpu": "4", "memory": "8Gi"},
        "limits": {"cpu": "16", "memory": "32Gi"},
    }
    assert new_c["volumeMounts"] == [
        {"name": "tmp", "mountPath": "/tmp"},
        {"name": "corpus", "mountPath": "/corpus", "readOnly": True},
        {"name": "work", "mountPath": "/work"},
    ]
    new_env = ingest_env_map(new_job)
    expected_scalars = {
        "QDRANT_URL": "http://qdrant:6333",
        "QDRANT_COLLECTION": "mainframe_manuals",
        "QDRANT_SHARD_NUMBER": "6",
        "QDRANT_REPLICATION_FACTOR": "3",
        "QDRANT_WRITE_CONSISTENCY_FACTOR": "2",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "EMBED_MODEL": "embed-model",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "IMAGE_SHA": IMAGE_SHA,
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://openobserve:5080/api/default",
        "OTEL_SERVICE_NAME": "rosetta-ingest",
        "OTEL_DEPLOYMENT_ENVIRONMENT": "",
        "INGEST_WORKERS": "4",
        "INGEST_PARSE_TMP_DIR": "/work/parse-tmp",
        "CONTEXTUAL_EMBED_ENABLED": "false",
        "CONTEXT_LLM_BASE_URL": "",
        "CONTEXT_LLM_MODEL": "",
    }
    assert {key: env["value"] for key, env in new_env.items() if "value" in env} == expected_scalars
    assert set(new_env) == set(expected_scalars) | {"QDRANT_API_KEY", "OTEL_EXPORTER_OTLP_HEADERS"}
    assert new_env["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"] == {
        "name": "qdrant-apikey",
        "key": "api-key",
    }
    vols = {v["name"]: v for v in new_job["spec"]["template"]["spec"]["volumes"]}
    assert vols["corpus"] == {
        "name": "corpus",
        "persistentVolumeClaim": {"claimName": "corpus-pvc", "readOnly": True},
    }
    assert vols["work"] == {"name": "work", "persistentVolumeClaim": {"claimName": "ingest-work"}}


def test_ingest_job_contract_maintenance_with_tricky_revision():
    tricky = "SA22-7777-01@vendor|product with spaces #2|v1|abc123 & more"
    job = run_new_job_only({
        "ingest": {"corpusPVC": "corpus-pvc", "reingest": True, "retireDocs": ["SA22-0000-00", tricky]},
        "gateway": {"apiKeySecretName": "gw-keys", "caConfigMapName": "gw-ca"},
    })["Job", "ingest"]
    assert container_map(job)["ingest"]["args"] == [
        "--src", "/corpus", "--progress", "/work/inventory.jsonl", "--reingest",
        "--retire-doc", "SA22-0000-00", "--retire-doc", tricky]
    env = ingest_env_map(job)
    for name, key in (("EMBED_API_KEY", "embed-api-key"), ("CONTEXT_LLM_API_KEY", "context-llm-api-key")):
        assert env[name]["valueFrom"]["secretKeyRef"] == {"name": "gw-keys", "key": key}
    assert not {"LLM_API_KEY", "RERANK_API_KEY"} & set(env)
    assert env["SSL_CERT_FILE"]["value"] == "/etc/gateway-ca/ca-bundle.crt"


def test_the_chart_owns_no_qdrant_no_hook_and_ships_no_public_registry_or_key():
    templates = {path.name: path.read_text() for path in (CHART / "templates").glob("*.yaml")}
    # Qdrant's StatefulSet is the vendored chart's.
    assert [name for name, text in templates.items() if "kind: StatefulSet" in text] == ["feedback-statefulset.yaml"]
    assert not [name for name, text in templates.items() if "helm.sh/hook" in text or "ghcr.io" in text]
    assert "sk-" not in (CHART / "values.yaml").read_text()


# Every optional key: the pod's variable, and its values over the renders. No two switches share a pattern, so two
# swapped names show.
OPTIONAL_KEYS = {
    "requestDeadlineSeconds": ("REQUEST_DEADLINE_S", 290, 0),
    "requestMaxConcurrent": ("REQUEST_MAX_CONCURRENT", 8, 0),
    "requestQueueMax": ("REQUEST_QUEUE_MAX", 3, 0),
    "requestQueueWaitSeconds": ("REQUEST_QUEUE_WAIT_S", 2.5, 0),
    "requestMaxBodyBytes": ("REQUEST_MAX_BODY_BYTES", 268435456, 1048576),
    "requestBodyBudgetBytes": ("REQUEST_BODY_BUDGET_BYTES", 4294967296, 1048576),
    **{f"models.reasoning.{key}": row for key, row in {
        "maxModelLen": ("LLM_MAX_MODEL_LEN", 1048576, 131072),
        "reservedOutputTokens": ("LLM_RESERVED_OUTPUT_TOKENS", 128, 4096),
        "thinkingReserveTokensSimple": ("LLM_THINKING_RESERVE_TOKENS_SIMPLE", 0, 2048),
        "thinkingReserveTokensComplex": ("LLM_THINKING_RESERVE_TOKENS_COMPLEX", 65536, 0),
        "reasoningEfforts": ("LLM_REASONING_EFFORTS", "low,medium,xhigh", "low,high"),
        "reasoningEffortSimple": ("LLM_REASONING_EFFORT_SIMPLE", "medium", "low"),
        "reasoningEffortComplex": ("LLM_REASONING_EFFORT_COMPLEX", "xhigh", "high"),
        "stream": ("LLM_STREAM", True, True, False),
        "effortTransport": ("LLM_EFFORT_TRANSPORT", "chat_template", "none"),
        "tokenCountSource": ("LLM_TOKEN_COUNT_SOURCE", "tokenize", "estimate"),
        "codingModeEnabled": ("ANSWER_CODING_MODE_ENABLED", False, True, False),
        "splModeEnabled": ("ANSWER_SPL_MODE_ENABLED", True, True, True),
        "chatImagesEnabled": ("CHAT_IMAGES_ENABLED", True, False, True),
        "imageTokenReserve": ("LLM_IMAGE_TOKEN_RESERVE", 8192, 256),
        "chatImageMaxBytes": ("CHAT_IMAGE_MAX_BYTES", 2097152, 20971520),
        "chatImageMaxCount": ("CHAT_IMAGE_MAX_COUNT", 2, 8),
        "chatImageMaxPixels": ("CHAT_IMAGE_MAX_PIXELS", 1048576, 33554432),
        "chatMaxTurns": ("CHAT_MAX_TURNS", 200, 1),
        "chatMaxPriorTurnChars": ("CHAT_MAX_PRIOR_TURN_CHARS", 4000, 200000),
        "followupAnchorEnabled": ("CHAT_FOLLOWUP_ANCHOR_ENABLED", False, False, True),
        "answerHitLimit": ("ANSWER_HIT_LIMIT", 16, 100),
        "retrieveMaxChunksPerDoc": ("RETRIEVE_MAX_CHUNKS_PER_DOC", 5, 1),
        "answerSelectEnabled": ("ANSWER_SELECT_ENABLED", False, True, True),
        "answerExpandEnabled": ("ANSWER_EXPAND_ENABLED", False, False, False),
        "researchModeEnabled": ("RESEARCH_MODE_ENABLED", True, False, False),
    }.items()},
}


@pytest.mark.parametrize(("turn", "transport", "extra"), [
    (0, "chat_template", {"top_k": 20, "stop": ["</done>", "a\"b"], "chat_template_kwargs": {
        "enable_thinking": False, "nested": {"budget": 256, "ratio": 0.5, "none": None}}}),
    # A fixed template effort is accepted only when no effort is sent.
    (1, "none", {"chat_template_kwargs": {"reasoning_effort": "minimal"}}),
    (2, "chat_template", {"top_k": 1}),
], ids=["first", "second", "third"])
def test_every_optional_key_reaches_the_agents_settings(monkeypatch, turn, transport, extra):
    """Chart value -> pod variable -> Settings. A false or a zero is a value and no missing key, a whole number never
    turns into an exponent, and the request arguments arrive as the same object."""
    wanted = {path: values[turn % len(values)] for path, (_, *values) in OPTIONAL_KEYS.items()}
    values = {"models": {"reasoning": {"extraBody": extra}}}
    for path, value in wanted.items():
        set_path(values, path, value)
    docs = run_new_template(values)
    pod, settings = env_map(docs["Deployment", "rag-agent"]), _settings(monkeypatch, docs)
    assert not [path for path, row in OPTIONAL_KEYS.items() if row[0] not in pod]
    assert {path: getattr(settings, row[0].lower()) for path, row in OPTIONAL_KEYS.items()} == wanted
    arguments = settings.model_request_args()
    assert (arguments.extra_body, arguments.effort_transport) == (extra, transport)
    assert not [name for _, name in docs if name.startswith("rag-openwebui")]  # images and research stay the agent's


def test_the_schema_takes_exactly_what_the_agents_settings_take():
    from scripts.airgap import model_config

    from rosetta import model_args
    from rosetta.config import TOKEN_COUNT_SOURCES, Settings

    schema = json.loads((CHART / "values.schema.json").read_text())["properties"]
    reasoning = schema["models"]["properties"]["reasoning"]["properties"]
    rules = {**schema, **{f"models.reasoning.{key}": rule for key, rule in reasoning.items()}}
    others = {"baseUrl", "model", "modelId", "otherModels", "levels", "menu", "extraBody"}
    assert {path.rpartition(".")[2] for path in OPTIONAL_KEYS if "." in path} == set(reasoning) - others
    for path, (variable, *_) in OPTIONAL_KEYS.items():
        if rules[path]["type"] == "integer":
            bounds = {type(rule).__name__: rule for rule in Settings.model_fields[variable.lower()].metadata}
            assert (rules[path]["minimum"], rules[path]["maximum"]) == (bounds["Ge"].ge, bounds["Le"].le), path
    for key, low, high in model_config.REASONING_INTEGER_FIELDS.values():
        assert (low, high) == (reasoning[key]["minimum"], reasoning[key]["maximum"]), key
    assert tuple(reasoning["tokenCountSource"]["enum"]) == TOKEN_COUNT_SOURCES
    assert tuple(reasoning["effortTransport"]["enum"]) == model_args.EFFORT_TRANSPORTS
    assert set(reasoning["extraBody"]["propertyNames"]["not"]["enum"]) == {
        *model_args.PROTECTED_BODY_KEYS, *model_args.OWNED_BODY_KEYS}


def _hardening_violations(pod_spec: dict) -> list[str]:
    """Pod/container hardening that must not depend on restricted-v2 alone; fixed
    identities stay forbidden (OpenShift assigns UID/GID/fsGroup)."""
    problems = []
    pod_sc = pod_spec.get("securityContext") or {}
    if pod_sc.get("runAsNonRoot") is not True:
        problems.append("pod runAsNonRoot")
    if (pod_sc.get("seccompProfile") or {}).get("type") != "RuntimeDefault":
        problems.append("pod seccompProfile")
    for key in ("runAsUser", "runAsGroup", "fsGroup"):
        if key in pod_sc:
            problems.append(f"pod {key} set")
    for c in pod_spec.get("initContainers", []) + pod_spec["containers"]:
        sc = c.get("securityContext") or {}
        if sc.get("allowPrivilegeEscalation") is not False:
            problems.append(f"{c['name']} allowPrivilegeEscalation")
        if (sc.get("capabilities") or {}).get("drop") != ["ALL"]:
            problems.append(f"{c['name']} capabilities.drop")
        for key in ("runAsUser", "runAsGroup"):
            if key in sc:
                problems.append(f"{c['name']} {key} set")
    return problems


def test_every_rendered_pod_is_hardened_without_fixed_identities():
    docs = run_new_template(
        {
            "ingest": {"enabled": True, "corpusPVC": "corpus-pvc"},
            "siteEval": {"enabled": True},
            **FEEDBACK_ON,
        }
    )
    # Every workload kind that carries a PodSpec, so a new kind cannot escape.
    pods = {
        key: _pod_spec(doc)
        for key, doc in docs.items()
        if key[0] in ("Deployment", "StatefulSet", "Job", "DaemonSet", "CronJob")
    }
    assert set(pods) == {
        ("Deployment", "rag-agent"),
        ("Deployment", "openobserve"),
        ("StatefulSet", "rag-feedback"),
        ("Job", "ingest"),
        ("CronJob", "rag-site-eval"),
    }
    assert pods["StatefulSet", "rag-feedback"]["automountServiceAccountToken"] is False
    assert {c['name'] for c in pods['Deployment', 'rag-agent']['containers']} == {'agent'}
    for key, pod in pods.items():
        assert _hardening_violations(pod) == [], key


def test_no_workload_automounts_a_service_account_token():
    """Pods with no Kubernetes API use mount no token; no sidecar needs one (ADR-0018)."""
    extra = {
        "ingest": {"enabled": True, "corpusPVC": "corpus-pvc"},
        "metrics": {"enabled": True},
        "siteEval": {"enabled": True},
        **FEEDBACK_ON,
    }
    docs = run_new_template(extra)
    pods = {
        key: _pod_spec(doc)
        for key, doc in docs.items()
        if key[0] in ("Deployment", "StatefulSet", "Job", "DaemonSet", "CronJob")
    }
    assert {k[1] for k in pods} >= {"rag-agent", "openobserve", "otelcol", "ingest", "rag-feedback",
                                    "rag-site-eval"}
    for key, pod in pods.items():
        assert pod.get("automountServiceAccountToken") is False, key
    sa_path = "/var/run/secrets/kubernetes.io/serviceaccount"
    mounting = {
        c["name"]
        for pod in pods.values()
        for c in pod["containers"] + pod.get("initContainers", [])
        for m in c.get("volumeMounts", [])
        if m["mountPath"] == sa_path
    }
    assert mounting == set()
    assert "serviceAccountName" not in pods["Deployment", "rag-agent"]


def _assert_app_read_only_paths(pod, container_name, writable_paths):
    container = next(c for c in pod["containers"] if c["name"] == container_name)
    assert container["securityContext"].get("readOnlyRootFilesystem") is True, (
        f"{container_name} readOnlyRootFilesystem"
    )
    mounts = {mount["mountPath"]: mount for mount in container.get("volumeMounts", [])}
    actual_writable = {path for path, mount in mounts.items() if not mount.get("readOnly", False)}
    assert actual_writable == writable_paths, f"{container_name} writable paths"
    volumes = {volume["name"]: volume for volume in pod["volumes"]}
    assert volumes[mounts["/tmp"]["name"]] == {"name": mounts["/tmp"]["name"], "emptyDir": {}}
    if container_name == "feedback":
        assert volumes[mounts['/data']['name']]['persistentVolumeClaim'] == {'claimName': 'rag-feedback-data'}
    if container_name == "site-eval":
        assert volumes[mounts["/lab"]["name"]]["persistentVolumeClaim"] == {"claimName": "rag-site-eval"}
    if container_name == "ingest":
        assert mounts["/corpus"]["readOnly"] is True
        assert volumes[mounts["/work"]["name"]]["persistentVolumeClaim"] == {"claimName": "ingest-work"}


def test_app_read_only_roots_keep_only_declared_writable_paths():
    """Baked source/weights stay read-only; temporary/work writes have mounts. Chart
    boundary only: whether the paths cover runtime writes is image evidence."""
    extras = {"gateway": {"caConfigMapName": "model-ca"}, **FEEDBACK_ON}
    docs = run_new_template({**extras, "ingest": {"enabled": True, "corpusPVC": "corpus-pvc"},
                             "siteEval": {"enabled": True}})
    for key, container_name, writable_paths in (
        (("Deployment", "rag-agent"), "agent", {"/tmp"}),
        (("Job", "ingest"), "ingest", {"/tmp", "/work"}),
        (("StatefulSet", "rag-feedback"), "feedback", {"/tmp", "/data"}),
        (("CronJob", "rag-site-eval"), "site-eval", {"/tmp", "/lab"}),
    ):
        pod = _pod_spec(docs[key])
        _assert_app_read_only_paths(pod, container_name, writable_paths)


def test_verified_digest_renders_images_by_digest_keeping_tag_env():
    """A digest makes the pod image repository@digest; the SHA tag
    stays only the informational release identity (GIT_SHA-style env)."""
    digests = {k: "sha256:" + c * 64 for k, c in (("agent", "a"), ("openobserve", "b"))}
    extra = {"images": {k: {"digest": v} for k, v in digests.items()}}
    docs = run_new_template(extra)
    text = json.dumps(list(docs.values()), default=str)
    assert f"reg.internal/rosetta-agent@{digests['agent']}" in text
    assert f"reg.internal/openobserve/openobserve@{digests['openobserve']}" in text
    assert f"rosetta-agent:{IMAGE_SHA}" not in text
    assert env_map(docs[("Deployment", "rag-agent")])["IMAGE_SHA"]["value"] == IMAGE_SHA  # informational tag stays


# ------------------------------------------------- agent NetworkPolicy

POLICY_KEY = ("NetworkPolicy", "rag-agent-ingress")
QDRANT_POLICY_KEY = ("NetworkPolicy", "rag-qdrant-ingress")
ROUTER_LABEL = {"network.openshift.io/policy-group": "ingress"}
MONITORING_LABEL = {"network.openshift.io/policy-group": "monitoring"}
UWM_NAME = {"kubernetes.io/metadata.name": "openshift-user-workload-monitoring"}


def _policy_values(**extra):
    return dict(extra)


def policy_allows(policy, source_ns, ns_labels, port, pod_labels=None, release_ns="ns"):
    """Independent model of NetworkPolicy ingress: may a pod of `source_ns` reach a pod of
    `release_ns` on TCP `port`? Peers in a rule are OR-ed and its ports must match; this
    checks the rendered meaning, not CNI enforcement."""
    pod_labels = pod_labels or {}
    for rule in policy["spec"]["ingress"]:
        if port not in {p["port"] for p in rule["ports"] if p["protocol"] == "TCP"}:
            continue
        for peer in rule["from"]:
            if set(peer) == {"podSelector"}:
                want = peer["podSelector"].get("matchLabels", {})
                if source_ns == release_ns and all(pod_labels.get(k) == v for k, v in want.items()):
                    return True
            elif set(peer) == {"namespaceSelector"}:
                want = peer["namespaceSelector"]["matchLabels"]
                if all(ns_labels.get(k) == v for k, v in want.items()):
                    return True
            else:
                raise AssertionError(f"unexpected peer shape: {peer}")
    return False


def _ns(name, **labels):
    return name, {"kubernetes.io/metadata.name": name, **labels}


def test_networkpolicy_default_on_is_agent_only_ingress_only():
    docs = run_new_template({"_namespace": "rag-ns"})
    policy = docs[POLICY_KEY]
    assert policy["apiVersion"] == "networking.k8s.io/v1"
    assert policy["metadata"]["namespace"] == "rag-ns"
    assert policy["spec"]["podSelector"] == {"matchLabels": {"app": "rag-agent"}}
    assert policy["spec"]["policyTypes"] == ["Ingress"]
    # Route off, metrics off: only same-namespace traffic to the HTTP port.
    assert policy["spec"]["ingress"] == [
        {"from": [{"podSelector": {}}], "ports": [{"protocol": "TCP", "port": 8080}]}
    ]
    assert {k for k in docs if k[0] == "NetworkPolicy"} == {
        POLICY_KEY, QDRANT_POLICY_KEY, ("NetworkPolicy", "openobserve-egress-deny")}
    # The selector is the Deployment's pod label, so Qdrant/OpenObserve/ingest are not selected.
    labels = docs["Deployment", "rag-agent"]["spec"]["template"]["metadata"]["labels"]
    assert labels == policy["spec"]["podSelector"]["matchLabels"]
    oo = docs["Deployment", "openobserve"]["spec"]["template"]["metadata"]["labels"]
    assert not set(policy["spec"]["podSelector"]["matchLabels"].items()) <= set(oo.items())


def test_networkpolicy_metrics_admits_monitoring_by_label_or_uwm_name():
    """The collector scrape is the same-namespace rule; monitoring is admitted on
    the HTTP port by label or by UWM name, keyed on exposition, not the monitor."""
    docs = run_new_template({"metrics": {"enabled": True}})
    monitor = docs["ServiceMonitor", "rag-agent"]["spec"]
    assert monitor["selector"] == {"matchLabels": {"app": "rag-agent"}}
    assert monitor["endpoints"] == [{"port": "http", "path": "/metrics", "interval": "30s", "scrapeTimeout": "10s"}]
    policy = docs[POLICY_KEY]
    assert policy["spec"]["ingress"] == [
        {"from": [{"podSelector": {}}],
         "ports": [{"protocol": "TCP", "port": 8080}]},
        {"from": [{"namespaceSelector": {"matchLabels": MONITORING_LABEL}},
                  {"namespaceSelector": {"matchLabels": UWM_NAME}}],
         "ports": [{"protocol": "TCP", "port": 8080}]},
    ]
    Scraped = run_new_template({"metrics": {"enabled": True, "serviceMonitor": {"enabled": False}}})
    assert ("ServiceMonitor", "rag-agent") not in Scraped
    assert env_map(Scraped["Deployment", "rag-agent"])["METRICS_ENABLED"]["value"] == "true"
    assert Scraped[POLICY_KEY]["spec"]["ingress"] == policy["spec"]["ingress"]


def test_networkpolicy_allowed_namespaces_reach_http_only():
    names = ["mcp", "tools-1"]
    policy = run_new_template(_policy_values(networkPolicy={'allowedNamespaces': names}))[POLICY_KEY]
    assert policy["spec"]["ingress"][-1] == {
        "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": n}}}
                 for n in names],
        "ports": [{"protocol": "TCP", "port": 8080}],
    }


def test_networkpolicy_semantics_for_the_documented_counterexamples():
    policy = run_new_template(_policy_values(
        metrics={"enabled": True}, networkPolicy={"allowedNamespaces": ["mcp"]}))[POLICY_KEY]
    router = _ns("openshift-ingress", **ROUTER_LABEL)
    monitoring = _ns("openshift-monitoring", **MONITORING_LABEL)
    uwm = _ns("openshift-user-workload-monitoring")  # admitted by name, no label needed
    mcp = _ns("mcp")
    stranger = _ns("someone-else")
    here = ("ns", {"kubernetes.io/metadata.name": "ns"})
    # No Route reaches the agent (ADR-0018): the router is denied on every port.
    assert not policy_allows(policy, *router, 8080)
    assert not policy_allows(policy, *router, 8443)
    # Monitoring scrapes /metrics on 8080 only.
    for source in (monitoring, uwm):
        assert policy_allows(policy, *source, 8080)
        assert not policy_allows(policy, *source, 8443)
    # Same-namespace consumers reach the HTTP port; the retired OAuth port is closed.
    assert policy_allows(policy, *here, 8080)
    assert not policy_allows(policy, *here, 8443)
    # An allowed namespace reaches the HTTP port only.
    assert policy_allows(policy, *mcp, 8080)
    assert not policy_allows(policy, *mcp, 8443)
    # Any other namespace is denied on both ports.
    assert not policy_allows(policy, *stranger, 8080)
    assert not policy_allows(policy, *stranger, 8443)


def test_networkpolicy_disabled_renders_nothing_and_leaves_the_rest_unchanged():
    on = run_new_template(_policy_values(metrics={"enabled": True}))
    off = run_new_template(_policy_values(metrics={'enabled': True}, networkPolicy={'enabled': False}))
    policies = {POLICY_KEY, QDRANT_POLICY_KEY}
    assert policies <= set(on) and not policies & set(off)
    # OpenObserve's policy keeps its egress half.
    backend = on["NetworkPolicy", "openobserve-egress-deny"]["spec"]
    del backend["ingress"]
    backend["policyTypes"].remove("Ingress")
    assert {k: v for k, v in on.items() if k not in policies} == off


def _pod_labels(docs):
    """(labels, whether a container is given a Qdrant address) of every pod template in a render."""
    for (kind, name), doc in docs.items():
        spec = doc.get("spec") or {}
        template = (spec.get("jobTemplate") or {}).get("spec", spec).get("template")
        if template:
            env = {e["name"] for c in template["spec"]["containers"] for e in c.get("env") or []}
            yield f"{kind}/{name}", template["metadata"]["labels"], "QDRANT_URL" in env


def test_qdrant_policy_admits_exactly_the_qdrant_clients_and_the_peers():
    """Every pod the chart gives a Qdrant address reaches the client ports, no other pod does, and the
    peer port, which asks for no key, is open to the peers alone. The Qdrant pods come from the vendored
    chart under a release name of the site's own."""
    release = {"qdrantRelease": "corpus-qdrant"}
    docs = run_new_template({**release, "metrics": {"enabled": True}, "siteEval": {"enabled": True}, **FEEDBACK_ON})
    policy = docs[QDRANT_POLICY_KEY]
    pods = [*_pod_labels(docs), *_pod_labels(run_new_job_only({**release, "ingest": {"corpusPVC": "corpus"}})),
            *_pod_labels(run_new_template({**release, "ingest": {"generations": {"args": ["list"]}}}))]
    assert {name for name, _, client in pods if client} == {
        "Deployment/rag-agent", "Job/ingest", "Job/generations", "CronJob/rag-site-eval"}
    assert {name for name, _, client in pods if not client} == {
        "Deployment/openobserve", "Deployment/otelcol", "StatefulSet/rag-feedback"}
    here, stranger = _ns("ns"), _ns("someone-else")
    for name, labels, client in pods:
        reached = [port for port in (6333, 6334, 6335) if policy_allows(policy, *here, port, labels)]
        assert reached == ([6333, 6334] if client else []), name
        assert not any(policy_allows(policy, *stranger, port, labels) for port in (6333, 6334, 6335)), name

    r = run(["helm", "template", release["qdrantRelease"], str(next(REPO.glob("charts/qdrant-*.tgz"))),
             "-f", str(REPO / "charts/qdrant-openshift.values.yaml")], cwd=REPO)
    assert r.returncode == 0, r.stderr
    (qdrant,) = [d for d in yaml.safe_load_all(r.stdout) if d and d["kind"] == "StatefulSet"]
    peer = qdrant["spec"]["template"]["metadata"]["labels"]
    assert policy["spec"]["policyTypes"] == ["Ingress"]
    assert policy["spec"]["podSelector"]["matchLabels"].items() <= peer.items()
    # 6333 too: a shard transfer by snapshot downloads from the sending peer over REST.
    assert [port for port in (6333, 6334, 6335) if policy_allows(policy, *here, port, peer)] == [6333, 6335]
    assert not policy_allows(policy, *stranger, 6335, peer)
    another = {**peer, "app.kubernetes.io/instance": "another-qdrant"}
    assert not policy["spec"]["podSelector"]["matchLabels"].items() <= another.items()
    assert not policy_allows(policy, *here, 6335, another)


def test_the_isolation_lane_carries_the_charts_policies_and_the_vendored_labels():
    """The Kind lane of the workspace isolation proof has no helm, so it holds copies."""
    from tests.test_isolation_proof import lane_release

    docs, lane = run_new_template({}), lane_release()
    for key in (POLICY_KEY, QDRANT_POLICY_KEY):
        assert lane[key]["spec"] == docs[key]["spec"], key
    r = run(["helm", "template", "qdrant", str(next(REPO.glob("charts/qdrant-*.tgz"))),
             "-f", str(REPO / "charts/qdrant-openshift.values.yaml")], cwd=REPO)
    assert r.returncode == 0, r.stderr
    (qdrant,) = [d for d in yaml.safe_load_all(r.stdout) if d and d["kind"] == "StatefulSet"]
    assert (lane["Deployment", "qdrant"]["spec"]["template"]["metadata"]["labels"]
            == qdrant["spec"]["template"]["metadata"]["labels"])


def test_generations_mode_renders_data_disposal_arguments_one_per_item():
    args = ["dispose", "--progress", "/work/inventory.jsonl", "--build-id", "aaaaaaaa-0000-4000-8000-000000000001",
            "--execute", "--plan-digest", "ab" * 32, "--recovery-ref", "CHG-1373", "--operator", "site-op",
            "--readers-stopped", "2026-12-02T10:00:00Z"]
    values = base_values()
    values["ingest"].update({"generations": {"args": args}})
    r = _helm_template_with_values(values)
    assert r.returncode == 0, r.stderr
    job = next(d for d in yaml.safe_load_all(r.stdout) if d and d.get("kind") == "Job")
    assert job["metadata"]["name"] == "generations" and job["spec"]["backoffLimit"] == 0
    container = job["spec"]["template"]["spec"]["containers"][0]
    assert container["command"] == ["python3", "-m", "rosetta.ingest.generations"]
    assert container["args"] == args


# ------------------------------------------------ feedback service

FEEDBACK_KEYS = [
    ("StatefulSet", "rag-feedback"), ("PersistentVolumeClaim", "rag-feedback-data"),
    ("Service", "rag-feedback"), ("NetworkPolicy", "rag-feedback-ingress"),
]
FEEDBACK_POLICY = ("NetworkPolicy", "rag-feedback-ingress")


def test_feedback_off_by_default_renders_nothing_and_changes_nothing():
    """Default off: no feedback object, no FEEDBACK_* on the agent, and an
    explicit enabled=false renders exactly the default (byte-identical)."""
    default = run_new_template({})
    assert not [k for k in default if "feedback" in k[1]]
    # Helm prunes workload, Service, policy and monitor; the claim's keep policy
    # is what retains it across the disable.
    assert not [n for n in env_map(default["Deployment", "rag-agent"]) if n.startswith("FEEDBACK")]
    assert run_new_template({"feedback": {"enabled": False}}) == default
    # Settings made while disabled do not leak a thing into the render.
    assert run_new_template({"feedback": {"enabled": False, "secretName": "x", "storageSize": "1Ti"}}) == default
    # Metrics on must not pull a feedback object in: the guard is feedback.enabled,
    # never metrics.enabled.
    assert not [k for k in run_new_template({"metrics": {"enabled": True}}) if "feedback" in k[1]]
    raw = _helm_template_with_values(base_values())
    assert "rag-feedback" not in raw.stdout and "FEEDBACK" not in raw.stdout


def test_feedback_enabled_workload_contract():
    docs = run_new_template({**FEEDBACK_ON, "_namespace": "rag-ns"})
    assert {k for k in docs if "feedback" in k[1]} == set(FEEDBACK_KEYS)
    sts = docs["StatefulSet", "rag-feedback"]
    assert sts["metadata"]["namespace"] == "rag-ns"
    spec = sts["spec"]
    # Single writer: one replica, ordered, selector = pod label = Service/policy selector.
    assert spec["replicas"] == 1 and spec["podManagementPolicy"] == "OrderedReady"
    assert spec["serviceName"] == "rag-feedback"
    assert spec["selector"]["matchLabels"] == {"app": "rag-feedback"}
    assert spec["template"]["metadata"]["labels"] == {"app": "rag-feedback"}
    assert "volumeClaimTemplates" not in spec  # standalone, kept claim
    container = container_map(sts)["feedback"]
    assert list(container_map(sts)) == ["feedback"]
    # The existing agent image, started through the service entry point with
    # exactly one uvicorn worker (no --workers).
    assert container["image"] == f"reg.internal/rosetta-agent:{IMAGE_SHA}"
    assert container["command"] == ["python3", "-m", "uvicorn"]
    assert container["args"] == ["--factory", "rosetta.feedback.service:app_from_env",
                                 "--host", "0.0.0.0", "--port", "8080"]
    env = env_map(sts, "feedback")
    # Exactly this env set (no Qdrant, model, gateway or OTLP settings, and no
    # FEEDBACK_ENABLED, which is the agent's client switch).
    assert set(env) == {"FEEDBACK_STORE_PATH", "FEEDBACK_RETENTION_DAYS", "METRICS_ENABLED",
                        "FEEDBACK_SERVICE_TOKEN"}
    assert {k: v["value"] for k, v in env.items() if "value" in v} == {
        "FEEDBACK_STORE_PATH": "/data/feedback.sqlite3", "FEEDBACK_RETENTION_DAYS": "180",
        "METRICS_ENABLED": "false"}
    assert env["FEEDBACK_SERVICE_TOKEN"]["valueFrom"]["secretKeyRef"] == {
        "key": "service-token", "name": "fb-secret"}
    assert container["readinessProbe"]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert container["livenessProbe"]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert container["livenessProbe"]["failureThreshold"] == 6
    assert container["resources"] == {"requests": {"cpu": "50m", "memory": "64Mi"},
                                      "limits": {"cpu": "250m", "memory": "256Mi"}}
    assert spec["template"]["spec"]["imagePullSecrets"] == []
    assert "serviceAccountName" not in spec["template"]["spec"]


def test_feedback_claim_service_and_agent_wiring():
    docs = run_new_template({"feedback": {**FEEDBACK_ON["feedback"], "storageSize": "20Gi",
                                          "retentionDays": 30},
                             "storage": {"className": "fast-block"}, "metrics": {"enabled": True}})
    pvc = docs["PersistentVolumeClaim", "rag-feedback-data"]
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    assert pvc["spec"] == {"accessModes": ["ReadWriteOnce"], "storageClassName": "fast-block",
                           "resources": {"requests": {"storage": "20Gi"}}}
    env = env_map(docs["StatefulSet", "rag-feedback"], "feedback")
    assert env["FEEDBACK_RETENTION_DAYS"]["value"] == "30" and env["METRICS_ENABLED"]["value"] == "true"
    svc = docs["Service", "rag-feedback"]
    assert svc["spec"]["type"] == "ClusterIP" and svc["spec"]["selector"] == {"app": "rag-feedback"}
    assert svc["spec"]["ports"] == [{"name": "http", "port": 8080, "targetPort": "http"}]
    assert not [k for k in docs if k[0] in ("Route", "Ingress")]
    # The agent reaches the Service by short name with the same Secret key.
    agent = env_map(docs["Deployment", "rag-agent"])
    assert agent["FEEDBACK_ENABLED"]["value"] == "true"
    assert agent["FEEDBACK_URL"]["value"] == "http://rag-feedback:8080"
    assert agent["FEEDBACK_API_KEY"]["valueFrom"]["secretKeyRef"] == {
        "key": "service-token", "name": "fb-secret"}
    claim = docs["StatefulSet", "rag-feedback"]["spec"]["template"]["spec"]["volumes"]
    assert {"name": "data", "persistentVolumeClaim": {"claimName": "rag-feedback-data"}} in claim


def test_feedback_pod_holds_no_credential_other_than_its_own_token():
    docs = run_new_template({**FEEDBACK_ON, "gateway": {"apiKeySecretName": "gw-keys"},
                             "tracing": {"deploymentEnvironment": "prod"}})
    text = json.dumps(docs["StatefulSet", "rag-feedback"])
    for forbidden in ("QDRANT", "gw-keys", "LLM_", "EMBED_", "RERANK", "OTEL", "apikey"):
        assert forbidden not in text, forbidden
    assert text.count("secretKeyRef") == 1


def test_feedback_policy_admits_agent_pods_only_and_monitoring_only_with_metrics():
    docs = run_new_template({**FEEDBACK_ON, "networkPolicy": {"allowedNamespaces": ["mcp"]}})
    policy = docs[FEEDBACK_POLICY]
    assert policy["spec"]["podSelector"] == {"matchLabels": {"app": "rag-feedback"}}
    assert policy["spec"]["policyTypes"] == ["Ingress"]
    assert policy["spec"]["ingress"] == [
        {"from": [{"podSelector": {"matchLabels": {"app": "rag-agent"}}}],
         "ports": [{"protocol": "TCP", "port": 8080}]}]
    # The agent policy is unchanged by the feedback service and does not select it.
    assert docs[POLICY_KEY]["spec"]["podSelector"] == {"matchLabels": {"app": "rag-agent"}}
    with_metrics = run_new_template({**FEEDBACK_ON, "metrics": {"enabled": True}})[FEEDBACK_POLICY]
    assert with_metrics["spec"]["ingress"][1:] == [
        {"from": [{"podSelector": {"matchLabels": {"app": "otelcol"}}}],
         "ports": [{"protocol": "TCP", "port": 8080}]},
        {"from": [{"namespaceSelector": {"matchLabels": MONITORING_LABEL}},
                  {"namespaceSelector": {"matchLabels": UWM_NAME}}],
         "ports": [{"protocol": "TCP", "port": 8080}]}]


def test_feedback_policy_semantics_for_the_documented_counterexamples():
    policy = run_new_template({**FEEDBACK_ON, "metrics": {"enabled": True},
                               "networkPolicy": {"allowedNamespaces": ["mcp"]}})[FEEDBACK_POLICY]
    agent = {"app": "rag-agent"}
    here = {"kubernetes.io/metadata.name": "ns"}
    # Agent pod of the release namespace: allowed on 8080 only.
    assert policy_allows(policy, "ns", here, 8080, agent)
    assert not policy_allows(policy, "ns", here, 9090, agent)
    # The ingest Job, a debug pod and any other pod of the same namespace: denied
    # (unlike rag-agent-ingress, which admits podSelector {}).
    for labels in ({"app": "rag-ingest"}, {"job-name": "ingest"}, {}):
        assert not policy_allows(policy, "ns", here, 8080, labels)
    # An agent-labelled pod in another namespace, and an allowedNamespaces
    # namespace (admitted to the agent, not to feedback): denied.
    assert not policy_allows(policy, "elsewhere", {"kubernetes.io/metadata.name": "elsewhere"}, 8080, agent)
    assert not policy_allows(policy, "mcp", {"kubernetes.io/metadata.name": "mcp"}, 8080, {})
    # Monitoring namespaces (metrics on): admitted by label or by UWM name, 8080 only.
    for name, labels in (("openshift-monitoring", MONITORING_LABEL),
                         ("openshift-user-workload-monitoring", UWM_NAME)):
        assert policy_allows(policy, name, labels, 8080, {})
        assert not policy_allows(policy, name, labels, 8443, {})
    assert not policy_allows(policy, "other", {"kubernetes.io/metadata.name": "other"}, 8080, {})
    # Metrics off: monitoring is not admitted.
    off = run_new_template({**FEEDBACK_ON})[FEEDBACK_POLICY]
    assert not policy_allows(off, "openshift-monitoring", MONITORING_LABEL, 8080, {})


def test_feedback_servicemonitor_follows_the_agent_decision_and_authenticates():
    key = ("ServiceMonitor", "rag-feedback")
    docs = run_new_template({**FEEDBACK_ON, "metrics": {"enabled": True}})
    # With metrics on, the front end is exactly its own objects plus the monitor.
    assert {k for k in docs if "feedback" in k[1]} == {*FEEDBACK_KEYS, key}
    assert docs[key]["spec"]["selector"] == {"matchLabels": {"app": "rag-feedback"}}
    assert docs[key]["spec"]["endpoints"] == [{
        "port": "http", "path": "/metrics", "interval": "30s", "scrapeTimeout": "10s",
        "authorization": {"credentials": {"name": "fb-secret", "key": "service-token"}}}]
    # Metrics off, monitor explicitly off, or feedback off: no monitor.
    assert key not in run_new_template({**FEEDBACK_ON})
    assert key not in run_new_template({**FEEDBACK_ON, "metrics": {"enabled": True, "serviceMonitor": {"enabled": False}}})
    assert key not in run_new_template({"metrics": {"enabled": True}})
    # The agent's own contract is untouched by the feedback monitor.
    assert ("ServiceMonitor", "rag-agent") in docs


def test_the_collector_reads_the_purge_counts_only_where_both_are_deployed():
    docs = run_new_template({**METRICS_ON, **FEEDBACK_ON})
    text = docs["ConfigMap", "otelcol-config"]["data"]["config.yaml"]
    agent_job, job = yaml.safe_load(text)["receivers"]["prometheus"]["config"]["scrape_configs"]
    assert [agent_job] == yaml.safe_load(run_new_template(METRICS_ON)["ConfigMap", "otelcol-config"]["data"][
        "config.yaml"])["receivers"]["prometheus"]["config"]["scrape_configs"]
    service = docs["Service", "rag-feedback"]
    assert job["static_configs"] == [{"targets": [f"rag-feedback:{service['spec']['ports'][0]['port']}"]}]
    # The token is the service's own, as a file: the pod names the Secret, the ConfigMap only the path.
    pod = docs["Deployment", "otelcol"]["spec"]["template"]["spec"]
    (volume,) = [v for v in pod["volumes"] if "secret" in v]
    (mount,) = [m for m in pod["containers"][0]["volumeMounts"] if m["name"] == volume["name"]]
    (item,) = volume["secret"]["items"]
    assert mount["readOnly"] is True and "subPath" not in mount  # a subPath would keep the old token
    assert job["authorization"] == {"type": "Bearer", "credentials_file": f"{mount['mountPath']}/{item['path']}"}
    assert {"name": volume["secret"]["secretName"], "key": item["key"]} == env_map(
        docs["StatefulSet", "rag-feedback"], "feedback")["FEEDBACK_SERVICE_TOKEN"]["valueFrom"]["secretKeyRef"]
    assert "fb-secret" not in text
    # Both policies carry the scrape, and only from the collector of this namespace.
    here, collector = {"kubernetes.io/metadata.name": "ns"}, {"app": "otelcol"}
    assert {"to": [{"podSelector": {"matchLabels": {"app": "rag-feedback"}}}],
            "ports": [{"protocol": "TCP", "port": 8080}]} in docs["NetworkPolicy", "otelcol-egress"]["spec"]["egress"]
    assert policy_allows(docs[FEEDBACK_POLICY], "ns", here, 8080, collector)
    assert not policy_allows(docs[FEEDBACK_POLICY], "other", {"kubernetes.io/metadata.name": "other"}, 8080, collector)
    # Without the collector the feedback service admits none, whoever scrapes instead.
    off = run_new_template({"metrics": {"enabled": True, "collector": {"enabled": False}}, **FEEDBACK_ON})
    assert not policy_allows(off[FEEDBACK_POLICY], "ns", here, 8080, collector)


# ------------------------------------------- Open WebUI front end

OWUI_KEYS = {
    ("Deployment", "rag-openwebui"), ("Service", "rag-openwebui"),
    ("PersistentVolumeClaim", "rag-openwebui-data"), ("NetworkPolicy", "rag-openwebui"),
    ("Route", "rag-openwebui"), ("ConfigMap", "rag-openwebui-pipe"),
    ("ConfigMap", "rag-openwebui-proxy"),
}
# The complete environment of the Open WebUI container: every toggle is pinned.
OWUI_ENV_NAMES = {
    "ANONYMIZED_TELEMETRY", "API_KEYS_ALLOWED_ENDPOINTS", "AUDIT_LOG_LEVEL",
    "BYPASS_EMBEDDING_AND_RETRIEVAL", "BYPASS_MODEL_ACCESS_CONTROL", "CORS_ALLOW_ORIGIN", "DATA_DIR",
    "DEFAULT_MODEL_METADATA", "DEFAULT_MODELS", "DO_NOT_TRACK", "ENABLE_ADMIN_CHAT_ACCESS", "ENABLE_ADMIN_EXPORT", "ENABLE_API_KEYS",
    "ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS", "ENABLE_AUTOCOMPLETE_GENERATION", "ENABLE_AUTOMATIONS",
    "ENABLE_CALENDAR", "ENABLE_CHANNELS",
    "ENABLE_CODE_EXECUTION", "ENABLE_CODE_INTERPRETER", "ENABLE_COMMUNITY_SHARING",
    "ENABLE_COMMENTS", "ENABLE_EVALUATION_ARENA_MODELS",
    "ENABLE_FOLDERS", "ENABLE_FOLLOW_UP_GENERATION", "ENABLE_IMAGE_GENERATION",
    "ENABLE_INITIAL_ADMIN_SIGNUP", "ENABLE_LOGIN_FORM", "ENABLE_MEMORIES", "ENABLE_MESSAGE_RATING",
    "ENABLE_NOTES", "ENABLE_NOTIFICATIONS", "ENABLE_OAUTH_GROUP_CREATION", "ENABLE_OAUTH_GROUP_MANAGEMENT",
    "ENABLE_OAUTH_ID_TOKEN_COOKIE", "ENABLE_OAUTH_PERSISTENT_CONFIG", "ENABLE_OAUTH_ROLE_MANAGEMENT",
    "ENABLE_OAUTH_SIGNUP",
    "ENABLE_OAUTH_TOKEN_EXCHANGE", "ENABLE_OLLAMA_API", "ENABLE_OPENAI_API", "ENABLE_OTEL",
    "ENABLE_PASSWORD_AUTH", "ENABLE_PERSISTENT_CONFIG", "ENABLE_PIP_INSTALL_FRONTMATTER_REQUIREMENTS",
    "ENABLE_RETRIEVAL_QUERY_GENERATION", "ENABLE_SEARCH_QUERY_GENERATION", "ENABLE_SIGNUP",
    "ENABLE_TAGS_GENERATION", "ENABLE_TITLE_GENERATION", "ENABLE_TOOLS", "ENABLE_TOOL_PERMISSIONS_AUTO",
    "ENABLE_TOOL_SEARCH",
    "ENABLE_TOOL_SERVERS", "ENABLE_VERSION_UPDATE_CHECK", "ENABLE_VIDEO_GENERATION", "ENABLE_WEB_SEARCH", "GLOBAL_LOG_LEVEL", "HF_HUB_OFFLINE", "HOME",
    "JWT_EXPIRES_IN", "OAUTH_ADMIN_ROLES", "OAUTH_ALLOWED_ROLES", "OAUTH_CLIENT_ID", "OAUTH_CLIENT_SECRET",
    "OAUTH_EMAIL_CLAIM", "OAUTH_GROUP_CLAIM", "OAUTH_MERGE_ACCOUNTS_BY_EMAIL", "OAUTH_ROLES_CLAIM",
    "OAUTH_SCOPES", "OAUTH_USERNAME_CLAIM", "OFFLINE_MODE", "OLLAMA_BASE_URL", "OPENID_PROVIDER_URL",
    "OPENID_REDIRECT_URI", "ORT_DISABLE_TELEMETRY", "RAG_TURN_SECONDS", "RAG_EMBEDDING_MODEL_AUTO_UPDATE", "RAG_EMBEDDING_MODEL_TRUST_REMOTE_CODE",
    "RAG_RERANKING_MODEL_AUTO_UPDATE", "RAG_RERANKING_MODEL_TRUST_REMOTE_CODE", "SCARF_NO_ANALYTICS",
    "SESSION_EXPIRES_IN",
    "TASK_MODEL", "USER_PERMISSIONS_CHAT_CALL", "USER_PERMISSIONS_CHAT_FILE_UPLOAD",
    "USER_PERMISSIONS_CHAT_ALLOW_OPEN_SHARING", "USER_PERMISSIONS_CHAT_ALLOW_PUBLIC_SHARING",
    "USER_PERMISSIONS_CHAT_SHARE", "USER_PERMISSIONS_CHAT_STT", "USER_PERMISSIONS_CHAT_TEMPORARY",
    "USER_PERMISSIONS_CHAT_TEMPORARY_ENFORCED", "USER_PERMISSIONS_CHAT_TTS",
    "USER_PERMISSIONS_FEATURES_API_KEYS",
    "USER_PERMISSIONS_FEATURES_CODE_INTERPRETER",
    "USER_PERMISSIONS_FEATURES_FOLDERS", "USER_PERMISSIONS_FEATURES_IMAGE_GENERATION",
    "USER_PERMISSIONS_FEATURES_MEMORIES", "USER_PERMISSIONS_FEATURES_NOTES",
    "USER_PERMISSIONS_FEATURES_WEB_SEARCH", "USER_PERMISSIONS_FOLDERS_ALLOW_SHARING",
    "USER_PERMISSIONS_WORKSPACE_KNOWLEDGE_ACCESS", "USER_PERMISSIONS_WORKSPACE_MODELS_ACCESS",
    "USER_PERMISSIONS_WORKSPACE_PROMPTS_ACCESS", "USER_PERMISSIONS_WORKSPACE_PROMPTS_IMPORT",
    "USER_PERMISSIONS_WORKSPACE_TOOLS_ACCESS", "UVICORN_WORKERS", "VECTOR_DB", "WEBUI_AUTH",
    "WEBUI_SECRET_KEY", "WEBUI_URL", "WHISPER_MODEL_AUTO_UPDATE",
}
OWUI_PIPE = "class Pipe:\n    \"\"\"Synthetic stand-in for the docs Pipe.\"\"\"\n"
OWUI_ON = {
    "route": {"destinationCA": FAKE_CA},
    "openwebui": {
        "enabled": True,
        "secretName": "owui-secrets",
        "host": "docs.apps.example.internal",
        "retentionDays": 45,
        "oidc": {
            "providerUrl": "https://idp.example.internal/realms/x/.well-known/openid-configuration",
            "clientId": "docs-frontend",
            "allowedRoles": "staff",
            "adminRoles": "docs-admins,docs-owners",
        },
        "idpEgress": {"cidrs": ["10.20.0.0/24", "10.21.0.8/32"], "port": 8443},
    },
}


@pytest.fixture(scope="module")
def owui_chart(tmp_path_factory):
    """The chart with its docs Pipe file replaced by a synthetic stand-in, so renders
    do not depend on the shipped Pipe's content."""
    import shutil

    root = tmp_path_factory.mktemp("owui") / "rosetta"
    shutil.copytree(CHART, root)
    (root / "files" / "openwebui" / "docs_pipe.py").write_text(OWUI_PIPE, encoding="utf-8")
    return root


def _owui(chart, extra=None, **kw):
    values = json.loads(json.dumps(OWUI_ON))
    for key, val in (extra or {}).items():
        if isinstance(val, dict) and isinstance(values.get(key), dict):
            values[key] = {**values[key], **val}
        else:
            values[key] = val
    return run_new_template(values, chart=chart, **kw)


def _bare_default_values() -> dict:
    """The base values with the Open WebUI block removed: the chart default applies."""
    values = base_values()
    del values["openwebui"]
    return values


def _owui_values(patch: dict | None = None) -> dict:
    """The base values with the explicit front-end selection (and a shallow patch)."""
    values = merge_values(base_values(), json.loads(json.dumps(OWUI_ON)))
    if patch:
        values["openwebui"].update(patch)
    return values


OWUI_FAIL_CLOSED_KEYS = [
    "openwebui.secretName", "openwebui.host", "openwebui.oidc.providerUrl",
    "openwebui.oidc.clientId", "openwebui.oidc.allowedRoles", "openwebui.oidc.adminRoles",
    "openwebui.idpEgress.cidrs", "route.destinationCA",
]


def test_openwebui_is_on_by_default_and_the_bare_render_fails_closed_with_a_fixed_message():
    """ADR-0008: the shipped default is enabled; with no site inputs the render
    is refused (never half-configured) and the message names every missing
    value and the opt-out, and nothing else."""
    with open(CHART / "values.yaml", encoding="utf-8") as f:
        assert yaml.safe_load(f)["openwebui"]["enabled"] is True
    r = _helm_template_with_values(_bare_default_values())
    assert r.returncode != 0
    expected = (
        "Open WebUI is enabled by default (ADR-0008) but required site inputs are missing: "
        + ", ".join(OWUI_FAIL_CLOSED_KEYS)
        + ". Set them, or opt out with --set openwebui.enabled=false "
        "(OPENWEBUI_ENABLED=false in airgap.env)."
    )
    assert expected in r.stderr
    assert "rag-openwebui" not in r.stdout


def test_openwebui_opt_out_is_byte_identical_to_a_chart_without_the_component(tmp_path):
    """ADR-0007 K1: enabled=false renders byte-for-byte what a chart that does not contain
    the front end renders, even with every site input present."""
    import shutil
    stripped = tmp_path / "chart"
    shutil.copytree(CHART, stripped)
    for tpl in (stripped / "templates").glob("openwebui-*.yaml"):
        tpl.unlink()
    off = base_values()
    off["openwebui"] = {**OWUI_ON["openwebui"], "enabled": False}
    with_component = _helm_template_with_values(off)
    without = _helm_template_with_values(base_values(), chart=stripped)
    assert with_component.returncode == 0 and without.returncode == 0
    assert "openwebui" not in with_component.stdout and "OPENID" not in with_component.stdout
    assert with_component.stdout == without.stdout
    # Opting out needs no other front-end input at all.
    assert _helm_template_with_values(base_values()).stdout == with_component.stdout


def test_openwebui_ci_site_inputs_render_the_front_end_and_stay_fake():
    """The checked-in test inputs (for helm lint/template in CI) satisfy the
    fail-closed check, and are non-routable so they cannot become site values."""
    path = CHART / "ci" / "openwebui-site-values.yaml"
    inputs = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert inputs["openwebui"]["host"].endswith(".invalid")
    assert inputs["openwebui"]["oidc"]["providerUrl"].startswith("https://idp.example.invalid/")
    assert inputs["openwebui"]["idpEgress"]["cidrs"] == ["192.0.2.0/24"]
    r = run(["helm", "template", "test", str(CHART), "--namespace", "ns", "-f", str(path)], cwd=REPO)
    assert r.returncode == 0, r.stderr
    assert "name: rag-openwebui" in r.stdout


def test_openwebui_enabled_adds_its_objects_and_leaves_the_rest_unchanged(owui_chart):
    on = _owui(owui_chart)
    default = run_new_template({}, chart=owui_chart)
    assert set(on) - set(default) == OWUI_KEYS
    for key, doc in default.items():
        assert on[key] == doc, key
    # No Route reaches the agent (ADR-0018): Open WebUI adds no agent Route or sidecar.
    assert ("Route", "rag-agent") not in on
    assert list(container_map(on["Deployment", "rag-agent"])) == ["agent"]


def test_openwebui_workload_is_single_replica_restricted_and_holds_no_model_key(owui_chart):
    docs = _owui(owui_chart, {"_namespace": "rag-ns"})
    dep = docs["Deployment", "rag-openwebui"]
    assert dep["metadata"]["namespace"] == "rag-ns"
    spec = dep["spec"]
    assert spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"}
    assert spec["selector"]["matchLabels"] == {"app": "rag-openwebui"}
    pod = spec["template"]["spec"]
    assert spec["template"]["metadata"]["labels"] == {"app": "rag-openwebui"}
    # restricted-v2 with a platform-assigned (random) UID: no fixed identity,
    # no anyuid request, no service-account token, no privileged knobs.
    assert _hardening_violations(pod) == []
    assert pod["automountServiceAccountToken"] is False and "serviceAccountName" not in pod
    for forbidden in ("hostNetwork", "hostPID", "hostIPC", "initContainers"):
        assert forbidden not in pod
    assert not [k for k in docs if k[0] in ("Role", "RoleBinding", "SecurityContextConstraints")]
    assert "anyuid" not in json.dumps(dep)
    assert [c["name"] for c in pod["containers"]] == ["openwebui", "proxy", "chat-purge"]
    container, proxy, purge = pod["containers"]
    assert container["image"] == "rosetta-openwebui:v0.13.4-slim"
    assert container["securityContext"].get("privileged") is not True
    # One worker, plain HTTP on loopback ONLY: the allow-list proxy sidecar is
    # the single listener the Service and Route reach (nothing bypasses it).
    assert container["args"][:2] == ["open_webui.main:app", "--host"]
    args = container["args"]
    assert args[args.index("--host") + 1] == "127.0.0.1"
    assert args[args.index("--workers") + 1] == "1" and args[args.index("--port") + 1] == "8080"
    assert "--ssl-certfile" not in args and "--ssl-keyfile" not in args
    assert "ports" not in container
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    for probe in ("readinessProbe", "livenessProbe", "startupProbe"):
        assert "httpGet" not in container[probe] and "exec" in container[probe], probe
        assert "127.0.0.1:8080" in " ".join(container[probe]["exec"]["command"]), probe
    # The proxy: pinned nginx-unprivileged class, TLS from the serving certificate
    # on the only declared port, a read-only root, the allow-list from the ConfigMap.
    assert proxy["image"] == "nginxinc/nginx-unprivileged:1.30.6-alpine"
    assert proxy["ports"] == [{"containerPort": 8443, "name": "https"}]
    assert proxy["args"] == ["nginx", "-c", "/etc/nginx/proxy/nginx.conf", "-g", "daemon off;"]
    assert proxy["securityContext"]["readOnlyRootFilesystem"] is True
    assert proxy["securityContext"]["allowPrivilegeEscalation"] is False
    assert "env" not in proxy
    assert proxy["readinessProbe"]["httpGet"] == {"path": "/health/db", "port": "https", "scheme": "HTTPS"}
    assert proxy["livenessProbe"]["tcpSocket"] == {"port": "https"}
    assert proxy["startupProbe"]["tcpSocket"] == {"port": "https"}
    assert {m["mountPath"]: m.get("readOnly", False) for m in proxy["volumeMounts"]} == {
        "/etc/nginx/proxy": True, "/etc/tls/private": True, "/tmp": False}
    proxy_vols = {m["mountPath"]: m["name"] for m in proxy["volumeMounts"]}
    pod_vols = {v["name"]: v for v in pod["volumes"]}
    assert pod_vols[proxy_vols["/etc/nginx/proxy"]]["configMap"] == {"name": "rag-openwebui-proxy"}
    assert pod_vols[proxy_vols["/tmp"]] == {"name": proxy_vols["/tmp"], "emptyDir": {}}
    assert proxy_vols["/tmp"] != next(m["name"] for m in container["volumeMounts"] if m["mountPath"] == "/tmp")
    assert dep["spec"]["template"]["metadata"]["annotations"]["checksum/proxy-config"] == hashlib.sha256(
        _proxy_conf_rendered(ratings=False, images=False).encode()).hexdigest()
    env = env_map(dep, "openwebui")
    plain = {k: v["value"] for k, v in env.items() if "value" in v}
    for key, value in {
        "OFFLINE_MODE": "true", "ENABLE_PERSISTENT_CONFIG": "false", "UVICORN_WORKERS": "1",
        # onnxruntime's usage-telemetry opt-out, whether or not the image's copy loads.
        "ORT_DISABLE_TELEMETRY": "1",
        "ENABLE_OPENAI_API": "false", "ENABLE_OLLAMA_API": "false",
        # Without an explicit loopback base URL v0.13.4 probes
        # host.docker.internal:11434/12434 on first start.
        "OLLAMA_BASE_URL": "http://127.0.0.1:9",
        "ENABLE_COMMUNITY_SHARING": "false",
        "ENABLE_VERSION_UPDATE_CHECK": "false", "BYPASS_EMBEDDING_AND_RETRIEVAL": "true",
        "ENABLE_WEB_SEARCH": "false", "ENABLE_MEMORIES": "false",
        "USER_PERMISSIONS_CHAT_FILE_UPLOAD": "false", "ENABLE_CODE_EXECUTION": "false",
        "ENABLE_CODE_INTERPRETER": "false", "ENABLE_PIP_INSTALL_FRONTMATTER_REQUIREMENTS": "false",
        "ENABLE_TITLE_GENERATION": "false", "ENABLE_ADMIN_CHAT_ACCESS": "false",
        "ENABLE_ADMIN_EXPORT": "false", "ENABLE_SIGNUP": "false", "ENABLE_LOGIN_FORM": "false",
        "ENABLE_PASSWORD_AUTH": "false", "ENABLE_INITIAL_ADMIN_SIGNUP": "false",
        "ENABLE_OAUTH_TOKEN_EXCHANGE": "false", "ENABLE_OAUTH_GROUP_MANAGEMENT": "true",
        "ENABLE_OAUTH_ROLE_MANAGEMENT": "true", "JWT_EXPIRES_IN": "8h",
        # v0.13.x refresh-token sessions keep the browser session's 8 h idle
        # limit (the proxy also refuses their API).
        "SESSION_EXPIRES_IN": "8h",
        "DATA_DIR": "/app/backend/data", "AUDIT_LOG_LEVEL": "METADATA",
        "OPENID_PROVIDER_URL": OWUI_ON["openwebui"]["oidc"]["providerUrl"],
        "OPENID_REDIRECT_URI": "https://docs.apps.example.internal/oauth/oidc/callback",
        "WEBUI_URL": "https://docs.apps.example.internal", "OAUTH_CLIENT_ID": "docs-frontend",
        "OAUTH_GROUP_CLAIM": "groups", "OAUTH_ROLES_CLAIM": "roles",
        # Open WebUI v0.13.4's own defaults, pinned explicitly (config.py).
        "OAUTH_EMAIL_CLAIM": "email", "OAUTH_USERNAME_CLAIM": "name",
        "OAUTH_ALLOWED_ROLES": "staff", "OAUTH_ADMIN_ROLES": "docs-admins,docs-owners",
        # Tools, per-feature permissions, task model, audio, scopes, CORS and the
        # narrow admin-only API key (v0.13.4 has no direct-connection or
        # direct-integration settings).
        "ENABLE_TOOLS": "false",
        # v0.13.x features pinned off (auto tool permissions and tool search
        # call an external endpoint by default; inbox and comment rows sit outside
        # the purge).
        "ENABLE_TOOL_PERMISSIONS_AUTO": "false", "ENABLE_TOOL_SEARCH": "false",
        "ENABLE_VIDEO_GENERATION": "false",
        "ENABLE_NOTIFICATIONS": "false", "ENABLE_COMMENTS": "false",
        # No model call without a person asking; v0.13.4 defaults both to True.
        "ENABLE_AUTOMATIONS": "false", "ENABLE_CALENDAR": "false",
        "BYPASS_MODEL_ACCESS_CONTROL": "false", "TASK_MODEL": "",
        # The docs Pipe's default answer depth: the model new chats and
        # chats whose stored model id is gone fall back to.
        "DEFAULT_MODELS": "mainframe_rag_docs.standard",
        "USER_PERMISSIONS_FEATURES_NOTES": "false",
        "USER_PERMISSIONS_FEATURES_IMAGE_GENERATION": "false",
        "USER_PERMISSIONS_CHAT_STT": "false", "USER_PERMISSIONS_CHAT_TTS": "false",
        "USER_PERMISSIONS_CHAT_CALL": "false",
        # ADR-0007 S2: sharing is off. v0.13.4 defaults it to True, and its
        # snapshots sit outside the 30-day purge.
        "USER_PERMISSIONS_CHAT_SHARE": "false",
        # Chat folders on, folder sharing off; a folder's knowledge
        # entries stay inert while uploads, knowledge, notes and query
        # generation stay off (ADR-0007 V1).
        "ENABLE_FOLDERS": "true", "USER_PERMISSIONS_FEATURES_FOLDERS": "true",
        "USER_PERMISSIONS_FOLDERS_ALLOW_SHARING": "false", "ENABLE_NOTES": "false",
        "USER_PERMISSIONS_WORKSPACE_KNOWLEDGE_ACCESS": "false", "USER_PERMISSIONS_WORKSPACE_TOOLS_ACCESS": "false",
        "WEBUI_AUTH": "true", "OAUTH_MERGE_ACCOUNTS_BY_EMAIL": "false",
        "ENABLE_RETRIEVAL_QUERY_GENERATION": "false",
        "OAUTH_SCOPES": "openid email profile groups offline_access",
        "CORS_ALLOW_ORIGIN": "https://docs.apps.example.internal",
        "ENABLE_API_KEYS": "true", "USER_PERMISSIONS_FEATURES_API_KEYS": "false",
        "ENABLE_API_KEYS_ENDPOINT_RESTRICTIONS": "true",
        # The installers' APIs only: the docs Pipe and the shared prompts.
        "API_KEYS_ALLOWED_ENDPOINTS": "/api/v1/functions,/api/v1/prompts",
        # Shared prompts are repository-owned: users cannot create or
        # import one (v0.13.4 create accepts either permission; CVE-2025-64495).
        "USER_PERMISSIONS_WORKSPACE_PROMPTS_ACCESS": "false",
        "USER_PERMISSIONS_WORKSPACE_PROMPTS_IMPORT": "false",
    }.items():
        assert plain.get(key) == value, key
    assert "PGVECTOR_DB_URL" not in env and "OPENAI_API_KEY" not in env
    # No Ollama setting but the pinned loopback base URL.
    assert {k for k in env if k.startswith("OLLAMA_")} == {"OLLAMA_BASE_URL"}
    # Every toggle the pod sets is pinned above or below; a new env name is a
    # deliberate edit of this table, never an accident.
    assert set(env) == OWUI_ENV_NAMES
    # v0.13.4 reads none of these; setting them would suggest a control that is gone.
    assert not {"ENABLE_DIRECT_CONNECTIONS", "ENABLE_DIRECT_INTEGRATIONS",
                "USER_PERMISSIONS_FEATURES_DIRECT_TOOL_SERVERS"} & set(env)
    # Exactly the two operator Secret references; nothing else is a credential.
    refs = {k: v["valueFrom"]["secretKeyRef"] for k, v in env.items() if "valueFrom" in v}
    assert refs == {
        "WEBUI_SECRET_KEY": {"name": "owui-secrets", "key": "webui-secret-key"},
        "OAUTH_CLIENT_SECRET": {"name": "owui-secrets", "key": "oidc-client-secret"},
    }
    # No agent, gateway, Qdrant or model connection setting reaches the pod.
    for name in env:
        assert not name.startswith(("QDRANT", "LLM_", "EMBED_", "RERANK_", "GATEWAY", "OTEL_",
                                    "OPENAI_API_", "FEEDBACK")), name
    text = json.dumps(dep)
    for forbidden in ("api-key", "apikey", "qdrant:6333", "openobserve-credentials"):
        assert forbidden not in text, forbidden
    assert dep["metadata"]["annotations"]["rosetta/chat-retention-days"] == "45"
    mounts = {m["mountPath"]: m for m in container["volumeMounts"]}
    assert set(mounts) == {"/app/backend/data", "/tmp", "/etc/tls/private",
                           "/opt/rosetta/openwebui", "/app/backend/open_webui/static", "/root"}
    # The root filesystem is read-only: every writable path is the claim or an emptyDir.
    pod_volumes = {v["name"]: v for v in pod["volumes"]}
    for writable in ("/tmp", "/app/backend/open_webui/static", "/root"):
        assert pod_volumes[mounts[writable]["name"]]["emptyDir"] == {}, writable
    assert mounts["/etc/tls/private"]["readOnly"] and mounts["/opt/rosetta/openwebui"]["readOnly"]
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes[mounts["/app/backend/data"]["name"]]["persistentVolumeClaim"] == {
        "claimName": "rag-openwebui-data"}
    assert volumes[mounts["/tmp"]["name"]] == {"name": mounts["/tmp"]["name"], "emptyDir": {}}
    assert volumes[mounts["/etc/tls/private"]["name"]]["secret"] == {"secretName": "rag-openwebui-tls"}
    assert volumes[mounts["/opt/rosetta/openwebui"]["name"]]["configMap"] == {
        "name": "rag-openwebui-pipe"}
    # The retention purge (ADR-0007 S2): same image and claim, the configured
    # window, a read-only root and no credential of any kind.
    assert purge["image"] == container["image"]
    assert purge["command"] == ["python3", "/opt/rosetta/openwebui/purge_chats.py"]
    # The running script was read at the pod's start: only a new pod runs a changed one.
    assert dep["spec"]["template"]["metadata"]["annotations"]["checksum/purge-chats"] == hashlib.sha256(
        (CHART / "files" / "openwebui" / "purge_chats.py").read_bytes()).hexdigest()
    assert purge["args"] == ["--days", "45", "--data-dir", "/app/backend/data"]
    assert purge["securityContext"]["readOnlyRootFilesystem"] is True
    assert "env" not in purge and "ports" not in purge
    assert {m["mountPath"]: m.get("readOnly", False) for m in purge["volumeMounts"]} == {
        "/app/backend/data": False, "/tmp": False, "/opt/rosetta/openwebui": True}


IDP_CA_PEM = ("-----BEGIN CERTIFICATE-----\nSURQLUNBLTE=\n-----END CERTIFICATE-----\n"
              "-----BEGIN CERTIFICATE-----\nSURQLUNBLTI=\n-----END CERTIFICATE-----\n")
CA_TRUST_FILE = "/etc/rosetta/ca-trust/ca-bundle.crt"
# Open WebUI v0.13.4 (pinned image): the sign-in calls (discovery, token, JWKS,
# userinfo) use authlib's httpx client with trust_env on, which reads
# SSL_CERT_FILE and otherwise certifi (httpx/_config.py create_ssl_context);
# aiohttp (token refresh, utils/oauth.py) uses ssl.create_default_context(),
# whose OpenSSL default file is also SSL_CERT_FILE; requests reads
# REQUESTS_CA_BUNDLE. SSL_CERT_DIR or AIOHTTP_CLIENT_SESSION_SSL=<file> would
# only add a second, partial owner of the same trust.
CA_TRUST_ENV = {"SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"}


@pytest.mark.parametrize(("values", "turn"), [
    pytest.param({}, 270, id="as-shipped"),
    pytest.param({"requestDeadlineSeconds": 0, "route": {"timeoutSeconds": 400}}, 400, id="no-deadline"),
    pytest.param({"route": {"timeoutSeconds": 600}, "toolResearch": {"splunk": {"pacedCheck": True}},
                  "tunables": {"agent": {"TOOL_RESEARCH_DEADLINE_S": 450.5}}}, 451, id="longer-tool-research"),
])
def test_openwebui_pod_outlives_its_longest_turn(owui_chart, values, turn):
    spec = _owui(owui_chart, values)["Deployment", "rag-openwebui"]["spec"]
    pod = spec["template"]["spec"]
    container = pod["containers"][0]
    assert container["lifecycle"]["preStop"]["exec"]["command"] == [
        "python3", "-I", "/opt/rosetta/openwebui/wait_answers.py", str(turn + 5)]
    assert pod["terminationGracePeriodSeconds"] == turn + 30
    # The new pod starts after the old one: that wait and a first start of 600 s are progress.
    assert spec["progressDeadlineSeconds"] == turn + 690
    assert {e["name"]: e.get("value") for e in container["env"]}["RAG_TURN_SECONDS"] == str(turn)


def test_openwebui_idp_ca_bundle_is_optional_and_adds_only_its_trust(owui_chart):
    """With a bundle, a hardened init step writes the image's public stores (OpenSSL system
    bundle, certifi) plus the IdP CA into an emptyDir the app mounts read-only and every
    HTTP client points at; without one, no CA object, variable or init step renders."""
    plain = _owui(owui_chart)
    pod = plain["Deployment", "rag-openwebui"]["spec"]["template"]["spec"]
    assert "initContainers" not in pod
    assert not CA_TRUST_ENV & set(env_map(plain["Deployment", "rag-openwebui"], "openwebui"))
    assert ("ConfigMap", "rag-openwebui-idp-ca") not in plain
    assert "ca-trust" not in json.dumps(plain["Deployment", "rag-openwebui"])

    with_ca = _owui(owui_chart, {"openwebui": {
        **OWUI_ON["openwebui"], "oidc": {**OWUI_ON["openwebui"]["oidc"], "caBundle": IDP_CA_PEM}}})
    # Only the CA ConfigMap is added; every other object but the pod is unchanged.
    assert set(with_ca) - set(plain) == {("ConfigMap", "rag-openwebui-idp-ca")}
    for key, doc in plain.items():
        if key != ("Deployment", "rag-openwebui"):
            assert with_ca[key] == doc, key
    cm = with_ca["ConfigMap", "rag-openwebui-idp-ca"]
    script = (CHART / "files" / "openwebui" / "ca_trust.py").read_text(encoding="utf-8")
    assert cm["data"] == {"ca.crt": IDP_CA_PEM, "ca_trust.py": script}
    dep = with_ca["Deployment", "rag-openwebui"]
    pod = dep["spec"]["template"]["spec"]
    assert _hardening_violations(pod) == []
    # A changed bundle or script rolls the pod.
    assert dep["spec"]["template"]["metadata"]["annotations"]["checksum/idp-ca"] == hashlib.sha256(
        (IDP_CA_PEM + script).encode()).hexdigest()
    (init,) = pod["initContainers"]
    app = next(c for c in pod["containers"] if c["name"] == "openwebui")
    assert init["image"] == app["image"]
    assert init["securityContext"]["readOnlyRootFilesystem"] is True
    assert "env" not in init and "ports" not in init and "args" not in init
    # The shipped, tested script (test_openwebui_frontend_scripts.py): it loads
    # every IdP certificate and fails the init step on anything else.
    assert init["command"] == ["python3", "-I", "/etc/rosetta/idp-ca/ca_trust.py"]
    # The public stores stay trusted: both defaults are read, then the IdP CA.
    for needle in ("certifi.where()", "openssl_cafile", '"/etc/rosetta/idp-ca/ca.crt"',
                   f'"{CA_TRUST_FILE}"'):
        assert needle in script, needle
    volumes = {v["name"]: v for v in pod["volumes"]}
    init_mounts = {m["mountPath"]: m for m in init["volumeMounts"]}
    assert set(init_mounts) == {"/etc/rosetta/idp-ca", "/etc/rosetta/ca-trust"}
    assert init_mounts["/etc/rosetta/idp-ca"]["readOnly"] is True
    assert volumes[init_mounts["/etc/rosetta/idp-ca"]["name"]]["configMap"] == {
        "name": "rag-openwebui-idp-ca"}
    trust = init_mounts["/etc/rosetta/ca-trust"]
    assert volumes[trust["name"]]["emptyDir"] == {}
    app_mounts = {m["mountPath"]: m for m in app["volumeMounts"]}
    assert app_mounts["/etc/rosetta/ca-trust"] == {**trust, "readOnly": True}
    assert "/etc/rosetta/idp-ca" not in app_mounts
    # The complete CA variable set, all on the combined file; nothing else changes.
    env = env_map(dep, "openwebui")
    assert {k: v["value"] for k, v in env.items() if k in CA_TRUST_ENV} == dict.fromkeys(
        CA_TRUST_ENV, CA_TRUST_FILE)
    assert set(env) == OWUI_ENV_NAMES | CA_TRUST_ENV
    assert not {"SSL_CERT_DIR", "AIOHTTP_CLIENT_SSL_CERT_FILE", "AIOHTTP_CLIENT_SESSION_SSL",
                "CURL_CA_BUNDLE"} & set(env)
    for name in ("proxy", "chat-purge"):
        container = next(c for c in pod["containers"] if c["name"] == name)
        assert "ca-trust" not in json.dumps(container), name


SECRET_KEY_BODY = "TUlJRXZRSUJBREFOQmdrcWhraUc5dzBCQVFFRkFBU0NCS2N3Z2dTakFnRUFBb0lCQVFDN0tFWV9TRUNSRVQ="


def test_openwebui_claim_is_kept_rwo_on_the_block_class(owui_chart):
    docs = _owui(owui_chart, {"storage": {"className": "fast-block"},
                              "openwebui": {**OWUI_ON["openwebui"], "storageSize": "25Gi"}})
    pvc = docs["PersistentVolumeClaim", "rag-openwebui-data"]
    assert pvc["metadata"]["annotations"] == {"helm.sh/resource-policy": "keep"}
    assert pvc["spec"] == {"accessModes": ["ReadWriteOnce"], "storageClassName": "fast-block",
                           "resources": {"requests": {"storage": "25Gi"}}}
    values = _owui_values()
    values["storage"] = {"className": "nfs-client"}
    r = _helm_template_with_values(values, chart=owui_chart)
    assert r.returncode != 0 and "storage" in r.stderr


def test_openwebui_service_and_route_are_tls_reencrypt_with_the_namespace_ca(owui_chart):
    docs = _owui(owui_chart)
    svc = docs["Service", "rag-openwebui"]
    assert svc["metadata"]["annotations"] == {
        "service.beta.openshift.io/serving-cert-secret-name": "rag-openwebui-tls"}
    assert svc["spec"] == {"type": "ClusterIP", "selector": {"app": "rag-openwebui"},
                           "ports": [{"name": "https", "port": 8443, "targetPort": "https"}]}
    route = docs["Route", "rag-openwebui"]
    assert route["spec"]["host"] == "docs.apps.example.internal"
    assert route["spec"]["to"] == {"kind": "Service", "name": "rag-openwebui"}
    assert "alternateBackends" not in route["spec"]
    assert route["spec"]["port"] == {"targetPort": "https"}
    tls = route["spec"]["tls"]
    assert tls["termination"] == "reencrypt" and tls["insecureEdgeTerminationPolicy"] == "Redirect"
    assert tls["destinationCACertificate"].strip() == FAKE_CA
    assert set(tls) == {"termination", "insecureEdgeTerminationPolicy", "destinationCACertificate"}


def _owui_egress_allows(policy, peer_ns, peer_pod_labels, ip, proto, port, release_ns="ns"):
    """Independent egress semantics: a podSelector peer is a pod of the release
    namespace, a namespaceSelector peer a pod of a matching namespace (by
    name expression), an ipBlock peer an address inside the CIDR."""
    import ipaddress

    for rule in policy["spec"]["egress"]:
        if (proto, port) not in {(p["protocol"], p["port"]) for p in rule["ports"]}:
            continue
        for peer in rule["to"]:
            if set(peer) == {"podSelector"}:
                want = peer["podSelector"]["matchLabels"]
                if peer_ns == release_ns and all(peer_pod_labels.get(k) == v for k, v in want.items()):
                    return True
            elif set(peer) == {"namespaceSelector"}:
                (expr,) = peer["namespaceSelector"]["matchExpressions"]
                assert expr["key"] == "kubernetes.io/metadata.name" and expr["operator"] == "In"
                if peer_ns in expr["values"]:
                    return True
            elif set(peer) == {"ipBlock"}:
                assert set(peer["ipBlock"]) == {"cidr"}
                if ip and ipaddress.ip_address(ip) in ipaddress.ip_network(peer["ipBlock"]["cidr"]):
                    return True
            else:
                raise AssertionError(f"unexpected peer shape: {peer}")
    return False


def test_openwebui_policy_admits_the_router_only_and_egresses_to_agent_dns_and_idp(owui_chart):
    docs = _owui(owui_chart, {"networkPolicy": {"enabled": False, "allowedNamespaces": []}})
    # Rendered even with the agent policy off: it is the front end's egress control.
    policy = docs["NetworkPolicy", "rag-openwebui"]
    assert POLICY_KEY not in docs
    spec = policy["spec"]
    assert spec["podSelector"] == {"matchLabels": {"app": "rag-openwebui"}}
    assert spec["policyTypes"] == ["Ingress", "Egress"]
    assert spec["ingress"] == [{"from": [{"namespaceSelector": {"matchLabels": ROUTER_LABEL}}],
                                "ports": [{"protocol": "TCP", "port": 8443}]}]
    # Only the proxy port is exposed; the app itself listens on 127.0.0.1:8080.
    svc = docs["Service", "rag-openwebui"]["spec"]
    assert [p["port"] for p in svc["ports"]] == [8443] and svc["ports"][0]["targetPort"] == "https"
    owui = next(c for c in docs["Deployment", "rag-openwebui"]["spec"]["template"]["spec"]["containers"]
                if c["name"] == "openwebui")
    assert "ports" not in owui
    # Every egress rule carries an explicit port: no rule opens all ports.
    assert all(rule.get("ports") and all("port" in p for p in rule["ports"]) for rule in spec["egress"])
    agent = {"app": "rag-agent"}
    assert _owui_egress_allows(policy, "ns", agent, None, "TCP", 8080)
    # Counterexamples: other pods or ports of the namespace, Qdrant, OpenObserve,
    # the feedback store, the agent of another namespace, the model gateway.
    for labels, port in (({"app": "rag-agent"}, 8443), ({"app": "qdrant"}, 6333),
                         ({"app": "openobserve"}, 5080), ({"app": "rag-feedback"}, 8080), ({}, 8080)):
        assert not _owui_egress_allows(policy, "ns", labels, None, "TCP", port), (labels, port)
    assert not _owui_egress_allows(policy, "other", agent, None, "TCP", 8080)
    for dns_ns in ("openshift-dns", "kube-system"):
        assert _owui_egress_allows(policy, dns_ns, {}, None, "UDP", 53)
    assert not _owui_egress_allows(policy, "openshift-ingress", {}, None, "UDP", 53)
    # IdP back channel: only the listed CIDRs, only the listed port.
    assert _owui_egress_allows(policy, None, {}, "10.20.0.77", "TCP", 8443)
    assert _owui_egress_allows(policy, None, {}, "10.21.0.8", "TCP", 8443)
    for ip, port in (("10.21.0.9", 8443), ("10.20.0.77", 443), ("8.8.8.8", 443), ("1.1.1.1", 53)):
        assert not _owui_egress_allows(policy, None, {}, ip, "TCP", port), (ip, port)
    # No empty (everything) peer and no 0.0.0.0/0.
    rules = spec["egress"]
    assert all(peer for r in rules for peer in r["to"])
    assert "0.0.0.0/0" not in json.dumps(rules)


def test_openwebui_pipe_configmap_carries_the_repository_files_and_their_hashes(owui_chart):
    import hashlib

    cm = _owui(owui_chart)["ConfigMap", "rag-openwebui-pipe"]
    installer = (CHART / "files" / "openwebui" / "provision_pipe.py").read_text(encoding="utf-8")
    purge = (CHART / "files" / "openwebui" / "purge_chats.py").read_text(encoding="utf-8")
    shared = (CHART / "files" / "openwebui" / "prompts.json").read_text(encoding="utf-8")
    prompts_installer = (CHART / "files" / "openwebui" / "provision_prompts.py").read_text(encoding="utf-8")
    wait = (CHART / "files" / "openwebui" / "wait_answers.py").read_text(encoding="utf-8")
    assert cm['data'] == {'docs_pipe.py': OWUI_PIPE, 'provision_pipe.py': installer, 'purge_chats.py': purge,
                          'wait_answers.py': wait, 'prompts.json': shared, 'provision_prompts.py': prompts_installer}
    assert cm["metadata"]["annotations"] == {
        "rosetta/docs-pipe-sha256": hashlib.sha256(OWUI_PIPE.encode()).hexdigest(),
        "rosetta/provision-pipe-sha256": hashlib.sha256(installer.encode()).hexdigest(),
        "rosetta/purge-chats-sha256": hashlib.sha256(purge.encode()).hexdigest(),
        "rosetta/wait-answers-sha256": hashlib.sha256(wait.encode()).hexdigest(),
        "rosetta/shared-prompts-sha256": hashlib.sha256(shared.encode()).hexdigest(),
        "rosetta/provision-prompts-sha256": hashlib.sha256(prompts_installer.encode()).hexdigest(),
    }


RATINGS_ON = {**FEEDBACK_ON, "openwebui": {"ratings": {"enabled": True}}}


def _ratings_shipped(docs) -> bool:
    """Whether a render carries ratings on every surface the switch drives: the Pipe
    ConfigMap Action, the pod's answer reference and the proxy allow-list."""
    surfaces = (
        "rating_action.py" in docs["ConfigMap", "rag-openwebui-pipe"]["data"],
        "RAG_ANSWER_REFERENCE" in env_map(docs["Deployment", "rag-openwebui"], "openwebui"),
        "/api/chat/actions" in docs["ConfigMap", "rag-openwebui-proxy"]["data"]["nginx.conf"],
    )
    assert len(set(surfaces)) == 1, surfaces
    return surfaces[0]


@pytest.mark.parametrize(("extra", "shipped"), [
    (None, False),  # feedback store off (its default): no ratings
    (FEEDBACK_ON, True),  # unset follows the feedback store
    ({**FEEDBACK_ON, "openwebui": {"ratings": {"enabled": False}}}, False),  # explicit off
    (RATINGS_ON, True),  # explicit on, with the store
], ids=["default", "feedback-on", "feedback-on-ratings-off", "explicit-on"])
def test_openwebui_ratings_follow_the_feedback_store_unless_set(owui_chart, extra, shipped):
    """Ratings are on wherever the feedback store is on, unless
    openwebui.ratings.enabled is set; an explicit false (Helm's `default`
    would read it as unset) keeps them off beside the store."""
    with open(CHART / "values.yaml", encoding="utf-8") as f:
        assert yaml.safe_load(f)["openwebui"]["ratings"] == {}
    docs = _owui(owui_chart, extra)
    assert _ratings_shipped(docs) is shipped
    if extra is FEEDBACK_ON:
        assert docs == _owui(owui_chart, RATINGS_ON)
    if extra is not None and not shipped:
        # Explicit false beside the store renders the Open WebUI objects
        # exactly as the docs-only front end does, but for the notice that text is kept.
        docs_only = _owui(owui_chart)
        env = next(c for c in docs["Deployment", "rag-openwebui"]["spec"]["template"]["spec"]["containers"]
                   if c["name"] == "openwebui")["env"]
        env.remove(next(e for e in env if e["name"] == "WEBUI_BANNERS"))
        for key in (("ConfigMap", "rag-openwebui-pipe"), ("ConfigMap", "rag-openwebui-proxy"),
                    ("Deployment", "rag-openwebui")):
            assert docs[key] == docs_only[key], key


def test_openwebui_ratings_are_off_without_the_feedback_store_and_change_nothing(owui_chart):
    """With ratings off (the default without the feedback store) the
    Pipe ConfigMap and the pod environment are exactly the docs-only ones."""
    docs = _owui(owui_chart)
    # The shared prompt files ride the same ConfigMap unconditionally.
    assert set(docs["ConfigMap", "rag-openwebui-pipe"]["data"]) == {
        "docs_pipe.py", "provision_pipe.py", "purge_chats.py", "wait_answers.py",
        "prompts.json", "provision_prompts.py"}
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert "RAG_ANSWER_REFERENCE" not in env
    assert docs == _owui(owui_chart, {"openwebui": {"ratings": {"enabled": False}}})


def test_openwebui_ratings_ship_the_repository_action_and_the_reference_switch(owui_chart):
    import hashlib

    docs = _owui(owui_chart, RATINGS_ON)
    cm = docs["ConfigMap", "rag-openwebui-pipe"]
    action = (CHART / "files" / "openwebui" / "rating_action.py").read_text(encoding="utf-8")
    assert cm["data"]["rating_action.py"] == action
    assert cm["metadata"]["annotations"]["rosetta/rating-action-sha256"] == (
        hashlib.sha256(action.encode()).hexdigest())
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert env["RAG_ANSWER_REFERENCE"] == {"name": "RAG_ANSWER_REFERENCE", "value": "true"}
    # Open WebUI's own ratings and evaluations stay off: ratings live in the
    # agent's feedback store only (ADR-0005).
    assert env["ENABLE_MESSAGE_RATING"]["value"] == "false"
    assert set(env) == OWUI_ENV_NAMES | {"RAG_ANSWER_REFERENCE", "WEBUI_BANNERS"}


# Open WebUI v0.13.4 folder ids are str(uuid.uuid4()) (models/folders.py).
FOLDER_ID = "0b9d6f3e-6c1a-4f43-9a51-2d3c8e7f1a00"
ALLOWED_PATHS = [
    "/", "/c/3f2a", "/auth", "/admin/users", "/_app/immutable/chunks/a.js", "/static/loader.js",
    "/favicon.png", "/manifest.json", "/health", "/health/db", "/oauth/oidc/login",
    "/oauth/oidc/callback", "/ws/socket.io/", "/api/config", "/api/version", "/api/models",
    "/api/chat/completions", "/api/chat/completed", "/api/tasks/stop/x",
    "/api/v1/auths/", "/api/v1/auths/api_key", "/api/v1/chats/list", "/api/v1/chats/abc",
    "/api/v1/users/user/settings", "/api/v1/models/list", "/api/v1/groups/",
    "/api/v1/functions/id/mainframe_rag_docs", "/api/v1/functions/create",
    "/api/v1/configs/banners",
    # Share-link view: the SPA shell only; its data is /api/v1/chats/share/<id>.
    "/s", "/s/3f2a", "/api/v1/chats/share/3f2a", "/api/v1/chats/3f2a/share",
    "/api/chat/actions/mainframe_rag_rating.up", "/api/chat/actions/mainframe_rag_rating.down",
    # Chat folders: the folder page, list/create, read/delete one,
    # rename/settings, move, expand, mark read, and the owner's folder chat list.
    f"/folders/{FOLDER_ID}", "/api/v1/folders/", "/api/v1/folders", f"/api/v1/folders/{FOLDER_ID}",
    f"/api/v1/folders/{FOLDER_ID}/update", f"/api/v1/folders/{FOLDER_ID}/update/parent",
    f"/api/v1/folders/{FOLDER_ID}/update/expanded", f"/api/v1/folders/{FOLDER_ID}/read",
    f"/api/v1/folders/{FOLDER_ID}/shared/chats",
    # v0.13.x folder page: its filters (the folder's chat tags and chat
    # authors) and a chat's status on the folder board, behind the folder read check.
    f"/api/v1/folders/{FOLDER_ID}/tags", f"/api/v1/folders/{FOLDER_ID}/users",
    f"/api/v1/folders/{FOLDER_ID}/chats/{FOLDER_ID}/status",
]
DENIED_PATHS = [
    "/api/v1/files/", "/api/v1/files", "/api/v1/files/abc/content", "/api/v1/retrieval/process/text",
    "/api/v1/retrieval/config", "/api/v1/knowledge/", "/api/v1/knowledge/create", "/api/v1/audio/transcriptions",
    "/api/v1/images/generations", "/api/v1/memories/add", "/api/v1/notes/", "/api/v1/channels/",
    "/api/v1/utils/code/execute", "/api/v1/utils/db/download", "/api/v1/pipelines/",
    "/api/v1/scim/v2/Users", "/api/v1/terminals/", "/api/v1/configs/terminal_servers", "/api/v1/search", "/api/v1/skills/",
    "/api/v1/evaluations/feedbacks", "/api/v1/automations/", "/openai/chat/completions",
    "/ollama/api/chat", "/docs", "/openapi.json", "/api/version/updates", "/api/changelog",
    "/api/chat", "/api/v1", "/api/v1/", "/api/", "/api", "/api/v1/chatsX", "/api/v1/auths_x",
    "/API/v1/files/", "/api/v1/files/../files/", "/ws", "/oauthx", "/health/x",
    "/sx", "/s3f2a", "/share", "/S/3f2a",
    # Only the repository rating Action's two buttons.
    "/api/chat/actions/", "/api/chat/actions/community_x", "/api/chat/actions/community_x.up",
    "/api/chat/actions/mainframe_rag_rating", "/api/chat/actions/mainframe_rag_rating.sideways",
    "/api/chat/actions/mainframe_rag_rating.up/x", "/api/chat/actions/mainframe_rag_ratingXup",
    # Folder sharing stays off (ADR-0007 S2): the grant route (its only
    # writer in v0.13.4), the shared-folder list, and any other folder route.
    f"/api/v1/folders/{FOLDER_ID}/access/update", "/api/v1/folders/shared",
    "/api/v1/folders/shared/chats", f"/api/v1/folders/{FOLDER_ID}/update/x",
    f"/api/v1/folders/{FOLDER_ID}/shared", f"/api/v1/folders/{FOLDER_ID}/chats",
    "/api/v1/foldersX", "/api/v1/folders/ABC", "/api/v1/folders/a/b",
    # v0.13.x: the refresh-token session API under the allowed auths
    # prefix, Tether (no admin switch), comments, videos, the notifications
    # inbox and a folder's automations stay refused.
    "/api/v1/auths/sessions", "/api/v1/auths/sessions/", "/api/v1/auths/sessions/refresh",
    "/api/v1/auths/sessions/requests", "/api/v1/auths/sessions/exchange",
    "/api/v1/auths/sessions/3f2a/authorize", "/api/v1/tether/connect", "/api/v1/tether/",
    "/api/v1/comments/", "/api/v1/videos/generations", "/api/v1/notifications/inbox/count",
    f"/api/v1/folders/{FOLDER_ID}/automations", f"/api/v1/folders/{FOLDER_ID}/chats/x/status",
    f"/api/v1/folders/{FOLDER_ID}/chats/{FOLDER_ID}/status/x",
]


def _proxy_conf():
    return (CHART / "files" / "openwebui" / "proxy.nginx.conf").read_text(encoding="utf-8")


def _allow_regexes(conf=None):
    import re
    conf = conf or _proxy_conf()
    block = re.search(r"map \$uri \$owui_allowed \{(.*?)\n    \}", conf, re.DOTALL).group(1)
    # nginx tries a map's regexes in order and the first match decides (a "0"
    # entry carves a denied path out of a broader allowed prefix).
    entries = re.findall(r"^\s*~(\S+)\s+([01]);\s*$", block, re.MULTILINE)
    # Anything the Route list does not admit falls to the installer map, whose
    # own default is deny: deny stays the default for every client.
    assert re.search(r"^\s*default\s+\$owui_installer_allowed;\s*$", block, re.MULTILINE), \
        "unlisted paths must fall to the loopback installer map"
    assert entries, "no allow-list entries"
    return [(re.compile(e), value == "1") for e, value in entries]


def _installer_regexes():
    import re
    conf = _proxy_conf()
    block = re.search(r'map "\$remote_addr \$uri" \$owui_installer_allowed \{(.*?)\n    \}',
                      conf, re.DOTALL).group(1)
    lines = [line.strip() for line in block.strip().splitlines() if line.strip() and
             not line.strip().startswith("#")]
    assert lines[0] == "default 0;", "deny must be the installer map's default"
    entries = [re.fullmatch(r'"~(\^127\\\.0\\\.0\\\.1 /\S+)" 1;', line) for line in lines[1:]]
    assert entries and all(entries), "every installer entry is anchored on the loopback source"
    return [re.compile(m.group(1)) for m in entries]


def _proxy_admits(remote, uri, conf=None):
    """nginx's decision (of the repository file, or of a rendered `conf`): the Route allow-list,
    else the loopback installer map."""
    decided = next((allowed for r, allowed in _allow_regexes(conf) if r.search(uri)), None)
    if decided is not None:
        return decided
    return any(r.search(f"{remote} {uri}") for r in _installer_regexes())


ROUTE_PEER = "10.128.2.17"  # the OpenShift router; never a loopback source
PROMPT_ID = "0b6f9a52-3c1d-4e8f-9a7b-2d4c6e8f0a1b"
INSTALLER_PROMPT_PATHS = [
    "/api/v1/prompts/list", "/api/v1/prompts/create", f"/api/v1/prompts/id/{PROMPT_ID}/update",
    f"/api/v1/prompts/id/{PROMPT_ID}/toggle", f"/api/v1/prompts/id/{PROMPT_ID}/delete",
    # v0.12.4 and later change a prompt's sharing only through this route.
    f"/api/v1/prompts/id/{PROMPT_ID}/access/update",
]
NEVER_PROMPT_PATHS = [
    "/api/v1/prompts/tags", f"/api/v1/prompts/id/{PROMPT_ID}", f"/api/v1/prompts/id/{PROMPT_ID}/history",
    f"/api/v1/prompts/id/{PROMPT_ID}/access/updatex", f"/api/v1/prompts/id/{PROMPT_ID}/update/meta",
    f"/api/v1/prompts/id/{PROMPT_ID}/update/version", "/api/v1/prompts/id/x/update",
    "/api/v1/prompts/create/x", "/api/v1/prompts/listx", "/api/v1/prompts//create",
]


def test_openwebui_proxy_allow_list_admits_exactly_the_pilot_paths():
    for remote in (ROUTE_PEER, "127.0.0.1"):
        for path in ALLOWED_PATHS:
            assert _proxy_admits(remote, path), (remote, path)
        for path in DENIED_PATHS + NEVER_PROMPT_PATHS:
            assert not _proxy_admits(remote, path), (remote, path)


def test_openwebui_proxy_admits_the_prompt_writes_only_from_the_pod_loopback():
    """The shared-prompt installer runs in the pod and connects from 127.0.0.1; prompt
    writes are admitted for that source only, so no Route client reaches one (the chat
    `/` menu reads only GET /api/v1/prompts/, already listed)."""
    assert _proxy_admits(ROUTE_PEER, "/api/v1/prompts/")
    for path in INSTALLER_PROMPT_PATHS:
        assert _proxy_admits("127.0.0.1", path), path
        for remote in (ROUTE_PEER, "127.0.0.2", "10.0.0.1"):
            assert not _proxy_admits(remote, path), (remote, path)
    # The source is a prefix of the decided string: a path cannot carry it.
    assert not _proxy_admits(ROUTE_PEER, "/x 127.0.0.1 /api/v1/prompts/create")


def test_openwebui_proxy_config_matches_the_decoded_uri_and_forwards_the_original_uri():
    """ADR-0007 E1: nginx decides on its decoded, normalised $uri and forwards the request
    line unchanged, so nginx and uvicorn see the same path; anything else is a fixed 403.
    Checked on the default render's one location."""
    import re
    conf = _proxy_conf_rendered(ratings=True, images=False)
    assert re.search(r"^\s*merge_slashes\s+on;", conf, re.MULTILINE)
    assert re.search(r"^\s*server_tokens\s+off;", conf, re.MULTILINE)
    assert re.search(r"^\s*listen\s+8443\s+ssl;", conf, re.MULTILINE)
    assert "server 127.0.0.1:8080;" in conf
    # The URI the upstream sees is the original one: no URI part on proxy_pass,
    # no rewrite of any kind, and nothing else may change $uri before the check.
    proxy_passes = re.findall(r"^\s*proxy_pass\s+(\S+);", conf, re.MULTILINE)
    assert proxy_passes == ["http://owui_upstream"]
    assert not re.search(r"^\s*(rewrite|set\s+\$uri|try_files|alias|root)\b", _proxy_conf(), re.MULTILINE)
    assert re.search(r'if \(\$owui_allowed = 0\) \{\s*return 403 "denied\\n";\s*\}', conf)
    # The check precedes the proxy_pass inside the one location.
    assert conf.index("$owui_allowed = 0") < conf.index("proxy_pass http://")
    assert len(re.findall(r"^\s*location\b", conf, re.MULTILINE)) == 1
    # No request content in logs (ADR-0007 S4): the access log is off.
    assert re.search(r"^\s*access_log\s+off;", conf, re.MULTILINE)
    # Streaming and socket.io upgrade.
    for needle in ("proxy_http_version 1.1;", "proxy_buffering off;", "$http_upgrade", "ssl_protocols TLSv1.2 TLSv1.3;"):
        assert needle in conf, needle
    assert "client_max_body_size 1m;" in conf
    assert "55m" not in conf


def _locations(conf):
    """Each location's match and its directive lines (comments and blanks dropped)."""
    import re
    found = {}
    for match, body in re.findall(r"^        location ([^{]+?) \{\n(.*?)^        \}\n", conf, re.MULTILINE | re.DOTALL):
        found[match] = [line.strip() for line in body.splitlines()
                        if line.strip() and not line.strip().startswith("#")]
    return found


def test_openwebui_proxy_chat_images_location_repeats_the_allow_list_location():
    """With chat images on, the one exact completions location raises only its body
    cap. It repeats every directive of `location /`, the allow-list check first,
    so ADR-0007 E1 is unchanged; nothing else differs."""
    locations = _locations(_proxy_conf())
    assert set(locations) == {"/", "= /api/chat/completions"}
    images = locations["= /api/chat/completions"]
    assert images[0] == "client_max_body_size 55m;"
    assert images[1:] == locations["/"]
    assert locations["/"][:3] == ["if ($owui_allowed = 0) {", 'return 403 "denied\\n";', "}"]
    # The default render keeps the one allow-list location.
    assert set(_locations(_proxy_conf_rendered(ratings=True, images=False))) == {"/"}


def test_openwebui_proxy_completions_cap_fits_the_conversation_images():
    """The browser resends every earlier image of a
    temporary chat each turn. 55m is the smallest whole MiB that holds the
    1 MiB text cap plus 8 images of the agent's per-image byte cap, base64."""
    import math

    from rosetta.config import Settings

    max_bytes = Settings.model_fields["chat_image_max_bytes"].default
    needed = 1024 * 1024 + 8 * 4 * math.ceil(max_bytes / 3)
    assert math.ceil(needed / (1024 * 1024)) == 55
    assert "client_max_body_size 55m;" in CHAT_IMAGES_LOCATION


RATINGS_ALLOW = (
    "        # The repository rating Action's two buttons only (#1255): the handler\n"
    "        # checks the Function is an active, surfaced Action; its id is fixed.\n"
    "        ~^/api/chat/actions/mainframe_rag_rating\\.(up|down)$ 1;\n"
)
# The chat-images location, removed from the render while images are off.
CHAT_IMAGES_LOCATION = (
    "\n"
    "        # Pasted images (#1287), rendered only while chat images are on. The\n"
    "        # browser resends every earlier image of a temporary chat each turn, so\n"
    "        # the completions body carries the conversation's images: 8 images\n"
    "        # (decision 7) x ceil(5242880 * 4 / 3) base64 bytes = 53.3 MiB, plus\n"
    "        # the 1 MiB text cap above, is 54.3 MiB; rounded up to 55m. Every\n"
    '        # directive of "location /" is repeated, the allow-list check included,\n'
    "        # so the allow-list (E1) is unchanged: only this path's body cap grows.\n"
    "        location = /api/chat/completions {\n"
    "            client_max_body_size 55m;\n"
    "            if ($owui_allowed = 0) {\n"
    '                return 403 "denied\\n";\n'
    "            }\n"
    "            proxy_pass http://owui_upstream;\n"
    "            proxy_http_version 1.1;\n"
    "            proxy_set_header Host $http_host;\n"
    "            proxy_set_header X-Forwarded-For $remote_addr;\n"
    "            proxy_set_header X-Forwarded-Proto https;\n"
    "            proxy_set_header Upgrade $http_upgrade;\n"
    "            proxy_set_header Connection $owui_connection;\n"
    "            proxy_buffering off;\n"
    "            proxy_read_timeout 600s;\n"
    "            proxy_send_timeout 600s;\n"
    "        }\n"
)
# sha256 of proxy.nginx.conf without its chat-images location. The images-off
# render must equal it byte for byte; an allow-list change updates this pin
# deliberately.
PRE_1287_PROXY_SHA256 = "9c0cf47f364fc80ee310317945848b9ac6a09ae213e10be26471f4e8f9104926"


def _proxy_conf_rendered(*, ratings, images):
    """The allow-list as rendered: the file without its rating Action block
    when ratings are off and without its chat-images location when
    images are off. Each block occurs exactly once in the file."""
    conf = _proxy_conf()
    assert conf.count(RATINGS_ALLOW) == 1
    assert conf.count(CHAT_IMAGES_LOCATION) == 1
    if not ratings:
        conf = conf.replace(RATINGS_ALLOW, "")
    if not images:
        conf = conf.replace(CHAT_IMAGES_LOCATION, "")
    return conf


def test_openwebui_proxy_images_off_render_is_the_pinned_file():
    assert hashlib.sha256(_proxy_conf_rendered(ratings=True, images=False).encode()).hexdigest() == (
        PRE_1287_PROXY_SHA256)


IMAGES_ON = {"models": {"reasoning": {"chatImagesEnabled": True}}}


@pytest.mark.parametrize("route", [600, 601])
def test_openwebui_proxy_idle_limits_follow_the_route_timeout_only_above_600(owui_chart, route):
    """ROUTE_TIMEOUT_S's seam in the proxy: up to 600 s (the shipped 300 included) the config
    is the repository file byte for byte; above it the read and send idle limits of both
    locations take the Route's value, so the proxy never cuts a wait the Route allows."""
    docs = _owui(owui_chart, {**RATINGS_ON, **IMAGES_ON, "route": {"timeoutSeconds": route}})
    want = _proxy_conf()
    if route > 600:
        for name in ("proxy_read_timeout", "proxy_send_timeout"):
            assert want.count(f"{name} 600s;") == 2
            want = want.replace(f"{name} 600s;", f"{name} {route}s;")
    assert docs["ConfigMap", "rag-openwebui-proxy"]["data"] == {"nginx.conf": want}
    assert docs["Route", "rag-openwebui"]["metadata"]["annotations"] == {
        "haproxy.router.openshift.io/timeout": f"{route}s"}


@pytest.mark.parametrize("images", [False, True], ids=["images-off", "images-on"])
@pytest.mark.parametrize("ratings", [False, True], ids=["ratings-off", "ratings-on"])
def test_openwebui_proxy_configmap_carries_the_repository_config(owui_chart, ratings, images):
    """Ratings and images on: the repository file verbatim. Ratings off: no rating Action
    block, so no /api/chat/actions path is admitted (ADR-0007 E1); images off: no
    completions location, so every body keeps the 1m cap. The proxy checksum follows."""
    extra = {**(RATINGS_ON if ratings else {}), **(IMAGES_ON if images else {})}
    docs = _owui(owui_chart, extra)
    cm = docs["ConfigMap", "rag-openwebui-proxy"]
    text = _proxy_conf_rendered(ratings=ratings, images=images)
    assert ("/api/chat/actions" in text) is ratings
    assert ("location = /api/chat/completions" in text) is images
    if ratings and images:
        assert text == _proxy_conf()
    assert cm["data"] == {"nginx.conf": text}
    assert cm["metadata"]["annotations"] == {
        "rosetta/proxy-config-sha256": hashlib.sha256(text.encode()).hexdigest()}
    annotations = docs["Deployment", "rag-openwebui"]["spec"]["template"]["metadata"]["annotations"]
    assert annotations["checksum/proxy-config"] == hashlib.sha256(text.encode()).hexdigest()
    # Not rendered (and the default render unchanged) when the front end is off.
    default = run_new_template({}, chart=owui_chart)
    assert ("ConfigMap", "rag-openwebui-proxy") not in default


# Open WebUI variables chat images set when on, in place of the
# not-vision-capable model default they set when off.
CHAT_IMAGES_ENV = {"RAG_CHAT_IMAGES", "RAG_FILE_MAX_SIZE", "RAG_FILE_MAX_COUNT",
                   "FILE_IMAGE_COMPRESSION_WIDTH", "FILE_IMAGE_COMPRESSION_HEIGHT", "WEBUI_BANNERS"}


def test_openwebui_chat_images_off_declares_the_models_not_vision_capable(owui_chart):
    """Off (the default), Open WebUI's model default marks
    every model, the docs Pipe's entries included, not image-capable, so the
    browser refuses a paste up front; no image variable is set."""
    env = env_map(_owui(owui_chart)["Deployment", "rag-openwebui"], "openwebui")
    assert json.loads(env["DEFAULT_MODEL_METADATA"]["value"]) == {"capabilities": {"vision": False}}
    assert not CHAT_IMAGES_ENV & set(env)
    # An explicit false renders the Open WebUI objects exactly as unset does.
    explicit = _owui(owui_chart, {"models": {"reasoning": {"chatImagesEnabled": False}}})
    default = _owui(owui_chart)
    for key in (("ConfigMap", "rag-openwebui-proxy"), ("Deployment", "rag-openwebui")):
        assert explicit[key] == default[key], key


def test_openwebui_chat_images_on_sets_the_caps_banner_and_pipe_switch(owui_chart):
    """The Pipe switch, browser caps and one banner replace the model default and the agent
    gets CHAT_IMAGES_ENABLED. The browser caps equal the agent's Settings defaults, so a
    paste the browser admits is one the agent admits."""
    from rosetta.config import Settings

    docs = _owui(owui_chart, IMAGES_ON)
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert set(env) == (OWUI_ENV_NAMES - {"DEFAULT_MODEL_METADATA"}) | CHAT_IMAGES_ENV
    plain = {k: v["value"] for k, v in env.items() if k in CHAT_IMAGES_ENV}
    assert plain["RAG_CHAT_IMAGES"] == "true"
    fields = Settings.model_fields
    # Open WebUI's RAG_FILE_MAX_SIZE is in MB of 1048576 bytes (MessageInput.svelte).
    assert int(plain["RAG_FILE_MAX_SIZE"]) * 1048576 == fields["chat_image_max_bytes"].default
    assert int(plain["RAG_FILE_MAX_COUNT"]) == fields["chat_image_max_count"].default
    assert (int(plain["FILE_IMAGE_COMPRESSION_WIDTH"]) * int(plain["FILE_IMAGE_COMPRESSION_HEIGHT"])
            == fields["chat_image_max_pixels"].default)
    # v0.13.4 BannerModel: a missing or mistyped field drops every banner.
    banners = json.loads(plain["WEBUI_BANNERS"])
    assert len(banners) == 1
    banner = banners[0]
    assert set(banner) == {"id", "type", "content", "dismissible", "timestamp"}
    assert banner["id"] == "rosetta-chat-images" and banner["type"] == "info"
    assert banner["dismissible"] is True and type(banner["timestamp"]) is int
    assert isinstance(banner["content"], str) and "temporary chat" in banner["content"]
    agent = env_map(docs["Deployment", "rag-agent"])
    assert agent["CHAT_IMAGES_ENABLED"]["value"] == "true"


@pytest.mark.parametrize(("days", "images", "live", "replay", "words"), [
    (365, True, True, False, ": for 365 days, or 90 days when z/OS, Splunk or GitLab was used or an error came instead of an answer."),
    (60, False, True, True, (", for 60 days. This includes answers that used z/OS, Splunk or GitLab, and questions that got an error."
                             " The earlier messages of a chat are saved again with each new question in it.")),
    (1, False, False, False, ", for 1 day. This does not include answers that used z/OS, Splunk or GitLab, or questions that got an error."),
])
def test_users_are_told_what_the_feedback_store_keeps_while_it_is_on(owui_chart, days, images, live, replay, words):
    """ADR-0005: the notice stands beside the images one with the days the store purges by, and names
    live and failed turns and the chat's earlier messages as the agent's own keys have them. With the store off it is gone, and the pod
    template with it, so the switch restarts Open WebUI."""
    on_values = {"feedback": {"enabled": True, "secretName": "fb", "retentionDays": days},
                 "networkPolicy": {"enabled": True}, **(IMAGES_ON if images else {})}
    key = "FEEDBACK_LIVE_AND_FAILED_ENABLED"
    on = _owui(owui_chart, {**on_values, "tunables": {"agent": {key: live, "FEEDBACK_REPLAY_ENABLED": replay}}})
    assert env_map(on["Deployment", "rag-agent"])[key]["value"] == str(live).lower()
    banners = json.loads(env_map(on["Deployment", "rag-openwebui"], "openwebui")["WEBUI_BANNERS"]["value"])
    kept = f"rosetta-conversations-kept-{days}" + (f"-{min(days, 90)}" if live else "") + (
        "-chat" if replay else "")
    assert [b["id"] for b in banners] == [*(["rosetta-chat-images"] if images else []), kept]
    notice = banners[-1]
    assert set(notice) == {"id", "type", "content", "dismissible", "timestamp"} and type(notice["timestamp"]) is int
    assert notice["content"] == (
        "Your questions, the answers and your ratings are saved and read by the project team to improve the "
        f"assistant{words} Temporary chats are not saved. Do not paste passwords.")
    off = env_map(_owui(owui_chart, {**on_values, "feedback": {**on_values["feedback"], "enabled": False}})[
        "Deployment", "rag-openwebui"], "openwebui")
    left = json.loads(off["WEBUI_BANNERS"]["value"]) if images else []
    assert [b["id"] for b in left] == (["rosetta-chat-images"] if images else [])
    assert images or "WEBUI_BANNERS" not in off


RESEARCH_ON = {"models": {"reasoning": {"researchModeEnabled": True}}}


def test_the_research_switch_is_the_agents_alone(owui_chart):
    """ADR-0013 D5: follow-up searches belong to the high level, so Open WebUI renders the same."""
    default, docs = _owui(owui_chart), _owui(owui_chart, RESEARCH_ON)
    assert docs["Deployment", "rag-openwebui"] == default["Deployment", "rag-openwebui"]
    assert "RESEARCH_MODE_ENABLED" not in env_map(default["Deployment", "rag-agent"])
    assert env_map(docs["Deployment", "rag-agent"])["RESEARCH_MODE_ENABLED"]["value"] == "true"


def test_openwebui_state_of_play_follows_the_agents_tunable(owui_chart):
    """One site tunable sets the agent's STATE_OF_PLAY_ENABLED and the Pipe's
    RAG_STATE_OF_PLAY; unset or false, the Open WebUI objects render exactly as before."""
    default = _owui(owui_chart)
    plain = env_map(default["Deployment", "rag-openwebui"], "openwebui")
    assert "RAG_STATE_OF_PLAY" not in plain
    off = _owui(owui_chart, {"tunables": {"agent": {"STATE_OF_PLAY_ENABLED": False}}})
    assert off["Deployment", "rag-openwebui"] == default["Deployment", "rag-openwebui"]
    on = _owui(owui_chart, {"tunables": {"agent": {"STATE_OF_PLAY_ENABLED": True}}})
    shown = env_map(on["Deployment", "rag-openwebui"], "openwebui")
    assert set(shown) == set(plain) | {"RAG_STATE_OF_PLAY"}
    assert shown["RAG_STATE_OF_PLAY"]["value"] == "true"
    assert env_map(on["Deployment", "rag-agent"])["STATE_OF_PLAY_ENABLED"]["value"] == "true"


def test_both_pods_reference_one_group_statement_key_only_when_it_is_named(owui_chart):
    """docs/agent.md#user-groups. Unset renders every object as before; the old key of a rotation
    may be missing, so its reference is optional and the agent's alone."""
    default = _owui(owui_chart)
    assert _owui(owui_chart, {"groupStatement": {"secretName": ""}}) == default
    on = _owui(owui_chart, {"groupStatement": {"secretName": "rag-group-statement"}})
    agent = env_map(on["Deployment", "rag-agent"])
    pipe = env_map(on["Deployment", "rag-openwebui"], "openwebui")
    reference = {"secretKeyRef": {"name": "rag-group-statement", "key": "statement-key"}}
    assert agent["GROUP_STATEMENT_KEY"]["valueFrom"] == pipe["RAG_GROUP_STATEMENT_KEY"]["valueFrom"] == reference
    assert agent["PREVIOUS_GROUP_STATEMENT_KEY"]["valueFrom"]["secretKeyRef"]["optional"] is True
    assert set(pipe) - set(env_map(default["Deployment", "rag-openwebui"], "openwebui")) == {"RAG_GROUP_STATEMENT_KEY"}


def test_one_compact_threshold_reaches_the_agent_and_the_docs_pipe(owui_chart):
    """Set, both pods hold the same whole number; unset, both render exactly as before."""
    default = _owui(owui_chart)
    on = _owui(owui_chart, {"tunables": {"agent": {"CHAT_COMPACT_AT_TOKENS": 1000000}}})
    for pod, container, name in (("rag-openwebui", "openwebui", "RAG_CHAT_COMPACT_AT_TOKENS"),
                                 ("rag-agent", None, "CHAT_COMPACT_AT_TOKENS")):
        args = (container,) if container else ()
        plain, shown = env_map(default["Deployment", pod], *args), env_map(on["Deployment", pod], *args)
        assert name not in plain and set(shown) == {*plain, name}
        assert shown[name]["value"] == "1000000"


_KEYS = {"CALLER_MODEL_KEYS_ENABLED": True}
_DEPARTMENTS = {**_KEYS, "DEPARTMENT_KEY_GROUPS": "CORP\\Storage Team=storage"}
_STATEMENT = {"groupStatement": {"secretName": "rag-group-statement"}}


def test_the_model_key_switch_renders_tls_encryption_and_the_agents_department_mount(owui_chart):
    """docs/agent.md#caller-model-keys. The agent keeps its plain port for probes and the scrape;
    the TLS port admits Open WebUI only, and no reference to a department key is in its pod."""
    default = _owui(owui_chart, _STATEMENT)
    assert _owui(owui_chart, {**_STATEMENT, "tunables": {"agent": {"CALLER_MODEL_KEYS_ENABLED": False}}}
                 )["Deployment", "rag-openwebui"] == default["Deployment", "rag-openwebui"]
    on = _owui(owui_chart, {**_STATEMENT, "tunables": {"agent": _DEPARTMENTS}})
    agent, front = on["Deployment", "rag-agent"], on["Deployment", "rag-openwebui"]
    service = on["Service", "rag-agent"]
    certificate = service["metadata"]["annotations"]["service.beta.openshift.io/serving-cert-secret-name"]
    volumes = {v["name"]: v for v in agent["spec"]["template"]["spec"]["volumes"]}
    assert volumes["serving-cert"]["secret"]["secretName"] == certificate != "rag-agent-tls"
    assert volumes["department-keys"]["secret"]["secretName"] == "rag-department-keys"
    container = container_map(agent)["agent"]
    mounts = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}
    assert container["command"] == ["python3", "-m", "rosetta.agent.serve"]
    assert container["args"] == ["--tls-dir", mounts["serving-cert"]]
    env = env_map(agent)
    assert env["DEPARTMENT_KEYS_PATH"]["value"] == mounts["department-keys"]
    assert env["DEPARTMENT_KEY_GROUPS"]["value"] == _DEPARTMENTS["DEPARTMENT_KEY_GROUPS"]
    assert container["readinessProbe"] == container_map(default["Deployment", "rag-agent"])["agent"]["readinessProbe"]
    pipe = env_map(front, "openwebui")
    assert pipe["ENABLE_VALVE_ENCRYPTION"]["value"] == "true"
    host, _, port = pipe["RAG_AGENT_TLS_URL"]["value"].removeprefix("https://").partition(":")
    assert host == f"rag-agent.{service['metadata']['namespace']}.svc"
    assert {p["port"]: p["targetPort"] for p in service["spec"]["ports"]} == {8080: "http", int(port): "https"}
    ca = {v["name"]: v for v in front["spec"]["template"]["spec"]["volumes"]}["service-ca"]["configMap"]
    assert ca["name"] == "openshift-service-ca.crt"
    assert "rag-department-keys" not in json.dumps(front)
    tls_peers = [rule["from"] for rule in on["NetworkPolicy", "rag-agent-ingress"]["spec"]["ingress"]
                 if {"protocol": "TCP", "port": 8443} in rule["ports"]]
    assert tls_peers == [[{"podSelector": {"matchLabels": {"app": "rag-openwebui"}}}]]
    egress = [rule for rule in on["NetworkPolicy", "rag-openwebui"]["spec"]["egress"]
              if rule["to"] == [{"podSelector": {"matchLabels": {"app": "rag-agent"}}}]]
    assert [p["port"] for p in egress[0]["ports"]] == [8080, 8443]


def test_openwebui_retention_defaults_to_30_days_and_cannot_be_unset(owui_chart):
    """A 30-day window, enforced by the purge
    sidecar. Omitting it keeps 30; an explicit null fails the render."""
    with open(CHART / "values.yaml", encoding="utf-8") as f:
        assert yaml.safe_load(f)["openwebui"]["retentionDays"] == 30
    values = base_values()
    values.update(json.loads(json.dumps(OWUI_ON)))
    del values["openwebui"]["retentionDays"]
    docs = run_new_template(values, chart=owui_chart)
    purge = container_map(docs["Deployment", "rag-openwebui"])["chat-purge"]
    assert purge["args"][:2] == ["--days", "30"]
    values["openwebui"]["retentionDays"] = 7
    purge = container_map(run_new_template(values, chart=owui_chart)["Deployment", "rag-openwebui"])["chat-purge"]
    assert purge["args"][:2] == ["--days", "7"]
    values["openwebui"]["retentionDays"] = None
    r = _helm_template_with_values(values, chart=owui_chart)
    assert r.returncode != 0 and "retentionDays" in r.stderr


OWUI_CHAT_ENV = {"share": "USER_PERMISSIONS_CHAT_SHARE",
                 "shareWithAllUsers": "USER_PERMISSIONS_CHAT_ALLOW_PUBLIC_SHARING",
                 "temporaryEnforced": "USER_PERMISSIONS_CHAT_TEMPORARY_ENFORCED"}


@pytest.mark.parametrize("enabled", [None, *OWUI_CHAT_ENV])
def test_openwebui_chat_sharing_and_temporary_chats_are_site_values_off_by_default(owui_chart, enabled):
    """ADR-0007 S2, R3: share links and temporary-chat enforcement are
    site values, off by default, each reaching only its own variable. The
    no-auth "anyone" grant stays pinned off and temporary chats available."""
    with open(CHART / "values.yaml", encoding="utf-8") as f:
        assert yaml.safe_load(f)["openwebui"]["chats"] == {
            "share": False, "shareWithAllUsers": False, "temporaryEnforced": False}
    extra = {"openwebui": {"chats": {enabled: True}}} if enabled else None
    env = env_map(_owui(owui_chart, extra)["Deployment", "rag-openwebui"], "openwebui")
    expected = {"USER_PERMISSIONS_CHAT_SHARE": "false",
                "USER_PERMISSIONS_CHAT_ALLOW_PUBLIC_SHARING": "false",
                "USER_PERMISSIONS_CHAT_TEMPORARY_ENFORCED": "false",
                "USER_PERMISSIONS_CHAT_ALLOW_OPEN_SHARING": "false",
                "USER_PERMISSIONS_CHAT_TEMPORARY": "true"}
    if enabled:
        expected[OWUI_CHAT_ENV[enabled]] = "true"
    assert {k: env[k]["value"] for k in expected} == expected


def test_openwebui_default_model_is_the_medium_level(owui_chart):
    """DEFAULT_MODELS names the docs Pipe's medium entry as Open WebUI v0.13.4 ids it
    (`<Function id>.<entry id>`), so a renamed entry cannot leave the default pointing at a
    model that does not exist. A chat whose model is gone goes on with it."""
    from tests.helpers_openwebui import docs_pipe

    provision = (CHART / "files" / "openwebui" / "provision_pipe.py").read_text(encoding="utf-8")
    (pipe_id,) = re.findall(r'^PIPE_ID = "([a-z_]+)"$', provision, flags=re.MULTILINE)
    dep = _owui(owui_chart)["Deployment", "rag-openwebui"]
    default = env_map(dep, "openwebui")["DEFAULT_MODELS"]["value"]
    (medium,) = [entry.id for entry in docs_pipe.ENTRIES if entry.level == "medium"]
    assert default == f"{pipe_id}.{medium}"


def test_openwebui_chart_ships_the_one_copy_of_the_pipe_and_action_the_installer_binds():
    """The chart's docs Pipe and rating Action are the repository's only copies (tests, the
    dev lane and the evaluator read them there), and the rendered ConfigMap carries their
    bytes under the sha256 annotations the installer checks the mounted files against."""
    import subprocess

    tracked = subprocess.run(["git", "-C", str(CHART.parent.parent), "ls-files", "-z"],
                             capture_output=True, check=True, timeout=60).stdout.decode().split("\0")
    pipe = _owui(CHART, FEEDBACK_ON)["ConfigMap", "rag-openwebui-pipe"]
    for name, annotation in (("docs_pipe.py", "docs-pipe-sha256"), ("rating_action.py", "rating-action-sha256")):
        assert [p for p in tracked if p.rsplit("/", 1)[-1] == name] == [f"charts/rosetta/files/openwebui/{name}"]
        shipped = (CHART / "files" / "openwebui" / name).read_bytes()
        assert pipe["data"][name].encode("utf-8") == shipped
        assert pipe["metadata"]["annotations"][f"rosetta/{annotation}"] == hashlib.sha256(shipped).hexdigest()


def test_mode_deadline_ceiling_stays_within_the_chart_route_timeout():
    """The mode's operation deadline (ADR-0017 D6) has no chart value; its ceiling in code is
    exclusive and may not pass the shipped route timeout, so every accepted value is strictly
    below the route cut, like the request deadline."""
    from pydantic import ValidationError

    from rosetta.config import TOOL_RESEARCH_DEADLINE_CEILING_S, Settings

    values = yaml.safe_load((CHART / "values.yaml").read_text())
    route_timeout = values["route"]["timeoutSeconds"]
    # Strict: a deadline equal to the route timeout races the route cut.
    assert 0 < values["requestDeadlineSeconds"] < route_timeout
    assert route_timeout >= TOOL_RESEARCH_DEADLINE_CEILING_S
    with pytest.raises(ValidationError):
        Settings(_env_file=None, tool_research_deadline_s=float(route_timeout))
    assert Settings(_env_file=None, tool_research_deadline_s=route_timeout - 0.5)


# OpenObserve is the only trace backend (ADR-0006). Tags in base_values; the
# digest pin is enforced at pack/load.
METRICS_ON = {"metrics": {"enabled": True}}


def test_default_render_is_openobserve_only():
    docs = run_new_template({})
    assert not [k for k in docs if "jaeger" in k[1]]
    job = run_new_job_only({"ingest": {"corpusPVC": "c"}})["Job", "ingest"]
    assert ingest_env_map(job)["OTEL_EXPORTER_OTLP_HEADERS"]["valueFrom"]["secretKeyRef"] == {
        "name": "openobserve-credentials", "key": "otlp-headers",
    }
    assert not [k for k in docs if k[0] in ("Route", "Ingress")]
    assert {k for k in docs if "openobserve" in k[1]} == {
        ("Deployment", "openobserve"),
        ("Service", "openobserve"),
        ("PersistentVolumeClaim", "openobserve-data"),
        ("NetworkPolicy", "openobserve-egress-deny"),
    }
    # Metrics are off by default, so no collector objects.
    assert not [k for k in docs if "otelcol" in k[1]]
    env = env_map(docs["Deployment", "rag-agent"])
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"]["value"] == "http://openobserve:5080/api/default"
    assert env["OTEL_EXPORTER_OTLP_HEADERS"]["valueFrom"]["secretKeyRef"] == {
        "name": "openobserve-credentials", "key": "otlp-headers",
    }


def test_openobserve_vanilla_kubernetes_identity_is_opt_in():
    """The OpenObserve image runs as root: OpenShift's restricted-v2 assigns a UID, plain
    Kubernetes (Kind) needs a pinned non-root id with fsGroup so /data is writable.
    otelcol's image already runs as 10001 and never pins one."""
    default = run_new_template({})
    pod = default["Deployment", "openobserve"]["spec"]["template"]["spec"]["securityContext"]
    assert not {"runAsUser", "runAsGroup", "fsGroup"} & set(pod)
    pinned = run_new_template({"openobserve": {"runAsId": 10001}})
    pod = pinned["Deployment", "openobserve"]["spec"]["template"]["spec"]
    assert pod["securityContext"] == {
        "runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001,
        "seccompProfile": {"type": "RuntimeDefault"}}
    c = pod["containers"][0]["securityContext"]
    assert c == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                 "capabilities": {"drop": ["ALL"]}}
    col = run_new_template({**METRICS_ON, "openobserve": {"runAsId": 10001}})["Deployment", "otelcol"]["spec"]["template"]["spec"]
    assert not {"runAsUser", "runAsGroup", "fsGroup"} & set(col["securityContext"])
    assert col["securityContext"]["runAsNonRoot"] is True
    for bad in (0, 70000, "x"):
        assert _helm_template_with_values({**base_values(), "openobserve": {"runAsId": bad}}).returncode != 0


def test_openobserve_backend_contract():
    docs = run_new_template({})
    dep = docs["Deployment", "openobserve"]
    assert dep["spec"]["replicas"] == 1
    assert dep["spec"]["strategy"]["type"] == "Recreate"
    pod = dep["spec"]["template"]["spec"]
    assert pod["securityContext"] == {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}
    c = pod["containers"][0]
    assert c["image"] == "reg.internal/openobserve/openobserve:v1.2.0"
    assert c["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    assert "runAsUser" not in c["securityContext"] and "runAsUser" not in pod["securityContext"]
    for probe in ("readinessProbe", "livenessProbe"):
        assert c[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert c["livenessProbe"]["failureThreshold"] >= 3
    # ADR-0006 G6: v1.2.0 reached 933 MiB at the former limit of 1 GiB.
    assert c["resources"] == {"requests": {"cpu": "100m", "memory": "256Mi"}, "limits": {"cpu": "1", "memory": "2Gi"}}
    env = {e["name"]: e for e in c["env"]}
    assert {n: e["value"] for n, e in env.items() if "value" in e} == {
        "ZO_LOCAL_MODE": "true",
        "ZO_LOCAL_MODE_STORAGE": "disk",
        "ZO_DATA_DIR": "/data",
        "ZO_TELEMETRY": "false",
        "ZO_MODEL_PRICING_ENABLED": "false",
        "ZO_MMDB_DISABLE_DOWNLOAD": "true",
        "ZO_COMPACT_DATA_RETENTION_DAYS": "14",
    }
    for name, key in (("ZO_ROOT_USER_EMAIL", "root-user-email"), ("ZO_ROOT_USER_PASSWORD", "root-user-password")):
        assert "value" not in env[name]
        assert env[name]["valueFrom"]["secretKeyRef"] == {"name": "openobserve-credentials", "key": key}
    svc = docs["Service", "openobserve"]
    assert svc["spec"]["type"] == "ClusterIP"
    assert [p["port"] for p in svc["spec"]["ports"]] == [5080]
    pvc = docs["PersistentVolumeClaim", "openobserve-data"]
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert pvc["spec"]["storageClassName"] == "standard"
    assert pvc["spec"]["resources"]["requests"]["storage"] == "10Gi"
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    sized = run_new_template({"openobserve": {"storage": {"size": "20Gi"}}})
    assert sized["PersistentVolumeClaim", "openobserve-data"]["spec"]["resources"]["requests"][
        "storage"] == "20Gi"
    # OpenObserve does not start below 3 days, and 0 would switch its retention off.
    kept = run_new_template({"openobserve": {"retentionDays": 3650}})["Deployment", "openobserve"]
    assert {"name": "ZO_COMPACT_DATA_RETENTION_DAYS", "value": "3650"} in (
        kept["spec"]["template"]["spec"]["containers"][0]["env"])
    for days in (0, 2, 3651, "14"):
        r = _helm_template_with_values({**base_values(), "openobserve": {"retentionDays": days}})
        assert r.returncode != 0 and "retentionDays" in r.stderr, days


def test_openobserve_egress_policy_denies_all():
    policy = run_new_template({})["NetworkPolicy", "openobserve-egress-deny"]
    spec = policy["spec"]
    assert spec["podSelector"] == {"matchLabels": {"app": "openobserve"}}
    assert spec["policyTypes"] == ["Egress", "Ingress"] and "egress" not in spec
    assert policy_allows(policy, "ns", {}, 5080, {"app": "ingest"})
    assert not policy_allows(policy, "other", {}, 5080, {"app": "ingest"})


def test_external_endpoint_is_the_generic_otlp_escape_hatch():
    docs = run_new_template({"tracing": {"endpoint": "http://collector.platform:4318"}, **METRICS_ON})
    assert not [k for k in docs if "openobserve" in k[1] or "otelcol" in k[1] or "jaeger" in k[1]]
    env = env_map(docs["Deployment", "rag-agent"])
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"]["value"] == "http://collector.platform:4318"
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in env


def test_tracing_off_renders_no_backend_and_needs_no_openobserve_values():
    values = base_values()
    values["tracing"]["enabled"] = False
    del values["openobserve"]
    result = _helm_template_with_values(values)
    assert result.returncode == 0, result.stderr
    kinds = [d["metadata"]["name"] for d in yaml.safe_load_all(result.stdout) if d]
    assert not [n for n in kinds if "openobserve" in n or "otelcol" in n]
    docs = run_new_template({"tracing": {"enabled": False}, **METRICS_ON})
    assert not [k for k in docs if "openobserve" in k[1] or "otelcol" in k[1]]
    assert env_map(docs["Deployment", "rag-agent"])["OTEL_EXPORTER_OTLP_ENDPOINT"].get("value") in (None, "")


def test_collector_contract():
    off = run_new_template({"metrics": {"enabled": True, "collector": {"enabled": False}}})
    assert not [k for k in off if "otelcol" in k[1]]
    assert env_map(off["Deployment", "rag-agent"])["METRICS_ENABLED"]["value"] == "true"
    docs = run_new_template(METRICS_ON)
    assert {k for k in docs if "otelcol" in k[1]} == {
        ("Deployment", "otelcol"),
        ("ConfigMap", "otelcol-config"),
        ("NetworkPolicy", "otelcol-egress"),
    }
    # Stateless and unexposed: no Service of its own, no PVC beyond the existing claims.
    assert ("Service", "otelcol") not in docs
    assert "otelcol" not in "".join(k[1] for k in docs if k[0] == "PersistentVolumeClaim")
    dep = docs["Deployment", "otelcol"]
    pod = dep["spec"]["template"]["spec"]
    assert pod["securityContext"] == {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}
    assert _hardening_violations(pod) == []
    (c,) = pod["containers"]
    assert c["image"] == "reg.internal/otel/opentelemetry-collector-contrib:0.160.0"
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["env"] == [
        {"name": "O2_AUTH", "valueFrom": {"secretKeyRef": {"name": "openobserve-credentials", "key": "metrics-auth"}}}
    ]
    assert {v["mountPath"] for v in c["volumeMounts"] if not v.get("readOnly")} == {"/tmp"}
    assert not [v for v in pod["volumes"] if "persistentVolumeClaim" in v]
    cfg_text = docs["ConfigMap", "otelcol-config"]["data"]["config.yaml"]
    cfg = yaml.safe_load(cfg_text)
    (job,) = cfg["receivers"]["prometheus"]["config"]["scrape_configs"]
    assert job["metrics_path"] == "/metrics"
    # Every agent pod is a target: a name lookup in a headless Service, no right on the Kubernetes API.
    (lookup,) = job["dns_sd_configs"]
    assert "static_configs" not in job and not [k for k in job if k.startswith("kubernetes")]
    assert (lookup["names"], lookup["type"], lookup["port"]) == (["rag-agent-pods"], "A", 8080)
    pods = docs["Service", "rag-agent-pods"]
    assert pods["spec"]["clusterIP"] == "None" and pods["spec"]["publishNotReadyAddresses"] is True
    assert pods["spec"]["selector"] == docs["Deployment", "rag-agent"]["spec"]["selector"]["matchLabels"]
    # The agent's ServiceMonitor must not find it, or the platform scrapes every pod twice.
    assert pods["metadata"]["labels"]["app"] != "rag-agent" and ("Service", "rag-agent-pods") not in off
    # The collector reads its configuration only at start: another text must replace the pod.
    assert dep["spec"]["template"]["metadata"]["annotations"] == {
        "checksum/config": hashlib.sha256(cfg_text.rstrip("\n").encode()).hexdigest()}
    exp = cfg["exporters"]["otlp_http"]
    assert exp["endpoint"] == "http://openobserve:5080/api/default"
    assert exp["headers"] == {"Authorization": "${env:O2_AUTH}"}
    assert cfg["service"]["pipelines"] == {
        "metrics": {"receivers": ["prometheus"], "exporters": ["otlp_http"]}
    }
    assert "openobserve-credentials" not in cfg_text and "Basic" not in cfg_text


def test_collector_egress_allows_only_openobserve_agent_and_dns():
    spec = run_new_template(METRICS_ON)["NetworkPolicy", "otelcol-egress"]["spec"]
    assert spec["podSelector"] == {"matchLabels": {"app": "otelcol"}}
    assert spec["policyTypes"] == ["Egress"]
    assert "ingress" not in spec
    rules = spec["egress"]
    assert len(rules) == 3
    assert rules[0] == {
        "to": [{"podSelector": {"matchLabels": {"app": "openobserve"}}}],
        "ports": [{"protocol": "TCP", "port": 5080}],
    }
    assert rules[1] == {
        "to": [{"podSelector": {"matchLabels": {"app": "rag-agent"}}}],
        "ports": [{"protocol": "TCP", "port": 8080}],
    }
    (dns_peer,) = rules[2]["to"]
    assert set(dns_peer) == {"namespaceSelector"}
    (expr,) = dns_peer["namespaceSelector"]["matchExpressions"]
    assert expr["values"] == ["openshift-dns", "kube-system"]
    assert {p["port"] for p in rules[2]["ports"]} == {53, 5353}
    # No rule has an ipBlock or an empty (everything) peer.
    assert all("ipBlock" not in peer and peer for r in rules for peer in r["to"])


def test_openwebui_adfs_scopes_and_identity_claims_reach_the_pod(owui_chart):
    """AD FS (docs/deploy.md): custom claims reach the ID token only with
    allatclaims, and the e-mail is usually upn. Scopes and the e-mail and
    username claims are site inputs that reach Open WebUI verbatim."""
    oidc = {**OWUI_ON["openwebui"]["oidc"], "scopes": "openid profile email allatclaims",
            "emailClaim": "upn", "usernameClaim": "unique_name"}
    docs = _owui(owui_chart, {"openwebui": {**OWUI_ON["openwebui"], "oidc": oidc}})
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert {k: env[k]["value"] for k in ("OAUTH_SCOPES", "OAUTH_EMAIL_CLAIM", "OAUTH_USERNAME_CLAIM")} == {
        "OAUTH_SCOPES": "openid profile email allatclaims", "OAUTH_EMAIL_CLAIM": "upn",
        "OAUTH_USERNAME_CLAIM": "unique_name"}
    assert set(env) == OWUI_ENV_NAMES


def test_openwebui_keeps_the_raw_id_token_out_of_browser_cookies(owui_chart):
    """v0.13.4 sets the raw ID token as a cookie unless ENABLE_OAUTH_ID_TOKEN_COOKIE is
    false and never reads it back; on the sign-in callback it counts against the
    proxy's 4 KiB response-header buffer, so a large group claim fails sign-in (502)."""
    env = env_map(_owui(owui_chart)["Deployment", "rag-openwebui"], "openwebui")
    assert env["ENABLE_OAUTH_ID_TOKEN_COOKIE"] == {"name": "ENABLE_OAUTH_ID_TOKEN_COOKIE",
                                                   "value": "false"}


def test_openwebui_group_roles_render_domain_qualified_names_verbatim(owui_chart):
    r"""With LDAP-attribute-only IdP rules the roles claim is tokenGroups and role lists are
    DOMAIN\group names; the schema accepts the backslash and Helm's quote keeps it, so the
    pod gets the exact value Open WebUI compares case-sensitively."""
    oidc = {**OWUI_ON["openwebui"]["oidc"], "groupClaim": "groups", "rolesClaim": "groups",
            "allowedRoles": "CORP\\docs-users,CORP\\docs-readers",
            "adminRoles": "CORP\\docs-admins"}
    docs = _owui(owui_chart, {"openwebui": {**OWUI_ON["openwebui"], "oidc": oidc}})
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert {k: env[k]["value"] for k in ("OAUTH_ALLOWED_ROLES", "OAUTH_ADMIN_ROLES",
                                         "OAUTH_ROLES_CLAIM", "OAUTH_GROUP_CLAIM")} == {
        "OAUTH_ALLOWED_ROLES": "CORP\\docs-users,CORP\\docs-readers",
        "OAUTH_ADMIN_ROLES": "CORP\\docs-admins",
        "OAUTH_ROLES_CLAIM": "groups", "OAUTH_GROUP_CLAIM": "groups"}


# --- Team-tool gateways: the Splunk gateway (ADR-0015) and its Open WebUI
# registration (ADR-0010 TD1/TD3/TD8). Synthetic inputs only.

SPLUNK_KEYS = {
    ("ConfigMap", "rag-splunk-gateway"), ("Deployment", "rag-splunk-gateway"),
    ("Service", "rag-splunk-gateway"), ("NetworkPolicy", "rag-splunk-gateway"),
}
SPLUNK_CA = "-----BEGIN CERTIFICATE-----\nU1BMVU5LLVRFU1QtQ0E=\n-----END CERTIFICATE-----\n"
SPLUNK_MOUNT = "/etc/mainframe-rag/splunk-gateway"


def _splunk_config(mode: str = "bearer", **backend) -> str:
    """A gateway configuration in the documented shape (team-tools.md), synthetic names."""
    cfg = {
        "gateway": "splunk",
        "limits": {"tool_timeout_s": 60},
        "backend": {
            "base_url": "https://splunk.example.test:8089",
            "ca_file": f"{SPLUNK_MOUNT}/ca-bundle.crt",
            "allowed_indexes": ["app_test"],
            "templates": [{
                "name": "errors_by_host", "description": "Errors per host.", "indexes": ["app_test"],
                "search": 'host="{host}" | stats count by host',
                "params": {"host": {"type": "identifier"}},
            }],
            **backend,
        },
    }
    if mode == "oidc":
        cfg["auth"] = {
            "issuer": "https://idp.example.test/adfs", "audience": "urn:team-tools:splunk",
            "jwks_url": "https://idp.example.test/adfs/keys", "allowed_groups": ["team-example"],
        }
        cfg["token_exchange"] = {
            "token_endpoint": "https://idp.example.test/token", "client_id": "c", "audience": "urn:team-tools:splunk",
            "client_secret_env": "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET",
        }
    return json.dumps(cfg, indent=2)


def _splunk_values(mode: str = "bearer", splunk: dict | None = None, **top) -> dict:
    """The Splunk gateway on, for every sign-in role, with a Team model."""
    values = {**json.loads(json.dumps(OWUI_ON)), **_live_source_values()}
    values["models"] = {"reasoning": {"baseUrl": "https://litellm.example.invalid/v1", "model": "reasoning-test"}}
    values["gateway"] = {"apiKeySecretName": "gw-keys"}
    values["teamTools"] = {
        "model": {"egress": {"cidrs": ["198.51.100.0/24"], "port": 4443}},
        "splunk": {
            "enabled": True, "authMode": mode, "secretName": "splunk-gw",
            "config": _splunk_config(mode), "caBundle": SPLUNK_CA,
            "splunkEgress": {"cidrs": ["203.0.113.10/32"], "port": 8089},
            "idpEgress": {"cidrs": ["192.0.2.64/26"], "port": 443},
            **(splunk or {}),
        },
    }
    for key, val in top.items():
        values[key] = val
    return values


def _splunk(chart, mode="bearer", splunk=None, **top):
    return run_new_template(_splunk_values(mode, splunk, **top), chart=chart)


def _splunk_render(chart, values):
    merged = merge_values(base_values(), values)
    return _helm_template_with_values(merged, chart=chart)


def _expand_k8s_env(value: str, env: dict) -> str:
    """Independent model of kubelet dependent-variable expansion: $(NAME) of a
    variable defined earlier becomes its value; $$ escapes; unknown stays."""
    return re.sub(r"\$\$|\$\(([A-Za-z_][A-Za-z0-9_]*)\)",
                  lambda m: "$" if m.group(0) == "$$" else env.get(m.group(1), m.group(0)), value)


def test_team_tools_off_by_default_change_nothing(owui_chart):
    """Default off: an explicit off render equals the default, Open WebUI keeps its
    tool servers and model connections off, and nothing names a gateway."""
    default = _owui(owui_chart)
    off = _owui(owui_chart, {"teamTools": {"splunk": {"enabled": False}}})
    assert off == default
    env = env_map(default["Deployment", "rag-openwebui"], "openwebui")
    assert env["ENABLE_OPENAI_API"]["value"] == "false"
    assert env["ENABLE_TOOL_SERVERS"]["value"] == "false"
    assert env["ENABLE_TOOLS"]["value"] == "false"
    for name in ("TOOL_SERVER_CONNECTIONS", "OPENAI_API_KEYS", "OPENAI_API_BASE_URLS", "OPENAI_API_CONFIGS",
                 "ROSETTA_TEAM_MODEL_KEY"):
        assert name not in env
    assert not any("splunk" in name for _, name in default)
    # The gateway's inputs alone, while it is off, render nothing either.
    inputs = _splunk_values(splunk={"enabled": False})
    assert _splunk_render(owui_chart, inputs).stdout == _splunk_render(owui_chart, json.loads(json.dumps({**OWUI_ON, **_live_source_values(), "models": inputs["models"], "gateway": inputs["gateway"]}))).stdout


def test_splunk_gateway_enabled_adds_its_objects_and_only_touches_open_webui(owui_chart):
    on = _splunk(owui_chart)
    off = run_new_template(merge_values(_splunk_values(splunk={"enabled": False}), {}), chart=owui_chart)
    assert set(on) - set(off) == SPLUNK_KEYS
    changed = {key for key, doc in off.items() if on[key] != doc}
    assert changed == {("Deployment", "rag-openwebui"), ("NetworkPolicy", "rag-openwebui"),
                       ("ConfigMap", "rag-openwebui-pipe")}


def test_splunk_gateway_workload_contract(owui_chart):
    docs = _splunk(owui_chart)
    dep = docs["Deployment", "rag-splunk-gateway"]
    spec = dep["spec"]
    assert spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"}
    pod = spec["template"]["spec"]
    assert _hardening_violations(pod) == []
    assert pod["automountServiceAccountToken"] is False
    (c,) = pod["containers"]
    assert c["image"] == docs["Deployment", "rag-agent"]["spec"]["template"]["spec"]["containers"][0]["image"]
    assert c["command"] == ["python3", "-m", "rosetta.gateways.splunk"]
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["resources"] == {"requests": {"cpu": "50m", "memory": "128Mi"},
                              "limits": {"cpu": "500m", "memory": "512Mi"}}
    for probe in ("readinessProbe", "livenessProbe", "startupProbe"):
        assert c[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
    env = env_map(dep, "gateway")
    assert env["GATEWAY_CONFIG_FILE"]["value"] == f"{SPLUNK_MOUNT}/config.json"
    assert env["SPLUNK_AUTH_MODE"]["value"] == "bearer"
    # Secret references only, never values.
    assert env["SPLUNK_MCP_TOKEN"]["valueFrom"] == {"secretKeyRef": {"name": "splunk-gw", "key": "splunk-mcp-token"}}
    assert env["SPLUNK_GATEWAY_BEARER_SECRET"]["valueFrom"] == {"secretKeyRef": {"name": "splunk-gw", "key": "bearer-secret"}}
    assert "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET" not in env
    assert {k for k, v in env.items() if "value" in v} == {"GATEWAY_CONFIG_FILE", "SPLUNK_AUTH_MODE"}
    mounts = {m["name"]: m for m in c["volumeMounts"]}
    assert mounts["config"] == {"name": "config", "mountPath": SPLUNK_MOUNT, "readOnly": True}
    assert mounts["tmp"]["mountPath"] == "/tmp"
    _assert_app_read_only_paths(pod, "gateway", {"/tmp"})
    cm = docs["ConfigMap", "rag-splunk-gateway"]
    # The site's files reach the pod byte for byte.
    assert cm["data"] == {"config.json": _splunk_config(), "ca-bundle.crt": SPLUNK_CA}
    assert json.loads(cm["data"]["config.json"])["backend"]["ca_file"] == f"{SPLUNK_MOUNT}/ca-bundle.crt"
    svc = docs["Service", "rag-splunk-gateway"]["spec"]
    assert svc["type"] == "ClusterIP" and svc["selector"] == {"app": "rag-splunk-gateway"}
    assert [(p["port"], p["targetPort"]) for p in svc["ports"]] == [(8080, "http")]


def test_splunk_gateway_config_change_rolls_the_pod(owui_chart):
    a = _splunk(owui_chart)["Deployment", "rag-splunk-gateway"]
    b = _splunk(owui_chart, splunk={"config": _splunk_config(timeout_s=40)})["Deployment", "rag-splunk-gateway"]
    c = _splunk(owui_chart, splunk={"caBundle": SPLUNK_CA + SPLUNK_CA})["Deployment", "rag-splunk-gateway"]
    sums = {d["spec"]["template"]["metadata"]["annotations"]["checksum/config"] for d in (a, b, c)}
    assert len(sums) == 3


def test_open_webui_registers_the_gateway_for_the_team_model_bearer(owui_chart):
    """ADR-0010 TD1/TD3/TD8: one LiteLLM connection limited to the reasoning model with Open
    WebUI's own key (ADR-0014 D6); the gateway as an MCP tool server, bearer from the Secret
    via kubelet expansion, admin-only until tool_grants.py fills its grants; task model empty,
    tools off."""
    docs = _splunk(owui_chart)
    dep = docs["Deployment", "rag-openwebui"]
    env = env_map(dep, "openwebui")
    assert env["ENABLE_OPENAI_API"]["value"] == "true"
    assert env["ENABLE_TOOL_SERVERS"]["value"] == "true"
    assert env["ENABLE_TOOLS"]["value"] == "false"
    assert env["ENABLE_OLLAMA_API"]["value"] == "false"
    assert env["OPENAI_API_BASE_URLS"]["value"] == "https://litellm.example.invalid/v1"
    assert env["OPENAI_API_KEYS"]["valueFrom"] == {"secretKeyRef": {"name": "gw-keys", "key": "openwebui-llm-api-key"}}
    assert json.loads(env["OPENAI_API_CONFIGS"]["value"]) == {
        "0": {"enable": True, "model_ids": ["reasoning-test"], "prefix_id": "team"}}
    for name in ("TASK_MODEL", "TASK_MODEL_EXTERNAL"):
        assert env[name]["value"] == ""
    for name in ("ENABLE_TITLE_GENERATION", "ENABLE_TAGS_GENERATION", "ENABLE_FOLLOW_UP_GENERATION",
                 "ENABLE_AUTOCOMPLETE_GENERATION", "ENABLE_SEARCH_QUERY_GENERATION",
                 "ENABLE_RETRIEVAL_QUERY_GENERATION"):
        assert env[name]["value"] == "false", name
    assert env["ROSETTA_SPLUNK_GATEWAY_KEY"]["valueFrom"] == {"secretKeyRef": {"name": "splunk-gw", "key": "bearer-secret"}}
    order = [e["name"] for e in container_map(dep)["openwebui"]["env"]]
    # Kubelet expands $(NAME) only for a variable defined earlier in the list.
    assert order.index("ROSETTA_SPLUNK_GATEWAY_KEY") < order.index("TOOL_SERVER_CONNECTIONS")
    raw = env["TOOL_SERVER_CONNECTIONS"]["value"]
    secret = "0123456789abcdef" * 4
    (conn,) = json.loads(_expand_k8s_env(raw, {"ROSETTA_SPLUNK_GATEWAY_KEY": secret}))
    assert conn == {
        "type": "mcp", "url": "http://rag-splunk-gateway:8080/mcp", "path": "",
        "auth_type": "bearer", "key": secret,
        "config": {"enable": True, "access_grants": []},
        "info": {"id": "splunk", "name": "Splunk",
                 "description": "Read-only Splunk searches from site templates (team gateway)"},
    }
    assert secret not in raw
    # Only the Open WebUI container gets the credentials; the purge sidecar none.
    purge = {e["name"] for e in container_map(dep)["chat-purge"].get("env", [])}
    assert not purge & {"ROSETTA_SPLUNK_GATEWAY_KEY", "OPENAI_API_KEYS", "TOOL_SERVER_CONNECTIONS"}


def test_the_team_model_reads_open_webuis_own_key_even_with_a_shared_key(owui_chart):
    """ADR-0010 TD3: the shared key never reaches Open WebUI."""
    docs = _splunk(owui_chart, gateway={"apiKeySecretName": "gw-keys", "apiKeySecretKey": "api-key"})
    env = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert env["OPENAI_API_KEYS"]["valueFrom"] == {"secretKeyRef": {"name": "gw-keys", "key": "openwebui-llm-api-key"}}
    agent = env_map(docs["Deployment", "rag-agent"], "agent")
    assert agent["LLM_API_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "gw-keys", "key": "api-key"}


def test_oidc_mode_forwards_the_user_token_and_reaches_the_idp(owui_chart):
    docs = _splunk(owui_chart, mode="oidc")
    owui = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    (conn,) = json.loads(owui["TOOL_SERVER_CONNECTIONS"]["value"])
    assert conn["auth_type"] == "system_oauth" and conn["key"] == ""
    assert "ROSETTA_SPLUNK_GATEWAY_KEY" not in owui
    gw = env_map(docs["Deployment", "rag-splunk-gateway"], "gateway")
    assert gw["SPLUNK_AUTH_MODE"]["value"] == "oidc"
    assert "SPLUNK_GATEWAY_BEARER_SECRET" not in gw
    assert gw["SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"]["valueFrom"] == {"secretKeyRef": {
        "name": "splunk-gw", "key": "token-exchange-client-secret", "optional": True}}
    policy = docs["NetworkPolicy", "rag-splunk-gateway"]
    assert _owui_egress_allows(policy, "ns", {}, "192.0.2.70", "TCP", 443)
    bearer = _splunk(owui_chart)["NetworkPolicy", "rag-splunk-gateway"]
    assert not _owui_egress_allows(bearer, "ns", {}, "192.0.2.70", "TCP", 443)


def test_splunk_gateway_policies_admit_open_webui_only_and_reach_splunk_only(owui_chart):
    docs = _splunk(owui_chart)
    gw = docs["NetworkPolicy", "rag-splunk-gateway"]
    assert gw["spec"]["podSelector"] == {"matchLabels": {"app": "rag-splunk-gateway"}}
    assert set(gw["spec"]["policyTypes"]) == {"Ingress", "Egress"}
    assert policy_allows(gw, "ns", {}, 8080, {"app": "rag-openwebui"})
    for labels in ({"app": "rag-agent"}, {"app": "rag-feedback"}, {}):
        assert not policy_allows(gw, "ns", {}, 8080, labels)
    assert not policy_allows(gw, "other", {"kubernetes.io/metadata.name": "other"}, 8080, {"app": "rag-openwebui"})
    assert _owui_egress_allows(gw, "ns", {}, "203.0.113.10", "TCP", 8089)
    assert not _owui_egress_allows(gw, "ns", {}, "203.0.113.11", "TCP", 8089)
    assert not _owui_egress_allows(gw, "ns", {}, "203.0.113.10", "TCP", 443)
    assert not _owui_egress_allows(gw, "ns", {}, "198.51.100.1", "TCP", 4443)
    owui = docs["NetworkPolicy", "rag-openwebui"]
    assert _owui_egress_allows(owui, "ns", {"app": "rag-splunk-gateway"}, "10.0.0.9", "TCP", 8080)
    assert _owui_egress_allows(owui, "ns", {}, "198.51.100.1", "TCP", 4443)
    assert not _owui_egress_allows(owui, "ns", {}, "203.0.113.10", "TCP", 8089)
    # Rendered whatever networkPolicy.enabled says: it is the gateway's ingress control.
    off = _splunk(owui_chart, networkPolicy={"enabled": False, "allowedNamespaces": []})
    assert ("NetworkPolicy", "rag-splunk-gateway") in off


def test_splunk_gateway_dns_egress_reaches_cluster_dns_only(owui_chart):
    gw = _splunk(owui_chart)["NetworkPolicy", "rag-splunk-gateway"]
    for ns in ("openshift-dns", "kube-system"):
        assert _owui_egress_allows(gw, ns, {}, "10.0.0.10", "UDP", 53)
    assert not _owui_egress_allows(gw, "ns", {}, "10.0.0.10", "UDP", 53)
    assert not _owui_egress_allows(gw, "other", {}, "10.0.0.10", "UDP", 53)
    assert not _owui_egress_allows(gw, "openshift-dns", {}, "10.0.0.10", "TCP", 8089)


def test_open_webui_trusts_the_site_ca_bundle_to_reach_litellm(owui_chart):
    values = _splunk_values()
    values["gateway"]["caConfigMapName"] = "site-ca"
    docs = run_new_template(values, chart=owui_chart)
    dep = docs["Deployment", "rag-openwebui"]
    env = env_map(dep, "openwebui")
    assert env["SSL_CERT_FILE"]["value"] == env["REQUESTS_CA_BUNDLE"]["value"] == "/etc/gateway-ca/ca-bundle.crt"
    mounts = {m["name"]: m for m in container_map(dep)["openwebui"]["volumeMounts"]}
    assert mounts["gateway-ca"] == {"name": "gateway-ca", "mountPath": "/etc/gateway-ca", "readOnly": True}
    vols = {v["name"]: v for v in dep["spec"]["template"]["spec"]["volumes"]}
    assert vols["gateway-ca"]["configMap"] == {"name": "site-ca", "items": [{"key": "ca-bundle.crt", "path": "ca-bundle.crt"}]}
    # Off: the docs front end never mounts the gateway CA (unchanged).
    off = _splunk_values(splunk={"enabled": False})
    off["gateway"]["caConfigMapName"] = "site-ca"
    owui = run_new_template(off, chart=owui_chart)["Deployment", "rag-openwebui"]
    assert "SSL_CERT_FILE" not in env_map(owui, "openwebui")
    # With the IdP CA too, the render refuses (one trust file per container).
    values["openwebui"]["oidc"] = {**values["openwebui"]["oidc"], "caBundle": FAKE_CA}
    r = _splunk_render(owui_chart, values)
    assert r.returncode != 0 and "put the IdP CA into it and leave openwebui.oidc.caBundle unset" in r.stderr


def test_the_shipped_example_configuration_fits_the_chart(owui_chart):
    """deploy/gateways/splunk-gateway.example.json (also loaded in test_gateway_splunk.py)
    passes the chart's checks unchanged and reaches the ConfigMap byte for byte."""
    text = (REPO / "deploy" / "gateways" / "splunk-gateway.example.json").read_text(encoding="utf-8")
    docs = _splunk(owui_chart, "oidc", {"config": text})
    assert docs["ConfigMap", "rag-splunk-gateway"]["data"]["config.json"] == text


# --- Team-tool gateways: the GitLab gateway (ADR-0014) beside or instead of Splunk, each
# with its own Team model registration. Synthetic inputs only.

GITLAB_KEYS = {
    ("ConfigMap", "rag-gitlab-gateway"), ("Deployment", "rag-gitlab-gateway"),
    ("Service", "rag-gitlab-gateway"), ("NetworkPolicy", "rag-gitlab-gateway"),
}
GITLAB_CA = "-----BEGIN CERTIFICATE-----\nR0lUTEFCLVRFU1QtQ0E=\n-----END CERTIFICATE-----\n"
GITLAB_MOUNT = "/etc/mainframe-rag/gitlab-gateway"


def _gitlab_config(mode: str = "bearer", **backend) -> str:
    """A GitLab gateway configuration in the documented shape (team-tools.md), synthetic names."""
    cfg: dict = {
        "gateway": "gitlab",
        "backend": {
            "base_url": "https://gitlab.example.test",
            "ca_file": f"{GITLAB_MOUNT}/ca-bundle.crt",
            "allowed_groups": ["team-example"],
            **backend,
        },
    }
    if mode == "oidc":
        cfg["auth"] = {
            "issuer": "https://idp.example.test/adfs", "audience": "urn:team-tools:gitlab",
            "jwks_url": "https://idp.example.test/adfs/keys", "allowed_groups": ["team-example"],
        }
        cfg["token_exchange"] = {
            "token_endpoint": "https://idp.example.test/token", "client_id": "c", "audience": "urn:team-tools:gitlab",
            "client_secret_env": "GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET",
        }
    return json.dumps(cfg, indent=2)


def _gitlab_values(mode: str = "bearer", gitlab: dict | None = None, splunk: bool = False, **top) -> dict:
    """The GitLab gateway on, for every sign-in role, with a Team model; Splunk off unless
    `splunk` (then in bearer mode, as _splunk_values)."""
    values = _splunk_values(splunk=None if splunk else {"enabled": False}, **top)
    values["teamTools"]["gitlab"] = {
        "enabled": True, "authMode": mode, "secretName": "gitlab-gw",
        "config": _gitlab_config(mode), "caBundle": GITLAB_CA,
        "gitlabEgress": {"cidrs": ["203.0.113.30/32"], "port": 443},
        "idpEgress": {"cidrs": ["192.0.2.64/26"], "port": 443},
        **(gitlab or {}),
    }
    return values


def _gitlab(chart, mode="bearer", gitlab=None, splunk=False, **top):
    return run_new_template(_gitlab_values(mode, gitlab, splunk, **top), chart=chart)


def test_gitlab_gateway_off_by_default_changes_nothing(owui_chart):
    """Default off: an explicit off render equals the default, and the gateway's inputs
    alone, while it is off, render nothing either (with Splunk off and with Splunk on)."""
    default = _owui(owui_chart)
    assert _owui(owui_chart, {"teamTools": {"gitlab": {"enabled": False}}}) == default
    assert not any("gitlab" in name for _, name in default)
    off = _gitlab_values(gitlab={"enabled": False})
    bare = json.loads(json.dumps({**OWUI_ON, **_live_source_values(), "models": off["models"], "gateway": off["gateway"]}))
    assert _splunk_render(owui_chart, off).stdout == _splunk_render(owui_chart, bare).stdout
    with_splunk = _gitlab_values(gitlab={"enabled": False}, splunk=True)
    assert _splunk_render(owui_chart, with_splunk).stdout == _splunk_render(owui_chart, _splunk_values()).stdout


def test_gitlab_gateway_alone_adds_its_objects_and_only_touches_open_webui(owui_chart):
    on = _gitlab(owui_chart)
    off = run_new_template(_gitlab_values(gitlab={"enabled": False}), chart=owui_chart)
    assert set(on) - set(off) == GITLAB_KEYS
    assert not SPLUNK_KEYS & set(on)
    changed = {key for key, doc in off.items() if on[key] != doc}
    assert changed == {("Deployment", "rag-openwebui"), ("NetworkPolicy", "rag-openwebui"),
                       ("ConfigMap", "rag-openwebui-pipe")}


def test_gitlab_gateway_workload_contract(owui_chart):
    docs = _gitlab(owui_chart)
    dep = docs["Deployment", "rag-gitlab-gateway"]
    spec = dep["spec"]
    assert spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"}
    pod = spec["template"]["spec"]
    assert _hardening_violations(pod) == []
    assert pod["automountServiceAccountToken"] is False
    (c,) = pod["containers"]
    assert c["image"] == docs["Deployment", "rag-agent"]["spec"]["template"]["spec"]["containers"][0]["image"]
    assert c["command"] == ["python3", "-m", "rosetta.gateways.gitlab"]
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["resources"] == {"requests": {"cpu": "50m", "memory": "128Mi"},
                              "limits": {"cpu": "500m", "memory": "512Mi"}}
    for probe in ("readinessProbe", "livenessProbe", "startupProbe"):
        assert c[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
    env = env_map(dep, "gateway")
    # The names the gateway reads (gitlab.py AUTH_MODE_ENV, TOKEN_ENV, BEARER_SECRET_ENV).
    assert env["GATEWAY_CONFIG_FILE"]["value"] == f"{GITLAB_MOUNT}/config.json"
    assert env["GITLAB_AUTH_MODE"]["value"] == "bearer"
    assert env["GITLAB_TOKEN"]["valueFrom"] == {"secretKeyRef": {"name": "gitlab-gw", "key": "gitlab-token"}}
    assert env["GITLAB_GATEWAY_BEARER_SECRET"]["valueFrom"] == {"secretKeyRef": {"name": "gitlab-gw", "key": "bearer-secret"}}
    assert "GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET" not in env
    assert {k for k, v in env.items() if "value" in v} == {"GATEWAY_CONFIG_FILE", "GITLAB_AUTH_MODE"}
    mounts = {m["name"]: m for m in c["volumeMounts"]}
    assert mounts["config"] == {"name": "config", "mountPath": GITLAB_MOUNT, "readOnly": True}
    assert mounts["tmp"]["mountPath"] == "/tmp"
    _assert_app_read_only_paths(pod, "gateway", {"/tmp"})
    cm = docs["ConfigMap", "rag-gitlab-gateway"]
    assert cm["data"] == {"config.json": _gitlab_config(), "ca-bundle.crt": GITLAB_CA}
    svc = docs["Service", "rag-gitlab-gateway"]["spec"]
    assert svc["type"] == "ClusterIP" and svc["selector"] == {"app": "rag-gitlab-gateway"}
    assert [(p["port"], p["targetPort"]) for p in svc["ports"]] == [(8080, "http")]
    assert not any(kind == "Route" and "gitlab" in name for kind, name in docs)


def test_gitlab_gateway_config_change_rolls_the_pod(owui_chart):
    a = _gitlab(owui_chart)["Deployment", "rag-gitlab-gateway"]
    b = _gitlab(owui_chart, gitlab={"config": _gitlab_config(timeout_s=10)})["Deployment", "rag-gitlab-gateway"]
    c = _gitlab(owui_chart, gitlab={"caBundle": GITLAB_CA + GITLAB_CA})["Deployment", "rag-gitlab-gateway"]
    sums = {d["spec"]["template"]["metadata"]["annotations"]["checksum/config"] for d in (a, b, c)}
    assert len(sums) == 3


GITLAB_CONNECTION_INFO = {"id": "gitlab", "name": "GitLab",
                          "description": "Read-only GitLab projects, merge requests, issues and pipelines (team gateway)"}


def test_open_webui_registers_the_gitlab_gateway_alone_for_the_team_model(owui_chart):
    """ADR-0014 D6 and ADR-0010 TD1/TD3: the same Team model connection as Splunk's, with the
    GitLab gateway as the one MCP tool server; bearer from the Secret via kubelet expansion."""
    docs = _gitlab(owui_chart)
    dep = docs["Deployment", "rag-openwebui"]
    env = env_map(dep, "openwebui")
    assert env["ENABLE_OPENAI_API"]["value"] == "true"
    assert env["ENABLE_TOOL_SERVERS"]["value"] == "true"
    assert env["ENABLE_TOOLS"]["value"] == "false"
    assert env["OPENAI_API_KEYS"]["valueFrom"] == {"secretKeyRef": {"name": "gw-keys", "key": "openwebui-llm-api-key"}}
    assert json.loads(env["OPENAI_API_CONFIGS"]["value"]) == {
        "0": {"enable": True, "model_ids": ["reasoning-test"], "prefix_id": "team"}}
    assert env["TASK_MODEL_EXTERNAL"]["value"] == ""
    assert "ROSETTA_SPLUNK_GATEWAY_KEY" not in env
    assert env["ROSETTA_GITLAB_GATEWAY_KEY"]["valueFrom"] == {"secretKeyRef": {"name": "gitlab-gw", "key": "bearer-secret"}}
    order = [e["name"] for e in container_map(dep)["openwebui"]["env"]]
    assert order.index("ROSETTA_GITLAB_GATEWAY_KEY") < order.index("TOOL_SERVER_CONNECTIONS")
    raw = env["TOOL_SERVER_CONNECTIONS"]["value"]
    secret = "fedcba9876543210" * 4
    (conn,) = json.loads(_expand_k8s_env(raw, {"ROSETTA_GITLAB_GATEWAY_KEY": secret}))
    assert conn == {
        "type": "mcp", "url": "http://rag-gitlab-gateway:8080/mcp", "path": "",
        "auth_type": "bearer", "key": secret,
        "config": {"enable": True, "access_grants": []},
        "info": GITLAB_CONNECTION_INFO,
    }
    assert secret not in raw
    purge = {e["name"] for e in container_map(dep)["chat-purge"].get("env", [])}
    assert not purge & {"ROSETTA_GITLAB_GATEWAY_KEY", "OPENAI_API_KEYS", "TOOL_SERVER_CONNECTIONS"}


@pytest.mark.parametrize("values", [_splunk_values, _gitlab_values], ids=["splunk", "gitlab"])
@pytest.mark.parametrize("mode", ["bearer", "oidc"])
def test_one_gateway_keeps_the_one_team_connection(owui_chart, values, mode):
    """One gateway on: the single connection entry, model id prefix and direct Secret reference
    stay as they were; the per-gateway entries are for several gateways only."""
    env = env_map(run_new_template(values(mode), chart=owui_chart)["Deployment", "rag-openwebui"], "openwebui")
    assert "ROSETTA_TEAM_MODEL_KEY" not in env
    assert env["OPENAI_API_BASE_URLS"] == {"name": "OPENAI_API_BASE_URLS", "value": "https://litellm.example.invalid/v1"}
    assert env["OPENAI_API_KEYS"] == {"name": "OPENAI_API_KEYS", "valueFrom": {
        "secretKeyRef": {"name": "gw-keys", "key": "openwebui-llm-api-key"}}}
    assert json.loads(env["OPENAI_API_CONFIGS"]["value"]) == {
        "0": {"enable": True, "model_ids": ["reasoning-test"], "prefix_id": "team"}}


def test_both_gateways_get_a_team_model_each_and_keep_their_own_objects(owui_chart):
    """Splunk and GitLab together: each gateway's objects are those it renders alone, Open WebUI
    lists both tool servers (Splunk first) under one grant, and reaches both gateways. Each tool
    set gets its own Team model id (ADR-0010 TD1, ADR-0011 D4): one connection entry per gateway
    to the same LiteLLM endpoint, with the same own key and the reasoning model only."""
    both = _gitlab(owui_chart, splunk=True)
    splunk_alone = _splunk(owui_chart)
    gitlab_alone = _gitlab(owui_chart)
    for key in SPLUNK_KEYS:
        assert both[key] == splunk_alone[key], key
    for key in GITLAB_KEYS:
        assert both[key] == gitlab_alone[key], key
    assert set(both) - set(splunk_alone) == GITLAB_KEYS
    dep = both["Deployment", "rag-openwebui"]
    env = env_map(dep, "openwebui")
    order = [e["name"] for e in container_map(dep)["openwebui"]["env"]]
    assert order.count("OPENAI_API_KEYS") == 1 and order.count("TOOL_SERVER_CONNECTIONS") == 1
    for name in ("ROSETTA_SPLUNK_GATEWAY_KEY", "ROSETTA_GITLAB_GATEWAY_KEY"):
        assert order.index(name) < order.index("TOOL_SERVER_CONNECTIONS")
    # v0.13.4 pairs keys with URLs by position and gives a missing key the empty string, so the
    # own key is one Secret reference, defined first, and repeated by kubelet expansion.
    assert env["ROSETTA_TEAM_MODEL_KEY"]["valueFrom"] == {"secretKeyRef": {"name": "gw-keys", "key": "openwebui-llm-api-key"}}
    assert order.index("ROSETTA_TEAM_MODEL_KEY") < order.index("OPENAI_API_KEYS")
    assert "valueFrom" not in env["OPENAI_API_KEYS"]
    own_key = "sk-own-" + "k" * 32
    urls = env["OPENAI_API_BASE_URLS"]["value"].split(";")
    api_keys = _expand_k8s_env(env["OPENAI_API_KEYS"]["value"], {"ROSETTA_TEAM_MODEL_KEY": own_key}).split(";")
    configs = json.loads(env["OPENAI_API_CONFIGS"]["value"])
    assert urls == ["https://litellm.example.invalid/v1"] * 2 and api_keys == [own_key] * 2
    assert configs == {
        "0": {"enable": True, "model_ids": ["reasoning-test"], "prefix_id": "team-splunk"},
        "1": {"enable": True, "model_ids": ["reasoning-test"], "prefix_id": "team-gitlab"}}
    assert own_key not in json.dumps(both["Deployment", "rag-openwebui"])
    purge = {e["name"] for e in container_map(dep)["chat-purge"].get("env", [])}
    assert not purge & {"ROSETTA_TEAM_MODEL_KEY", "OPENAI_API_KEYS", "OPENAI_API_BASE_URLS", "OPENAI_API_CONFIGS"}
    keys = {"ROSETTA_SPLUNK_GATEWAY_KEY": "s" * 40, "ROSETTA_GITLAB_GATEWAY_KEY": "g" * 40}
    conns = json.loads(_expand_k8s_env(env["TOOL_SERVER_CONNECTIONS"]["value"], keys))
    assert [(c["info"]["id"], c["url"], c["key"]) for c in conns] == [
        ("splunk", "http://rag-splunk-gateway:8080/mcp", "s" * 40),
        ("gitlab", "http://rag-gitlab-gateway:8080/mcp", "g" * 40),
    ]
    assert conns[0]["config"] == conns[1]["config"]
    owui = both["NetworkPolicy", "rag-openwebui"]
    for app in ("rag-splunk-gateway", "rag-gitlab-gateway"):
        assert _owui_egress_allows(owui, "ns", {"app": app}, "10.0.0.9", "TCP", 8080), app
    assert not _owui_egress_allows(owui, "ns", {}, "203.0.113.30", "TCP", 443)


def test_gitlab_oidc_mode_forwards_the_user_token_and_reaches_the_idp(owui_chart):
    docs = _gitlab(owui_chart, mode="oidc")
    owui = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    (conn,) = json.loads(owui["TOOL_SERVER_CONNECTIONS"]["value"])
    assert conn["auth_type"] == "system_oauth" and conn["key"] == ""
    assert "ROSETTA_GITLAB_GATEWAY_KEY" not in owui
    gw = env_map(docs["Deployment", "rag-gitlab-gateway"], "gateway")
    assert gw["GITLAB_AUTH_MODE"]["value"] == "oidc"
    assert "GITLAB_GATEWAY_BEARER_SECRET" not in gw
    assert gw["GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET"]["valueFrom"] == {"secretKeyRef": {
        "name": "gitlab-gw", "key": "token-exchange-client-secret", "optional": True}}
    policy = docs["NetworkPolicy", "rag-gitlab-gateway"]
    assert _owui_egress_allows(policy, "ns", {}, "192.0.2.70", "TCP", 443)
    bearer = _gitlab(owui_chart)["NetworkPolicy", "rag-gitlab-gateway"]
    assert not _owui_egress_allows(bearer, "ns", {}, "192.0.2.70", "TCP", 443)


def test_gitlab_gateway_policies_admit_open_webui_only_and_reach_gitlab_only(owui_chart):
    docs = _gitlab(owui_chart)
    gw = docs["NetworkPolicy", "rag-gitlab-gateway"]
    assert gw["spec"]["podSelector"] == {"matchLabels": {"app": "rag-gitlab-gateway"}}
    assert set(gw["spec"]["policyTypes"]) == {"Ingress", "Egress"}
    assert policy_allows(gw, "ns", {}, 8080, {"app": "rag-openwebui"})
    for labels in ({"app": "rag-agent"}, {"app": "rag-splunk-gateway"}, {}):
        assert not policy_allows(gw, "ns", {}, 8080, labels)
    assert not policy_allows(gw, "other", {"kubernetes.io/metadata.name": "other"}, 8080, {"app": "rag-openwebui"})
    assert _owui_egress_allows(gw, "ns", {}, "203.0.113.30", "TCP", 443)
    assert not _owui_egress_allows(gw, "ns", {}, "203.0.113.31", "TCP", 443)
    assert not _owui_egress_allows(gw, "ns", {}, "203.0.113.30", "TCP", 22)
    assert not _owui_egress_allows(gw, "ns", {}, "198.51.100.1", "TCP", 4443)
    for ns in ("openshift-dns", "kube-system"):
        assert _owui_egress_allows(gw, ns, {}, "10.0.0.10", "UDP", 53)
    assert not _owui_egress_allows(gw, "ns", {}, "10.0.0.10", "UDP", 53)
    owui = docs["NetworkPolicy", "rag-openwebui"]
    assert _owui_egress_allows(owui, "ns", {"app": "rag-gitlab-gateway"}, "10.0.0.9", "TCP", 8080)
    assert not _owui_egress_allows(owui, "ns", {"app": "rag-splunk-gateway"}, "10.0.0.9", "TCP", 8080)
    assert not _owui_egress_allows(owui, "ns", {}, "203.0.113.30", "TCP", 443)
    off = _gitlab(owui_chart, networkPolicy={"enabled": False, "allowedNamespaces": []})
    assert ("NetworkPolicy", "rag-gitlab-gateway") in off


def test_the_shipped_gitlab_example_configuration_fits_the_chart(owui_chart):
    """deploy/gateways/gitlab-gateway.example.json (also loaded in test_gateway_gitlab.py)
    passes the chart's checks unchanged and reaches the ConfigMap byte for byte."""
    text = (REPO / "deploy" / "gateways" / "gitlab-gateway.example.json").read_text(encoding="utf-8")
    docs = _gitlab(owui_chart, "oidc", {"config": text})
    assert docs["ConfigMap", "rag-gitlab-gateway"]["data"]["config.json"] == text


# --- z/OS dataset-read pilot (ADR-0012): default off ---

# A docs Pipe stand-in that carries the audit-tag marker (the string literal
# "RAG_ZOS_AUDIT_TAG"): the chart refuses reads unless its shipped Pipe does
# (ADR-0012 D3(d)).
ZOS_PIPE = 'class Pipe:\n    pass\n\nZOS_AUDIT_ENV = "RAG_ZOS_AUDIT_TAG"\n'


@pytest.fixture(scope="module")
def zos_chart(tmp_path_factory):
    import shutil

    root = tmp_path_factory.mktemp("zos") / "rosetta"
    shutil.copytree(CHART, root)
    (root / "files" / "openwebui" / "docs_pipe.py").write_text(ZOS_PIPE, encoding="utf-8")
    return root


ZOS_OBJECTS = {("Deployment", "rag-mcp-ftp"), ("Service", "rag-mcp-ftp"), ("NetworkPolicy", "rag-mcp-ftp")}
ZOS_CA = "-----BEGIN CERTIFICATE-----\nWk9TLVRFU1QtQ0E=\n-----END CERTIFICATE-----\n"
ZOS_ALLOWLIST = ["SYS1.PARMLIB(IEASYS00)", "TEAM.A$B.JCL(#RUN@1)", "TEAM.NOTES"]


def _zos_values(zos: dict | None = None, ftp: dict | None = None, **top) -> dict:
    values = {**json.loads(json.dumps(OWUI_ON)), **_live_source_values()}
    values["zosRead"] = {
        "enabled": True, "secretName": "zos-read", "auditKey": {"secretName": "zos-audit"},
        "bridgeToken": {"secretName": "zos-bridge"}, "pipeSecret": {"secretName": "zos-pipe"},
        "datasetAllowlist": list(ZOS_ALLOWLIST),
        "ftp": {"host": "192.0.2.44", "hostIp": "192.0.2.44", "passivePorts": {"first": 50000, "last": 50100},
                "transportMode": "plain", "plainAccepted": True, **(ftp or {})},
        **(zos or {}),
    }
    for key, val in top.items():
        if isinstance(val, dict) and isinstance(values.get(key), dict):
            values[key] = merge_values(values[key], val)
        else:
            values[key] = val
    return values


def _zos(chart, zos=None, ftp=None, **top):
    return run_new_template(_zos_values(zos, ftp, **top), chart=chart)


def test_zos_reads_off_by_default_change_nothing(zos_chart):
    """Default off: an explicit off equals the default, the inputs alone render
    nothing, and no object or agent variable names the bridge."""
    default = _owui(zos_chart)
    assert _owui(zos_chart, {"zosRead": {"enabled": False}}) == default
    assert not ZOS_OBJECTS & set(default)
    assert not [n for n in env_map(default["Deployment", "rag-agent"]) if n.startswith("ZOWE_MCP_")]
    assert not [n for n in env_map(default["Deployment", "rag-openwebui"], "openwebui") if n.startswith("RAG_ZOS_")]
    inputs = _zos_values({"enabled": False})
    plain = {**json.loads(json.dumps(OWUI_ON)), **_live_source_values()}
    assert (_helm_template_with_values(merge_values(base_values(), inputs), chart=zos_chart).stdout
            == _helm_template_with_values(merge_values(base_values(), plain), chart=zos_chart).stdout)
    assert "rag-mcp-ftp" not in yaml.safe_dump(run_new_template({}))


def test_zos_reads_enabled_adds_the_bridge_and_only_touches_the_agent(zos_chart):
    on = _zos(zos_chart)
    off = run_new_template(_zos_values({"enabled": False}), chart=zos_chart)
    assert set(on) - set(off) == ZOS_OBJECTS and set(off) <= set(on)
    assert {key for key in off if on[key] != off[key]} == {("Deployment", "rag-agent"), ("Deployment", "rag-openwebui")}
    # Open WebUI changes by exactly the docs Pipe's audit-tag pair and its Pipe secret.
    on_owui = env_map(on["Deployment", "rag-openwebui"], "openwebui")
    off_owui = env_map(off["Deployment", "rag-openwebui"], "openwebui")
    assert set(on_owui) - set(off_owui) == {"RAG_ZOS_AUDIT_TAG", "RAG_ZOS_AUDIT_KEY", "RAG_ZOS_PIPE_SECRET"}
    assert {n: e for n, e in on_owui.items() if n in off_owui} == off_owui
    # ADR-0012 G5: the cluster-admin EgressIP is never a chart object, and nothing is a Route to the bridge.
    assert not [key for key in on if key[0] in ("EgressIP", "Route") and "mcp" in key[1]]
    assert "k8s.ovn.org" not in yaml.safe_dump(list(on.values()))


def test_zos_bridge_workload_contract(zos_chart):
    docs = _zos(zos_chart, images={"agent": {"repository": "reg.internal/agent", "tag": IMAGE_SHA}})
    dep = docs["Deployment", "rag-mcp-ftp"]
    assert dep["spec"]["replicas"] == 1 and dep["spec"]["strategy"] == {"type": "Recreate"}
    # ADR-0012 D4: the cluster-admin EgressIP selects exactly this label.
    assert dep["spec"]["selector"] == {"matchLabels": {"app": "rag-mcp-ftp"}}
    assert dep["spec"]["template"]["metadata"]["labels"] == {"app": "rag-mcp-ftp"}
    pod = dep["spec"]["template"]["spec"]
    assert _hardening_violations(pod) == []
    assert pod["automountServiceAccountToken"] is False and pod["enableServiceLinks"] is False
    (c,) = pod["containers"]
    assert c["name"] == "bridge"
    assert c["image"] == container_map(docs["Deployment", "rag-agent"])["agent"]["image"]
    assert c["securityContext"]["readOnlyRootFilesystem"] is True
    assert c["command"] == ["python3", "-m", "rosetta.mcp", "--transport", "http",
                            "--host", "0.0.0.0", "--port", "8081"]
    assert "--mock" not in yaml.safe_dump(dep) and "MCP_MOCK_DIR" not in yaml.safe_dump(dep)
    assert c["ports"] == [{"containerPort": 8081, "name": "http"}]
    # A stop of the logons shows as not Ready, never as a restart, which would forget nothing
    # (the count is on the pod's own /tmp) and help nobody.
    assert c["readinessProbe"]["httpGet"] == {"path": "/readyz", "port": "http"}
    for probe in ("startupProbe", "livenessProbe"):
        assert c[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert c["resources"] == {"requests": {"cpu": "50m", "memory": "128Mi"},
                              "limits": {"cpu": "500m", "memory": "512Mi"}}
    env = env_map(dep, "bridge")
    assert {n: e["value"] for n, e in env.items() if "value" in e} == {
        "MCP_FTP_HOST": "192.0.2.44", "MCP_FTP_PORT": "21", "MCP_FTP_TRANSPORT_MODE": "plain",
        "MCP_FTP_PLAIN_ACCEPTED": "true", "MCP_FTP_ENCODING": "latin-1",
        "MCP_DATASET_ALLOWLIST": "SYS1.PARMLIB(IEASYS00),TEAM.A$$B.JCL(#RUN@1),TEAM.NOTES",
        "MCP_ENABLED_TOOLS": "dataset_read",
        # The agent's wait (its default here): each call's total deadline.
        "MCP_FTP_CALL_TIMEOUT_S": "15",
        # On the /tmp volume, which outlives the container and not the pod.
        "MCP_FTP_LOGON_STATE_FILE": "/tmp/ftp-logon-count",
        "MCP_FTP_SECRET_NAME": "zos-read",
    }
    # Credentials are references only: the READ-only ID and the caller bearer.
    assert {n: e["valueFrom"] for n, e in env.items() if "valueFrom" in e} == {
        "MCP_FTP_USER": {"secretKeyRef": {"name": "zos-read", "key": "ftp-user"}},
        "MCP_FTP_PASSWORD": {"secretKeyRef": {"name": "zos-read", "key": "ftp-password"}},
        "MCP_BRIDGE_AUTH_TOKEN": {"secretKeyRef": {"name": "zos-bridge", "key": "bridge-token"}},
        # The node address for the probes (downward API): the source address without an EgressIP.
        # apiVersion is rendered as the API server defaults it, so the live object equals the render
        # (the Kind lane's check_zos_bridge_mock compares the two).
        "MCP_NODE_IP": {"fieldRef": {"apiVersion": "v1", "fieldPath": "status.hostIP"}},
    }
    # No node pin unless zosRead.nodeNames is set: the scheduler places the pod as before.
    assert "affinity" not in pod and "nodeSelector" not in pod
    svc = docs["Service", "rag-mcp-ftp"]
    assert svc["spec"]["type"] == "ClusterIP" and svc["spec"]["selector"] == {"app": "rag-mcp-ftp"}
    assert svc["spec"]["publishNotReadyAddresses"] is True  # a stopped bridge still answers the agent
    assert svc["spec"]["ports"] == [{"name": "http", "port": 8081, "targetPort": "http", "protocol": "TCP"}]


def test_zos_allowlist_reaches_the_bridge_parser_exactly_through_kubelet_expansion(zos_chart):
    """Names carry $ # @ ( ): the rendered value, after kubelet $(VAR)/$$ expansion
    with every earlier variable defined, parses to exactly the operator's list."""
    from rosetta.mcp.bridge import parse_dataset_allowlist

    tricky = ["A$.B(C)", "X.$(MCP)", "TEAM.A$$B", "#A.@B($C)"]
    docs = _zos(zos_chart, {"datasetAllowlist": tricky})
    container = container_map(docs["Deployment", "rag-mcp-ftp"])["bridge"]
    earlier = {e["name"]: e.get("value", "secret") for e in container["env"]}
    earlier["MCP"] = "EXPANDED"  # a hostile earlier variable must not be substituted
    raw = env_map(docs["Deployment", "rag-mcp-ftp"], "bridge")["MCP_DATASET_ALLOWLIST"]["value"]
    assert parse_dataset_allowlist(_expand_k8s_env(raw, earlier)) == tuple(tricky)


def test_zos_library_list_renders_only_when_set_and_reaches_the_bridge_parser(zos_chart):
    """The member list alone renders no MCP_LIBRARY_ALLOWLIST (an existing site's bridge is
    unchanged); a library list alone satisfies the required input and reaches the parser exactly."""
    from rosetta.mcp.bridge import parse_library_allowlist

    assert "MCP_LIBRARY_ALLOWLIST" not in env_map(_zos(zos_chart)["Deployment", "rag-mcp-ftp"], "bridge")
    libraries = ["SYS1.PROCLIB", "TEAM.A$$B.LIB", "#A.@B$"]
    docs = _zos(zos_chart, {"datasetAllowlist": [], "libraryAllowlist": libraries})
    container = container_map(docs["Deployment", "rag-mcp-ftp"])["bridge"]
    earlier = {e["name"]: e.get("value", "secret") for e in container["env"]}
    env = env_map(docs["Deployment", "rag-mcp-ftp"], "bridge")
    assert env["MCP_DATASET_ALLOWLIST"]["value"] == ""
    raw = env["MCP_LIBRARY_ALLOWLIST"]["value"]
    assert raw == "SYS1.PROCLIB,TEAM.A$$$$B.LIB,#A.@B$$"
    assert parse_library_allowlist(_expand_k8s_env(raw, earlier)) == tuple(libraries)


def test_zos_listing_and_attributes_render_only_when_set_and_reach_the_bridge(zos_chart, monkeypatch):
    """Off (the default, or false) renders the bridge exactly as before; on, the bridge reads
    MCP_DATASET_ATTRIBUTES=true and registers member_list from the rendered variables."""
    from rosetta.mcp import __main__ as bridge_main
    from rosetta.mcp.bridge import parse_enabled_tools

    default = _zos(zos_chart)
    assert _zos(zos_chart, {"datasetAttributes": False}) == default
    assert "MCP_DATASET_ATTRIBUTES" not in env_map(default["Deployment", "rag-mcp-ftp"], "bridge")
    docs = _zos(zos_chart, {"datasetAttributes": True, "libraryAllowlist": ["USER.JCL"],
                            "enabledTools": ["dataset_read", "member_list"]})
    env = env_map(docs["Deployment", "rag-mcp-ftp"], "bridge")
    assert env["MCP_DATASET_ATTRIBUTES"] == {"name": "MCP_DATASET_ATTRIBUTES", "value": "true"}
    assert parse_enabled_tools(env["MCP_ENABLED_TOOLS"]["value"]) == ("dataset_read", "member_list")
    for name, entry in env.items():
        if "value" in entry:
            monkeypatch.setenv(name, entry["value"])
    monkeypatch.setenv("MCP_FTP_USER", "u")
    monkeypatch.setenv("MCP_FTP_PASSWORD", "p")
    config = bridge_main._config_from_env()
    assert config.dataset_attributes is True
    assert config.enabled_tools == ("dataset_read", "member_list")


def test_zos_session_cap_renders_only_when_set_and_reaches_the_bridge(zos_chart, monkeypatch):
    from rosetta.mcp import __main__ as bridge_main

    assert "MCP_FTP_MAX_SESSIONS" not in env_map(_zos(zos_chart)["Deployment", "rag-mcp-ftp"], "bridge")
    env = env_map(_zos(zos_chart, ftp={"maxSessions": 4})["Deployment", "rag-mcp-ftp"], "bridge")
    for name, entry in env.items():
        if "value" in entry:
            monkeypatch.setenv(name, entry["value"])
    monkeypatch.setenv("MCP_FTP_USER", "u")
    monkeypatch.setenv("MCP_FTP_PASSWORD", "p")
    assert bridge_main._config_from_env().max_sessions == 4


def test_zos_name_forms_render_only_when_set_and_reach_the_bridge(zos_chart, monkeypatch):
    from rosetta.mcp import __main__ as bridge_main
    from rosetta.mcp.name_forms import render

    default = env_map(_zos(zos_chart)["Deployment", "rag-mcp-ftp"], "bridge")
    assert not {"MCP_FTP_DATASET_FORM", "MCP_FTP_MEMBER_FORM"} & set(default)
    env = env_map(_zos(zos_chart, ftp={"datasetForm": "//'{dsn}'", "memberForm": "'{dsn}'({member})"})[
        "Deployment", "rag-mcp-ftp"], "bridge")
    for name, entry in env.items():
        if "value" in entry:
            monkeypatch.setenv(name, entry["value"])
    monkeypatch.setenv("MCP_FTP_USER", "u")
    monkeypatch.setenv("MCP_FTP_PASSWORD", "p")
    config = bridge_main._config_from_env()
    assert (config.dataset_form, config.member_form) == ("//'{dsn}'", "'{dsn}'({member})")
    assert render(config.member_form, "USER.JCL", "JOBCARD") == "'USER.JCL'(JOBCARD)"
    env = env_map(_zos(zos_chart, ftp={"datasetForm": "auto", "memberForm": "auto"})["Deployment", "rag-mcp-ftp"],
                  "bridge")
    assert (env["MCP_FTP_DATASET_FORM"]["value"], env["MCP_FTP_MEMBER_FORM"]["value"]) == ("auto", "auto")
    for name in ("MCP_FTP_DATASET_FORM", "MCP_FTP_MEMBER_FORM"):
        monkeypatch.setenv(name, env[name]["value"])
    config = bridge_main._config_from_env()
    assert config.name_forms.dataset.auto and config.name_forms.member.auto


def test_zos_security_product_word_renders_on_both_pods_only_when_set(zos_chart, monkeypatch):
    """The operator's word takes the place of every list: the bridge starts with no list for either
    kind and all its tools, and the agent is told the same."""
    from rosetta.config import Settings
    from rosetta.mcp import __main__ as bridge_main

    assert "SECURITY_PRODUCT" not in yaml.safe_dump(list(_zos(zos_chart).values()))
    tools = ["dataset_read", "member_list", "job_status", "jes_spool_read"]
    docs = _zos(zos_chart, {"datasetAllowlist": [], "securityProductDecides": ["datasets", "jobs"],
                            "enabledTools": tools, "spoolDds": ["CEEDUMP"], "programReader": True, "javaReader": True, "programMap": True})
    for name, entry in env_map(docs["Deployment", "rag-mcp-ftp"], "bridge").items():
        if "value" in entry:
            monkeypatch.setenv(name, entry["value"])
    monkeypatch.setenv("MCP_FTP_USER", "u")
    monkeypatch.setenv("MCP_FTP_PASSWORD", "p")
    config = bridge_main._config_from_env()
    assert config.security_product_decides == ("datasets", "jobs")
    assert (config.dataset_allowlist, config.enabled_tools, config.spool_dds) == ((), (*tools, "zos_program_text", "zos_java_text", "zos_program_map"), ("CEEDUMP",))
    told = env_map(docs["Deployment", "rag-agent"])["ZOWE_MCP_SECURITY_PRODUCT_DECIDES"]["value"]
    settings = Settings(_env_file=None, zowe_mcp_security_product_decides=told)
    assert settings.zos_names_unlisted("datasets") and settings.zos_names_unlisted("jobs")


def test_the_agent_is_given_the_bridges_lists_only_with_the_guidance_key(zos_chart):
    """The planner's names are the lists the bridge reads by, in their order, a "$" kept from
    being read as a variable reference as in the bridge's own environment."""
    from rosetta.agent import tool_guidance
    from rosetta.config import Settings

    lists = {"libraryAllowlist": ["SYSA.TEST.PARMLIB", "TEAM.A$B.JCL"], "datasetAllowlist": list(ZOS_ALLOWLIST)}
    site_map = json.dumps({"systems": {"SYSA": {"symbols": {"S$": "A$"}}}, "roles": {"jcl": {"libraries": ["T.&S$..JCL"]}}})
    names = ("TOOL_RESEARCH_LISTED_LIBRARIES", "TOOL_RESEARCH_LISTED_DATASETS")
    for guided in (False, True):
        values = _tools_values(None, lists)
        values["tunables"]["agent"]["TOOL_RESEARCH_GUIDANCE_ENABLED"] = guided
        values["toolResearch"]["siteMap"] = site_map
        env = env_map(run_new_template(values, chart=zos_chart)["Deployment", "rag-agent"])
        assert [name in env for name in (*names, "TOOL_RESEARCH_SITE_MAP")] == [guided] * 3
    given = {name.lower(): env[name]["value"].replace("$$", "$") for name in names}
    assert all("$(" not in env[name]["value"].replace("$$", "") for name in names)
    assert [entry.name for entry in tool_guidance.listed_names(Settings(_env_file=None, **given))] == [
        *lists["libraryAllowlist"], *ZOS_ALLOWLIST]
    assert env["TOOL_RESEARCH_SITE_MAP"]["value"].replace("$$", "$") == site_map


def test_zos_agent_wiring_references_only_the_bearer(zos_chart):
    docs = _zos(zos_chart)
    env = env_map(docs["Deployment", "rag-agent"])
    assert env["ZOWE_MCP_ENABLED"]["value"] == "true"
    assert env["ZOWE_MCP_BASE_URL"]["value"] == "http://rag-mcp-ftp:8081"
    assert env["ZOWE_MCP_DRY_RUN"]["value"] == "false"
    bridge = env_map(docs["Deployment", "rag-mcp-ftp"], "bridge")
    assert env["ZOWE_MCP_AUTH_TOKEN"]["valueFrom"] == bridge["MCP_BRIDGE_AUTH_TOKEN"]["valueFrom"]
    agent_yaml = yaml.safe_dump(docs["Deployment", "rag-agent"])
    assert "ftp-user" not in agent_yaml and "ftp-password" not in agent_yaml
    # The Pipe secret, the same Secret and key Open WebUI references.
    owui = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert env["ZOWE_MCP_PIPE_SECRET"] == {"name": "ZOWE_MCP_PIPE_SECRET", "valueFrom": {
        "secretKeyRef": {"name": "zos-pipe", "key": "pipe-secret"}}}
    assert owui["RAG_ZOS_PIPE_SECRET"] == {"name": "RAG_ZOS_PIPE_SECRET", "valueFrom": {
        "secretKeyRef": {"name": "zos-pipe", "key": "pipe-secret"}}}
    assert "pipe-secret" not in yaml.safe_dump(docs["Deployment", "rag-mcp-ftp"])
    # Hash mode and every other agent variable stay as they were.
    off = env_map(run_new_template(_zos_values({"enabled": False}), chart=zos_chart)["Deployment", "rag-agent"])
    assert {n: e for n, e in env.items() if not n.startswith("ZOWE_MCP_")} == off
    assert "EMBED_MODE" not in env and "ALLOW_HASH_MODE" not in env
    dry = env_map(_zos(zos_chart, {"dryRun": True})["Deployment", "rag-agent"])
    assert dry["ZOWE_MCP_DRY_RUN"]["value"] == "true"


def test_zos_bridge_node_pin_is_a_required_hostname_affinity_and_changes_nothing_else(zos_chart):
    """zosRead.nodeNames (ZOS_BRIDGE_NODES) adds one required node affinity on
    kubernetes.io/hostname to the bridge pod; every other object and field renders as unpinned.
    A name that YAML would read as a number stays a string."""
    nodes = ["worker-a", "worker-b.example", "10"]
    unpinned = _zos(zos_chart)
    pinned = _zos(zos_chart, {"nodeNames": nodes})
    assert {key for key in pinned if pinned[key] != unpinned[key]} == {("Deployment", "rag-mcp-ftp")}
    assert set(pinned) == set(unpinned)
    dep = json.loads(json.dumps(pinned["Deployment", "rag-mcp-ftp"]))
    affinity = dep["spec"]["template"]["spec"].pop("affinity")
    assert dep == unpinned["Deployment", "rag-mcp-ftp"]
    assert affinity == {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [
        {"matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "In", "values": nodes}]}]}}}


def test_zos_bridge_network_policy_admits_agent_pods_and_reaches_one_host(zos_chart):
    policy = _zos(zos_chart, ftp={"port": 2121})["NetworkPolicy", "rag-mcp-ftp"]["spec"]
    assert policy["podSelector"] == {"matchLabels": {"app": "rag-mcp-ftp"}}
    assert sorted(policy["policyTypes"]) == ["Egress", "Ingress"]
    assert policy["ingress"] == [{"from": [{"podSelector": {"matchLabels": {"app": "rag-agent"}}}],
                                  "ports": [{"protocol": "TCP", "port": 8081}]}]
    dns, zos = policy["egress"]
    assert dns["to"] == [{"namespaceSelector": {"matchExpressions": [
        {"key": "kubernetes.io/metadata.name", "operator": "In", "values": ["openshift-dns", "kube-system"]}]}}]
    assert {(p["protocol"], p["port"]) for p in dns["ports"]} == {("UDP", 53), ("TCP", 53), ("UDP", 5353), ("TCP", 5353)}
    assert zos == {"to": [{"ipBlock": {"cidr": "192.0.2.44/32"}}],
                   "ports": [{"protocol": "TCP", "port": 2121},
                             {"protocol": "TCP", "port": 50000, "endPort": 50100}]}


def test_zos_ftps_mode_mounts_the_site_ca_and_never_marks_plain_accepted(zos_chart):
    docs = _zos(zos_chart, ftp={"transportMode": "ftps", "plainAccepted": False, "caBundle": ZOS_CA,
                                 "host": "zos.example.invalid"})
    assert docs["ConfigMap", "rag-mcp-ftp"]["data"] == {"ca-bundle.crt": ZOS_CA}
    dep = docs["Deployment", "rag-mcp-ftp"]
    env = env_map(dep, "bridge")
    assert env["MCP_FTP_TRANSPORT_MODE"]["value"] == "ftps"
    assert env["MCP_FTP_CA_FILE"]["value"] == "/etc/rosetta/mcp-ftp/ca-bundle.crt"
    assert "MCP_FTP_PLAIN_ACCEPTED" not in env
    mounts = {m["name"]: m for m in container_map(dep)["bridge"]["volumeMounts"]}
    assert mounts["ca"] == {"name": "ca", "mountPath": "/etc/rosetta/mcp-ftp", "readOnly": True}
    # Plain mode renders no CA object and no CA variable.
    plain = _zos(zos_chart)
    assert ("ConfigMap", "rag-mcp-ftp") not in plain
    assert "MCP_FTP_CA_FILE" not in env_map(plain["Deployment", "rag-mcp-ftp"], "bridge")


def test_zos_opt_in_jes_tools_carry_their_prefixes(zos_chart):
    docs = _zos(zos_chart, {"enabledTools": ["dataset_read", "job_status", "jes_spool_read"],
                             "jesJobnamePrefixes": ["TEAM", "$OPS"], "jesOwnerPrefixes": ["OPSUSR"], "spoolDds": ["CEEDUMP", "$OUT"]})
    env = env_map(docs["Deployment", "rag-mcp-ftp"], "bridge")
    assert env["MCP_SPOOL_DDS"]["value"] == env_map(docs["Deployment", "rag-agent"])["ZOWE_MCP_SPOOL_DDS"]["value"] == "CEEDUMP,$$OUT"
    assert env["MCP_ENABLED_TOOLS"]["value"] == "dataset_read,job_status,jes_spool_read"
    assert env["MCP_JES_JOBNAME_PREFIXES"]["value"] == "TEAM,$$OPS"
    assert env["MCP_JES_OWNER_PREFIXES"]["value"] == "OPSUSR"


def test_zos_reads_turn_on_the_docs_pipe_audit_tag_with_its_key_reference(zos_chart):
    """ADR-0012 D3(d): the docs Pipe tags every agent call exactly when
    the agent's dataset reads are on (dry run included), with its key only by
    Secret reference; never a value in the render."""
    for dry in (False, True):
        owui = env_map(_zos(zos_chart, {"dryRun": dry})["Deployment", "rag-openwebui"], "openwebui")
        assert owui["RAG_ZOS_AUDIT_TAG"] == {"name": "RAG_ZOS_AUDIT_TAG", "value": "true"}
        assert owui["RAG_ZOS_AUDIT_KEY"] == {"name": "RAG_ZOS_AUDIT_KEY", "valueFrom": {
            "secretKeyRef": {"name": "zos-audit", "key": "audit-key"}}}
    custom = _zos(zos_chart, {"auditKey": {"secretName": "site-audit", "key": "hmac"}})
    custom_env = env_map(custom["Deployment", "rag-openwebui"], "openwebui")
    assert custom_env["RAG_ZOS_AUDIT_KEY"]["valueFrom"] == {"secretKeyRef": {"name": "site-audit", "key": "hmac"}}
    # Off (the default, or with every other input set): no audit variable at all.
    off_docs = run_new_template(_zos_values({"enabled": False}), chart=zos_chart)
    off = env_map(off_docs["Deployment", "rag-openwebui"], "openwebui")
    assert not [n for n in off if n.startswith("RAG_ZOS_")]


def test_zos_reads_without_open_webui_need_no_audit_key():
    """No Open WebUI, no docs Pipe: nothing to tag and no key to reference."""
    values = _zos_values({"auditKey": {}, "dryRun": True})
    values["openwebui"] = {"enabled": False}
    docs = run_new_template(values)
    assert set(docs) >= ZOS_OBJECTS and ("Deployment", "rag-openwebui") not in docs


def test_zos_reads_without_open_webui_reference_the_pipe_secret_on_the_agent_only():
    values = _zos_values({"auditKey": {}, "dryRun": True})
    values["openwebui"] = {"enabled": False}
    docs = run_new_template(values)
    env = env_map(docs["Deployment", "rag-agent"])
    assert env["ZOWE_MCP_PIPE_SECRET"]["valueFrom"] == {"secretKeyRef": {"name": "zos-pipe", "key": "pipe-secret"}}


# --- ADR-0012 D3(c) amendment:
# with reads on, no monitoring namespace reaches the agent port, and no agent
# ServiceMonitor points at it; metrics themselves stay on (no refusal).

def _agent_ingress_policies(docs):
    """Every rendered NetworkPolicy that selects the agent pods, with its ingress rules."""
    labels = docs["Deployment", "rag-agent"]["spec"]["template"]["metadata"]["labels"]
    return {name: doc["spec"].get("ingress") or [] for (kind, name), doc in docs.items()
            if kind == "NetworkPolicy" and "Ingress" in doc["spec"].get("policyTypes", ["Ingress"])
            and doc["spec"]["podSelector"].get("matchLabels", {}).items() <= labels.items()}


def _cross_namespace_peers(docs):
    return [(name, peer) for name, rules in _agent_ingress_policies(docs).items()
            for rule in rules for peer in rule.get("from", [{}]) if set(peer) != {"podSelector"}]


@pytest.mark.parametrize("metrics", [False, True], ids=["metrics-off", "metrics-on"])
def test_zos_reads_on_admit_no_monitoring_namespace_and_keep_metrics(zos_chart, metrics):
    docs = _zos(zos_chart, metrics={"enabled": metrics})
    assert _cross_namespace_peers(docs) == []
    assert docs[POLICY_KEY]["spec"]["ingress"] == [
        {"from": [{"podSelector": {}}], "ports": [{"protocol": "TCP", "port": 8080}]}]
    assert ("ServiceMonitor", "rag-agent") not in docs  # nothing points at a blocked port
    # Not a refusal: exposition follows METRICS_ENABLED for in-namespace scrapes.
    assert env_map(docs["Deployment", "rag-agent"])["METRICS_ENABLED"]["value"] == str(metrics).lower()


@pytest.mark.parametrize("metrics", [False, True], ids=["metrics-off", "metrics-on"])
def test_zos_reads_off_keep_the_platform_scrape_exactly(zos_chart, metrics):
    """Reads off: a populated, disabled zosRead block changes nothing, metrics on or off."""
    values = _zos_values(metrics={"enabled": metrics})
    values["zosRead"]["enabled"] = False
    off = run_new_template(values, chart=zos_chart)
    plain = run_new_template({k: v for k, v in values.items() if k != "zosRead"}, chart=zos_chart)
    assert off == plain
    peers = _cross_namespace_peers(off)
    if metrics:
        assert peers == [("rag-agent-ingress", {"namespaceSelector": {"matchLabels": MONITORING_LABEL}}),
                         ("rag-agent-ingress", {"namespaceSelector": {"matchLabels": UWM_NAME}})]
        assert ("ServiceMonitor", "rag-agent") in off
    else:
        assert peers == [] and ("ServiceMonitor", "rag-agent") not in off


def test_agent_ingress_rule_sources_are_the_four_known_ones():
    """Enumerates every ingress rule source in the agent policy template, so a new
    one must be classified against the z/OS guard below before it can land."""
    text = (CHART / "templates" / "networkpolicy.yaml").read_text(encoding="utf-8")
    assert text.count("- from:") == 4
    guards = re.findall(r"\{\{-\s*(?:if|with)\s+([^}]*?)\s*\}\}", text)
    assert guards == [".Values.networkPolicy.enabled",  # the policy itself (refused off with reads on)
                      'include "rosetta.callerModelKeys" .',  # Open WebUI's own pod, one more port
                      'include "rosetta.agentPlatformScrape" .',  # monitoring (off with reads on)
                      ".Values.networkPolicy.allowedNamespaces"]  # extra namespaces (refused with reads on)


@pytest.mark.parametrize("top,refusal", [
    ({}, None),
    ({"metrics": {"enabled": True}}, None),
    ({"metrics": {"enabled": True, "serviceMonitor": {"enabled": True}}}, None),
    ({"metrics": {"enabled": True, "serviceMonitor": {"enabled": False}}}, None),
    ({"metrics": {"enabled": True}, "feedback": {"enabled": True, "secretName": "fb"}}, None),
    ({"networkPolicy": {"allowedNamespaces": ["zq-tools"]}}, "refused with networkPolicy.allowedNamespaces set"),
    ({"networkPolicy": {"enabled": False}}, "refused with networkPolicy.enabled=false"),
], ids=["defaults", "metrics", "metrics-monitor-on", "metrics-monitor-off", "metrics-feedback",
        "namespaces", "policy-off"])
def test_no_knob_readds_a_cross_namespace_ingress_to_the_agent_with_reads_on(zos_chart, top, refusal):
    values = merge_values(base_values(), _zos_values(**top))
    r = _helm_template_with_values(values, chart=zos_chart)
    if refusal:
        assert r.returncode != 0 and refusal in r.stderr
        return
    assert r.returncode == 0, r.stderr
    docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(r.stdout) if d}
    assert _cross_namespace_peers(docs) == []
    assert ("ServiceMonitor", "rag-agent") not in docs


def test_zos_reads_accept_feedback_and_ratings_on(zos_chart):
    """ADR-0012 D6 (Option 7A): render does not refuse FEEDBACK_ENABLED=true;
    observation turns are suppressed in the agent instead."""
    docs = _zos(zos_chart, **FEEDBACK_ON)
    assert set(docs) >= ZOS_OBJECTS and ("StatefulSet", "rag-feedback") in docs


def test_zos_reads_without_open_webui_need_no_groups():
    """The groups are Open WebUI's: with the front end off there is none to name or to state."""
    values = _zos_values({"dryRun": True})
    values["openwebui"] = {"enabled": False}
    del values["tunables"], values["groupStatement"]
    docs = run_new_template(values)
    assert set(docs) >= ZOS_OBJECTS


# --- Who may use a live source: the *_TOOL_GROUPS tunables (docs/deploy.md#tool-groups) ---

SOURCE_SWITCHES = {"zos": "zosRead.enabled", "splunk": "teamTools.splunk.enabled", "gitlab": "teamTools.gitlab.enabled"}


def _source_values(source: str, mode: str = "bearer", *, groups: str | None = "staff,docs-admins,docs-owners",
                   admins: str | None = None) -> dict:
    """One live source on for these groups (None: its key unset). The keys of the sources that are
    off name every role all the while, so no other source's key can answer for it."""
    values = {"zos": _zos_values, "splunk": lambda: _splunk_values(mode), "gitlab": lambda: _gitlab_values(mode)}[source]()
    agent = values["tunables"]["agent"]
    del agent[TOOL_GROUP_KEYS[source]]
    if groups is not None:
        agent[TOOL_GROUP_KEYS[source]] = groups
    if admins is not None:
        values["openwebui"]["oidc"]["adminRoles"] = admins
    return values


# Open WebUI v0.13.4's share surface: the link view, a share made, updated or read, the grants of
# a shared chat and the copy of one. Deleting one's own shares and every ordinary chat path stay.
SHARE_PATHS = [
    "/s", "/s/3f2a", "/api/v1/chats/3f2a/share", "/api/v1/chats/share/3f2a", "/api/v1/chats/share/all-3f2a",
    "/api/v1/chats/shared/3f2a/access", "/api/v1/chats/shared/3f2a/access/update", "/api/v1/chats/3f2a/clone/shared",
]
UNSHARED_PATHS = ["/api/v1/chats/share/all", "/api/v1/chats/shared", "/api/v1/chats/3f2a", "/api/v1/chats/3f2a/clone",
                  "/api/v1/chats/new", "/c/3f2a"]


@pytest.mark.parametrize("source", SOURCE_SWITCHES)
def test_the_proxy_refuses_every_share_path_while_a_live_source_is_on_for_some(zos_chart, source):
    """A sign-in role (staff) outside the source's groups: the share routes are refused, for links
    made earlier too, and every other path is decided as before. With every sign-in role in the
    groups, or the source off, the config is the repository file's."""
    def conf(values):
        docs = run_new_template(values, chart=zos_chart)
        return docs["ConfigMap", "rag-openwebui-proxy"]["data"]["nginx.conf"]

    plain = _proxy_conf_rendered(ratings=False, images=False)
    assert conf(_source_values(source)) == plain
    off = _source_values(source, groups="docs-admins,docs-owners")
    assert conf(set_path(off, SOURCE_SWITCHES[source], False)) == plain
    some = conf(_source_values(source, groups="docs-admins,docs-owners"))
    for remote in (ROUTE_PEER, "127.0.0.1"):
        for path in SHARE_PATHS:
            assert _proxy_admits(remote, path) and not _proxy_admits(remote, path, some), (remote, path)
        for path in UNSHARED_PATHS:
            assert _proxy_admits(remote, path, some), (remote, path)
        for path in (*ALLOWED_PATHS, *DENIED_PATHS, *INSTALLER_PROMPT_PATHS):
            if path not in SHARE_PATHS:
                assert _proxy_admits(remote, path, some) is _proxy_admits(remote, path, plain), (remote, path)


def test_chats_may_be_shared_while_a_live_source_is_on_for_everyone(owui_chart):
    values = _source_values("splunk")
    values["openwebui"]["chats"] = {"share": True, "shareWithAllUsers": True}
    env = env_map(run_new_template(values, chart=owui_chart)["Deployment", "rag-openwebui"], "openwebui")
    assert [env[OWUI_CHAT_ENV[value]]["value"] for value in ("share", "shareWithAllUsers")] == ["true", "true"]


# --- With and without a Team model: teamTools.model.egress.cidrs (ADR-0010) ---

def _agent_only_values(source: str, tools: tuple[str, ...], **gateway) -> dict:
    """One gateway on and no LiteLLM addresses, so no Team model, with these agent tools listed."""
    build = {"splunk": _splunk_tool_values, "gitlab": _gitlab_tool_values}[source]
    values = build(tools=tools, gateway=gateway)
    values["teamTools"]["model"]["egress"]["cidrs"] = []
    return values


@pytest.mark.parametrize(("source", "tool"), [
    ("splunk", "splunk_search"), ("gitlab", "read_file"), ("gitlab", "list_repository_tree")])
def test_a_gateway_without_a_team_model_has_the_agent_as_its_one_caller(owui_chart, source, tool):
    """Open WebUI renders exactly as with no gateway (no tool server, model connection, key, egress
    or grant script), and the gateway admits agent pods only."""
    docs = run_new_template(_agent_only_values(source, ("manuals_search", tool)), chart=owui_chart)
    bare = run_new_template(_agent_only_values(source, ("manuals_search",), enabled=False), chart=owui_chart)
    for key in OWUI_KEYS:
        assert docs[key] == bare[key], key
    assert container_map(docs["Deployment", "rag-openwebui"])["openwebui"]["command"] == ["python3", "-m", "uvicorn"]
    policy = docs["NetworkPolicy", f"rag-{source}-gateway"]
    assert policy_allows(policy, "ns", {}, 8080, {"app": "rag-agent"})
    assert not policy_allows(policy, "ns", {}, 8080, {"app": "rag-openwebui"})


def test_a_team_model_starts_open_webui_through_the_grant_script_with_the_operators_names(owui_chart):
    """With the LiteLLM addresses set the server starts through tool_grants.py, with the arguments it
    has without one, and gets each gateway's own group names exactly (a domain-qualified name with a
    space included); the script is mounted where the command runs it and a change of it rolls the pod."""
    values = _gitlab_values(splunk=True)
    values["openwebui"]["oidc"].update(allowedRoles="CORP\\staff", adminRoles="CORP\\leads")
    values["tunables"]["agent"].update(SPLUNK_TOOL_GROUPS="CORP\\ops tools,CORP\\leads", GITLAB_TOOL_GROUPS="CORP\\leads")
    docs = run_new_template(values, chart=owui_chart)
    dep = docs["Deployment", "rag-openwebui"]
    server = container_map(dep)["openwebui"]
    assert server["command"] == ["python3", "-I", "/opt/rosetta/openwebui/tool_grants.py"]
    assert server["args"] == container_map(_owui(owui_chart)["Deployment", "rag-openwebui"])["openwebui"]["args"]
    env = env_map(dep, "openwebui")
    assert json.loads(env["ROSETTA_TOOL_GROUPS"]["value"]) == {
        "splunk": ["CORP\\ops tools", "CORP\\leads"], "gitlab": ["CORP\\leads"]}
    assert env_map(docs["Deployment", "rag-agent"])["SPLUNK_TOOL_GROUPS"]["value"] == "CORP\\ops tools,CORP\\leads"
    script = (CHART / "files" / "openwebui" / "tool_grants.py").read_text(encoding="utf-8")
    assert docs["ConfigMap", "rag-openwebui-pipe"]["data"]["tool_grants.py"] == script
    assert {"name": "pipe", "mountPath": "/opt/rosetta/openwebui", "readOnly": True} in server["volumeMounts"]
    assert dep["spec"]["template"]["metadata"]["annotations"]["checksum/tool-grants"] == (
        hashlib.sha256(script.encode()).hexdigest())


# --- Tool-directed research (ADR-0017 D10): default off ---

TOOLS_OWUI_ENV = "RAG_TOOL_RESEARCH"
TOOLS_CATALOGUE = ("toolResearch.tools must be a subset of dataset_read, manuals_search, splunk_search, read_file, "
                   "read_job_log, member_list, job_status, jes_spool_read, splunk_explore, dataset_list, dataset_lines, search_code, "
                   "list_repository_tree, list_pipelines, list_pipeline_jobs, list_issues, get_issue, list_issue_notes, "
                   "list_commits, list_merge_requests, get_merge_request, get_merge_request_diffs, list_projects (ADR-0017 D3); tool names are not shown")
GITLAB_NAMED = ("toolResearch.tools names read_file, read_job_log, search_code, list_repository_tree, list_pipelines, "
                "list_pipeline_jobs, list_issues, get_issue, list_issue_notes, list_commits, list_merge_requests, get_merge_request, "
                "get_merge_request_diffs or list_projects")
TOOLS_PIPE_REF = {"secretKeyRef": {"name": "rag-tools-pipe", "key": "pipe-secret"}}


def _tools_values(tools: dict | None = None, zos: dict | None = None, **top) -> dict:
    """z/OS reads on with the mode on, its z/OS tool listed and the entry's own Secret named."""
    return _zos_values(zos, toolResearch={"enabled": True, "tools": ["dataset_read"],
                                          "pipeSecret": {"secretName": "rag-tools-pipe"}, **(tools or {})}, **top)


def _tools_alone_values(tools: dict | None = None, **top) -> dict:
    """z/OS reads off and no z/OS value at all: the mode on with the manuals search listed, the
    entry's own Secret and its own audit-key Secret."""
    values = json.loads(json.dumps(OWUI_ON))
    values["toolResearch"] = {"enabled": True, "tools": ["manuals_search"],
                              "pipeSecret": {"secretName": "rag-tools-pipe"},
                              "auditKey": {"secretName": "rag-tools-audit"}, **(tools or {})}
    for key, val in top.items():
        values[key] = merge_values(values[key], val) if isinstance(values.get(key), dict) else val
    return values


def test_tool_research_off_by_default_changes_nothing(zos_chart):
    """No key, an explicit off and an empty tool list render the same bytes, with z/OS reads
    off and on, and no agent or Open WebUI variable names the mode."""
    with open(CHART / "values.yaml", encoding="utf-8") as f:
        assert yaml.safe_load(f)["toolResearch"] == {
            "enabled": False, "tools": [], "pipeSecret": {"secretName": ""},
            "auditKey": {"secretName": "", "key": "audit-key"},
            "splunk": {"secretName": "", "smf": {}, "pacedCheck": False}, "gitlab": {"secretName": ""}}
    named = {"pipeSecret": {"secretName": "rag-tools-pipe"}, "auditKey": {"secretName": "rag-tools-audit"}}
    for inputs in (json.loads(json.dumps(OWUI_ON)), _zos_values()):
        absent = _helm_template_with_values(merge_values(base_values(), inputs), chart=zos_chart)
        assert absent.returncode == 0, absent.stderr
        # Off is off: the Secret references alone, with the mode off, render nothing either.
        for block in ({"enabled": False}, {"enabled": False, "tools": []}, {"tools": []}, {}, named,
                      {"enabled": False, **named}):
            explicit = _helm_template_with_values(
                merge_values(base_values(), {**inputs, "toolResearch": block}), chart=zos_chart)
            assert explicit.returncode == 0, explicit.stderr
            assert explicit.stdout == absent.stdout, block
        assert "TOOL_RESEARCH" not in absent.stdout
    default = _zos(zos_chart)
    assert not [n for n in env_map(default["Deployment", "rag-agent"]) if n.startswith("TOOL_RESEARCH")]
    assert TOOLS_OWUI_ENV not in env_map(default["Deployment", "rag-openwebui"], "openwebui")


def test_tool_research_on_sets_the_agent_and_the_pipe_switch_together(zos_chart, monkeypatch):
    """ADR-0017 D10: one chart block sets the agent's mode and tool list and the docs Pipe's
    entry switch; nothing else changes, and the agent's own start-up rules accept the pod."""
    from rosetta.config import Settings

    on, off = run_new_template(_tools_values(), chart=zos_chart), _zos(zos_chart)
    assert set(on) == set(off)
    assert {key for key in off if on[key] != off[key]} == {
        ("Deployment", "rag-agent"), ("Deployment", "rag-openwebui")}
    agent, agent_off = env_map(on["Deployment", "rag-agent"]), env_map(off["Deployment", "rag-agent"])
    assert {n: e for n, e in agent.items() if n not in agent_off} == {
        "TOOL_RESEARCH_ENABLED": {"name": "TOOL_RESEARCH_ENABLED", "value": "true"},
        "TOOL_RESEARCH_TOOLS": {"name": "TOOL_RESEARCH_TOOLS", "value": "dataset_read"},
        "TOOL_RESEARCH_ENTRY_SECRET": {"name": "TOOL_RESEARCH_ENTRY_SECRET", "valueFrom": TOOLS_PIPE_REF}}
    assert {n: e for n, e in agent.items() if n in agent_off} == agent_off
    owui = env_map(on["Deployment", "rag-openwebui"], "openwebui")
    owui_off = env_map(off["Deployment", "rag-openwebui"], "openwebui")
    # The entry's own secret, by reference only, in both pods. With z/OS reads on the audit
    # tag is the read's, so the entry gets no key of its own.
    assert {n: e for n, e in owui.items() if n not in owui_off} == {
        TOOLS_OWUI_ENV: {"name": TOOLS_OWUI_ENV, "value": "true"},
        "RAG_TOOL_RESEARCH_ENTRY_SECRET": {"name": "RAG_TOOL_RESEARCH_ENTRY_SECRET", "valueFrom": TOOLS_PIPE_REF}}
    assert {n: e for n, e in owui.items() if n in owui_off} == owui_off
    assert owui["DEFAULT_MODELS"]["value"] == "mainframe_rag_docs.standard"
    # The z/OS read keeps its own secret and key, unchanged and never the entry's.
    assert owui["RAG_ZOS_AUDIT_TAG"]["value"] == "true"
    assert owui["RAG_ZOS_PIPE_SECRET"]["valueFrom"] == agent["ZOWE_MCP_PIPE_SECRET"]["valueFrom"]
    assert agent["ZOWE_MCP_PIPE_SECRET"]["valueFrom"] != agent["TOOL_RESEARCH_ENTRY_SECRET"]["valueFrom"]
    # No tier construct and no deadline value ride on the switch.
    assert "TOOL_RESEARCH_DEADLINE_S" not in agent and "CHAT_STREAM_PROGRESS_ENABLED" not in agent
    for name in ("TOOL_RESEARCH_ENABLED", "TOOL_RESEARCH_TOOLS", "ZOWE_MCP_ENABLED", "REQUEST_DEADLINE_S"):
        monkeypatch.setenv(name, agent[name]["value"])
    monkeypatch.setenv("ZOWE_MCP_BASE_URL", agent["ZOWE_MCP_BASE_URL"]["value"])
    settings = Settings(_env_file=None)
    assert settings.tool_research_enabled is True
    assert settings.tool_research_tool_names() == ("dataset_read",)
    assert "tool_research_entry_secret" in Settings.model_fields  # the variable the pod gets


def test_tool_research_with_the_manuals_search_alone_renders_without_zos_reads(owui_chart, monkeypatch):
    """ADR-0017 D4: the manuals search reads nothing live, so the mode renders with z/OS
    reads off: no bridge, no z/OS variable in either pod. The agent gets the mode, the list
    and the entry's secret; the Pipe gets the entry switch, the same secret and the entry's
    own audit key; and the agent's own start-up rules accept the pod."""
    from rosetta.agent.answer_tools import start_catalogue
    from rosetta.config import Settings

    on, off = run_new_template(_tools_alone_values(), chart=owui_chart), _owui(owui_chart)
    assert set(on) == set(off) and not {key for key in on if "mcp-ftp" in key[1]}
    assert {key for key in off if on[key] != off[key]} == {
        ("Deployment", "rag-agent"), ("Deployment", "rag-openwebui")}
    agent, agent_off = env_map(on["Deployment", "rag-agent"]), env_map(off["Deployment", "rag-agent"])
    assert {n: e for n, e in agent.items() if n not in agent_off} == {
        "TOOL_RESEARCH_ENABLED": {"name": "TOOL_RESEARCH_ENABLED", "value": "true"},
        "TOOL_RESEARCH_TOOLS": {"name": "TOOL_RESEARCH_TOOLS", "value": "manuals_search"},
        "TOOL_RESEARCH_ENTRY_SECRET": {"name": "TOOL_RESEARCH_ENTRY_SECRET", "valueFrom": TOOLS_PIPE_REF}}
    assert {n: e for n, e in agent.items() if n in agent_off} == agent_off
    owui = env_map(on["Deployment", "rag-openwebui"], "openwebui")
    owui_off = env_map(off["Deployment", "rag-openwebui"], "openwebui")
    assert {n: e for n, e in owui.items() if n not in owui_off} == {
        TOOLS_OWUI_ENV: {"name": TOOLS_OWUI_ENV, "value": "true"},
        "RAG_TOOL_RESEARCH_ENTRY_SECRET": {"name": "RAG_TOOL_RESEARCH_ENTRY_SECRET", "valueFrom": TOOLS_PIPE_REF},
        "RAG_TOOL_RESEARCH_AUDIT_KEY": {"name": "RAG_TOOL_RESEARCH_AUDIT_KEY", "valueFrom": {
            "secretKeyRef": {"name": "rag-tools-audit", "key": "audit-key"}}}}
    assert {n: e for n, e in owui.items() if n in owui_off} == owui_off
    assert not [n for n in (*agent, *owui) if n.startswith(("ZOWE_", "RAG_ZOS_"))]
    for name in ("TOOL_RESEARCH_ENABLED", "TOOL_RESEARCH_TOOLS", "REQUEST_DEADLINE_S"):
        monkeypatch.setenv(name, agent[name]["value"])
    settings = Settings(_env_file=None)
    assert settings.zowe_mcp_enabled is False
    assert start_catalogue(settings, None) == ("manuals_search",)
    # Its own audit-key data key, and Open WebUI off (a caller that holds the Secret): the
    # agent's variables alone, and no audit key is asked for.
    keyed = run_new_template(_tools_alone_values({"auditKey": {"secretName": "rag-tools-audit", "key": "k2"}}),
                             chart=owui_chart)
    assert env_map(keyed["Deployment", "rag-openwebui"], "openwebui")["RAG_TOOL_RESEARCH_AUDIT_KEY"][
        "valueFrom"] == {"secretKeyRef": {"name": "rag-tools-audit", "key": "k2"}}
    headless = run_new_template(
        _tools_alone_values({"auditKey": {"secretName": ""}}, openwebui={"enabled": False}), chart=owui_chart)
    assert not {key for key in headless if key[1].startswith("rag-openwebui")}
    assert env_map(headless["Deployment", "rag-agent"])["TOOL_RESEARCH_ENTRY_SECRET"]["valueFrom"] == TOOLS_PIPE_REF


@pytest.mark.parametrize("top", [
    {"networkPolicy": {"enabled": False}}, {"networkPolicy": {"allowedNamespaces": ["tools"]}},
    {"metrics": {"enabled": True}},
])
def test_the_manuals_search_alone_takes_no_guard_of_the_zos_read(owui_chart, top):
    """The group and caller-path guards belong to the z/OS source (ADR-0012 D3). The
    manuals search returns what every signed-in user may read, and a caller that bypasses
    the Pipe has no secret, so the mode alone closes no path and changes no policy."""
    on = run_new_template(_tools_alone_values(**top), chart=owui_chart)
    off = _owui(owui_chart, top)
    assert {key for key in off if on[key] != off[key]} == {
        ("Deployment", "rag-agent"), ("Deployment", "rag-openwebui")}


def test_tool_research_entry_is_listed_only_while_the_agent_can_run_the_mode(zos_chart, owui_chart):
    """The agent refuses every turn while its catalogue is empty (ADR-0017 D3): with no tool
    listed the Pipe's switch is not rendered, with or without z/OS reads (a listed z/OS tool
    the bridge does not register is refused at render). With Open WebUI off (a dry run) only
    the agent's variables render."""
    empty = run_new_template(_tools_values({"tools": []}), chart=zos_chart)
    agent = env_map(empty["Deployment", "rag-agent"])
    assert agent["TOOL_RESEARCH_ENABLED"]["value"] == "true" and "TOOL_RESEARCH_TOOLS" not in agent
    assert empty["Deployment", "rag-openwebui"] == _zos(zos_chart)["Deployment", "rag-openwebui"]
    alone = _owui(owui_chart, {"toolResearch": {"enabled": True}})
    plain = _owui(owui_chart)
    assert {key for key in plain if alone[key] != plain[key]} == {("Deployment", "rag-agent")}
    agent, agent_off = env_map(alone["Deployment", "rag-agent"]), env_map(plain["Deployment", "rag-agent"])
    assert {n: e["value"] for n, e in agent.items() if n not in agent_off} == {"TOOL_RESEARCH_ENABLED": "true"}
    dry = run_new_template(_tools_values(zos={"dryRun": True}, openwebui={"enabled": False}), chart=zos_chart)
    assert not {key for key in dry if key[1].startswith("rag-openwebui")}
    assert env_map(dry["Deployment", "rag-agent"])["TOOL_RESEARCH_TOOLS"]["value"] == "dataset_read"
    assert TOOLS_OWUI_ENV not in yaml.safe_dump(list(dry.values()))


def test_tool_research_with_zos_reads_on_takes_the_reads_audit_key_named_again_or_not(zos_chart):
    """One audit key per deployment: with z/OS reads on the entry's tag is the read's, so the
    entry's audit Secret may stay empty, or name the read's Secret and key again (a site that
    ran the mode first keeps its key when it turns z/OS reads on). Both render the same."""
    plain = run_new_template(_tools_values(), chart=zos_chart)
    again = run_new_template(_tools_values({"auditKey": {"secretName": "zos-audit", "key": "audit-key"}}),
                             chart=zos_chart)
    assert again == plain
    assert "RAG_TOOL_RESEARCH_AUDIT_KEY" not in env_map(plain["Deployment", "rag-openwebui"], "openwebui")


def test_tool_research_keeps_the_monitoring_namespace_out_of_the_agent(zos_chart):
    """ADR-0012 D3(c): with the mode on, metrics render no ServiceMonitor and no monitoring
    ingress, exactly as with z/OS reads alone."""
    docs = run_new_template(_tools_values(metrics={"enabled": True}), chart=zos_chart)
    assert not [key for key in docs if key[0] == "ServiceMonitor"]
    policy = yaml.safe_dump(docs["NetworkPolicy", "rag-agent-ingress"])
    assert "monitoring" not in policy and "namespaceSelector" not in policy
    assert docs["NetworkPolicy", "rag-agent-ingress"] == _zos(
        zos_chart, metrics={"enabled": True})["NetworkPolicy", "rag-agent-ingress"]


def test_tool_research_chart_catalogue_is_the_agents():
    """The chart's refusal names the catalogue; it is the agent's closed tool table, so a tool
    the agent gains fails here until the chart accepts it. Its source is what the guards ask for."""
    from rosetta.config import TOOL_RESEARCH_TOOL_NAMES
    from rosetta.tool_names import SOURCES

    helpers = (CHART / "templates" / "_helpers.tpl").read_text(encoding="utf-8")
    (table,) = re.findall(r'define "rosetta.toolNames" -\}\}(.+)\{\{- end -\}\}\n', helpers)
    assert list(json.loads(table)["source"].items()) == list(SOURCES.items())
    assert TOOLS_CATALOGUE.startswith(
        f"toolResearch.tools must be a subset of {', '.join(TOOL_RESEARCH_TOOL_NAMES)} ")
    # The listing rule names no tool: a listed z/OS tool the bridge does not register is
    # refused before it, by the rule that follows that list.
    entry = helpers.split('define "rosetta.toolResearchEntry"')[1].split("{{- end -}}\n{{- end -}}")[0]
    assert not [line for line in entry.splitlines() if any(f'"{name}"' in line for name in TOOL_RESEARCH_TOOL_NAMES)]


# Each source's render decisions (ADR-0017 D4, D6, D10): the refusals its tools get with a need
# taken away, and whether listing one closes the agent's caller paths (no agent ServiceMonitor, no
# monitoring ingress). A source added to the table needs an entry here, which is its decision. A z/OS tool is refused without
# zosRead.enabled, whose own rule closes the paths; the manuals search is the agent's own retrieval.
_METRICS_ON = {"metrics": {"enabled": True, "serviceMonitor": {"enabled": True}}}
_SOURCE_RENDER_DECISIONS: dict[str, tuple[tuple[tuple[object, str], ...], object]] = {
    "zos": (((lambda tool: _tools_alone_values({"tools": [tool]}),
              "toolResearch.tools names dataset_read, member_list, dataset_list, dataset_lines, job_status or jes_spool_read without zosRead"),), None),
    "manuals": ((), None),
    "splunk": (((lambda tool: _tools_alone_values({"tools": [tool]}),
                 "toolResearch.tools names splunk_search without teamTools.splunk.enabled=true"),
                (lambda tool: _splunk_tool_values(tools=(tool,), splunk_tool={
                    "secretName": "rag-tools-splunk", "smf": {"smf30": dict(SPLUNK_SMF30)}, "pacedCheck": False}),
                 "toolResearch.tools names splunk_search before ADR-0017 D6's precondition holds")),
               # The general search is listed beside the fixed ones, over a catalogue.
               lambda tool: _splunk_tool_values(tools=("splunk_search", tool), gateway={"config": _splunk_config(catalogue={})})
               if tool == "splunk_explore" else _splunk_tool_values(tools=(tool,))),
    "gitlab": (((lambda tool: _tools_alone_values({"tools": [tool]}),
                 f"{GITLAB_NAMED} without teamTools.gitlab.enabled=true"),),
               lambda tool: _gitlab_tool_values(tools=(tool,))),
}


def _render_misses(chart, table: dict[str, str]) -> list[str]:
    """Each tool of `table` listed alone in `chart`: its source's refusals, and no agent
    ServiceMonitor or monitoring ingress while a tool of a source that closes the caller paths is
    listed. Returns what did not hold."""
    misses: list[str] = []
    for tool, source in table.items():
        if source not in _SOURCE_RENDER_DECISIONS:
            misses.append(f"chart: no render decision for source {source} ({tool})")
            continue
        refusals, closing = _SOURCE_RENDER_DECISIONS[source]
        for values, refusal in refusals:
            r = _helm_template_with_values(merge_values(base_values(), values(tool)), chart=chart)
            if r.returncode == 0:
                misses.append(f"chart: {tool} is not refused ({refusal[:48]})")
            elif refusal not in r.stderr:
                misses.append(f"chart: {tool} is refused otherwise ({refusal[:48]})")
        if closing is not None:
            r = _helm_template_with_values(merge_values(merge_values(base_values(), closing(tool)), _METRICS_ON), chart=chart)
            docs = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all(r.stdout) if d} if not r.returncode else {}
            policy = yaml.safe_dump(docs.get(("NetworkPolicy", "rag-agent-ingress"), "monitoring"))
            if r.returncode or ("ServiceMonitor", "rag-agent") in docs or "monitoring" in policy:
                misses.append(f"chart: {tool} listed leaves the agent's monitoring path open")
    return misses


def test_every_declared_tool_gets_its_sources_render_guards_and_closes_the_monitoring_path(owui_chart):
    """The chart's source guards, its paced-check rule and the monitoring path follow every tool
    of the agent's table (eight renders: a refusal each and one monitored render per gateway
    tool). The monitored path is open with the manuals search alone, so its absence is the tool's."""
    from rosetta.tool_names import SOURCES

    assert _render_misses(owui_chart, dict(SOURCES)) == []
    open_path = run_new_template(merge_values(_tools_alone_values(), _METRICS_ON), chart=owui_chart)
    assert ("ServiceMonitor", "rag-agent") in open_path
    assert _render_misses(owui_chart, {"read_memo": "memo"}) == ["chart: no render decision for source memo (read_memo)"]


def test_a_second_tool_of_a_source_gets_its_guards_from_the_charts_table_alone(owui_chart, tmp_path):
    """A Splunk tool added to the chart's generated table, and to nothing else of the chart, gets its
    source's refusals and closes the monitoring path; outside the table the check above names each miss."""
    import shutil

    stub = {"splunk_stub": "splunk"}
    assert _render_misses(owui_chart, stub) == [
        "chart: splunk_stub is refused otherwise (toolResearch.tools names splunk_search without t)",
        "chart: splunk_stub is refused otherwise (toolResearch.tools names splunk_search before AD)",
        "chart: splunk_stub listed leaves the agent's monitoring path open"]
    chart = tmp_path / "rosetta"
    shutil.copytree(owui_chart, chart)
    helpers = chart / "templates" / "_helpers.tpl"
    helpers.write_text(helpers.read_text(encoding="utf-8").replace(
        '{"source": {', '{"source": {"splunk_stub": "splunk", ', 1), encoding="utf-8")
    assert _render_misses(chart, stub) == []

# --- splunk_search: the agent as the Splunk gateway's second caller (ADR-0017 D4) ---

SPLUNK_SMF30 = {"index": "app_test", "sourcetype": "st:a", "retention_days": 30, "job": "F1", "step": "F2",
                "procstep": "F3", "program": "F4", "completion": "F5", "abend": "F6", "subtype": "F7"}
SPLUNK_AGENT_REF = {"secretKeyRef": {"name": "rag-tools-splunk", "key": "agent-secret"}}


def _splunk_tool_values(mode: str = "bearer", splunk_tool: dict | None = None, tools=("manuals_search", "splunk_search"),
                        gateway: dict | None = None) -> dict:
    """The Splunk gateway on for every sign-in and admin role, and the mode on with the
    manuals search and the Splunk search listed: the entry's Secrets, the agent's own gateway
    Secret and the SMF 30 site names. `splunk_tool` replaces the toolResearch.splunk block."""
    values = _splunk_values(mode, gateway)
    values["toolResearch"] = {
        "enabled": True, "tools": list(tools), "pipeSecret": {"secretName": "rag-tools-pipe"},
        "auditKey": {"secretName": "rag-tools-audit"},
        "splunk": {"secretName": "rag-tools-splunk", "smf": {"smf30": dict(SPLUNK_SMF30)}, "pacedCheck": True}
        if splunk_tool is None else {"pacedCheck": True, **splunk_tool}}
    # ADR-0017 D6: an operation deadline above 300 s and, with the paced-check record, below the
    # route timeout.
    values["requestDeadlineSeconds"] = 301
    values.setdefault("route", {})["timeoutSeconds"] = 600
    return values


def test_splunk_search_makes_the_agent_the_gateways_second_caller(owui_chart, monkeypatch):
    """With splunk_search listed the agent gets the gateway's URL and its own bearer by reference;
    the gateway gets the same reference, the SMF site names as smf.json in its configuration
    (which rolls the pod) and the agent's pods in its ingress. Nothing else changes, and the
    caller mode's own Secret and ingress stay as they were. The gateway's loader takes the
    rendered names file and the agent starts with the tool from the rendered pod."""
    from rosetta.config import Settings
    from rosetta.gateways import smf

    values = _splunk_tool_values()
    values["toolResearch"]["splunk"]["smf"]["smf30"] |= {"good_code": "0000", "job_number": "s.F8"}
    use = {k: SPLUNK_SMF30[k] for k in ("index", "sourcetype", "retention_days", "job")} | {
        "dataset": "D1", "record_type": "T1", "system": "s.SID"}
    vsam = {**use, "opened": "s.OK", "opened_value": "OK"}
    values["toolResearch"]["splunk"]["smf"] |= {"smf14_15": use, "smf62_64": vsam}
    on = run_new_template(values, chart=owui_chart)
    off = run_new_template(_splunk_tool_values(tools=("manuals_search",)), chart=owui_chart)
    assert set(on) == set(off)
    assert {key for key in off if on[key] != off[key]} == {
        ("Deployment", "rag-agent"), *(key for key in SPLUNK_KEYS if key[0] != "Service")}
    agent, agent_off = env_map(on["Deployment", "rag-agent"]), env_map(off["Deployment", "rag-agent"])
    assert {n: e for n, e in agent.items() if n not in agent_off} == {
        "TOOL_RESEARCH_SPLUNK_URL": {"name": "TOOL_RESEARCH_SPLUNK_URL", "value": "http://rag-splunk-gateway:8080"},
        "TOOL_RESEARCH_SPLUNK_SECRET": {"name": "TOOL_RESEARCH_SPLUNK_SECRET", "valueFrom": SPLUNK_AGENT_REF}}
    # The paced-check record renders with any tool list: it also lifts the mode deadline's bound.
    assert agent["TOOL_RESEARCH_SPLUNK_PACED_CHECK"] == agent_off["TOOL_RESEARCH_SPLUNK_PACED_CHECK"] == {
        "name": "TOOL_RESEARCH_SPLUNK_PACED_CHECK", "value": "true"}
    assert agent["TOOL_RESEARCH_TOOLS"]["value"] == "manuals_search,splunk_search"
    gw, gw_off = on["Deployment", "rag-splunk-gateway"], off["Deployment", "rag-splunk-gateway"]
    env, env_off = env_map(gw, "gateway"), env_map(gw_off, "gateway")
    assert {n: e for n, e in env.items() if n not in env_off} == {
        "SPLUNK_GATEWAY_AGENT_SECRET": {"name": "SPLUNK_GATEWAY_AGENT_SECRET", "valueFrom": SPLUNK_AGENT_REF},
        "SPLUNK_SMF_NAMES_FILE": {"name": "SPLUNK_SMF_NAMES_FILE", "value": f"{SPLUNK_MOUNT}/smf.json"}}
    assert {n: e for n, e in env.items() if n in env_off} == env_off
    mounts = gw["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
    assert {"name": "config", "mountPath": SPLUNK_MOUNT, "readOnly": True} in mounts
    data, data_off = on["ConfigMap", "rag-splunk-gateway"]["data"], off["ConfigMap", "rag-splunk-gateway"]["data"]
    names = json.loads(data.pop("smf.json"))
    assert names == {"smf30": {**SPLUNK_SMF30, "good_code": "0000", "job_number": "s.F8"}, "smf14_15": use,
                     "smf62_64": vsam} and data == data_off
    assert env["SPLUNK_SMF_NAMES_FILE"]["value"].endswith("/smf.json") and smf.NAMES_FILE_ENV == "SPLUNK_SMF_NAMES_FILE"
    allowed = json.loads(data["config.json"])["backend"]["allowed_indexes"]
    assert smf.site_names_from_doc(names, smf.load_templates()[0], allowed) == names
    checksum = "checksum/config"
    assert (gw["spec"]["template"]["metadata"]["annotations"][checksum]
            != gw_off["spec"]["template"]["metadata"]["annotations"][checksum])
    # A site with its own marked templates only: the gateway gets a names file that names no source.
    marked = json.loads(_splunk_config())
    marked["backend"]["templates"][0]["offer_to_agent"] = True
    alone = run_new_template(_splunk_tool_values(splunk_tool={"secretName": "rag-tools-splunk"},
                                                 gateway={"config": json.dumps(marked)}), chart=owui_chart)
    assert json.loads(alone["ConfigMap", "rag-splunk-gateway"]["data"]["smf.json"]) == {}
    policy = on["NetworkPolicy", "rag-splunk-gateway"]
    for labels in ({"app": "rag-agent"}, {"app": "rag-openwebui"}):
        assert policy_allows(policy, "ns", {}, 8080, labels)
    for labels in ({"app": "rag-feedback"}, {}):
        assert not policy_allows(policy, "ns", {}, 8080, labels)
    assert not policy_allows(policy, "ns", {}, 8081, {"app": "rag-agent"})
    assert not policy_allows(policy, "other", {"kubernetes.io/metadata.name": "other"}, 8080, {"app": "rag-agent"})
    assert policy["spec"]["egress"] == off["NetworkPolicy", "rag-splunk-gateway"]["spec"]["egress"]
    for name in ("TOOL_RESEARCH_ENABLED", "TOOL_RESEARCH_TOOLS", "TOOL_RESEARCH_SPLUNK_URL", "REQUEST_DEADLINE_S",
                 "TOOL_RESEARCH_SPLUNK_PACED_CHECK"):
        monkeypatch.setenv(name, agent[name]["value"])
    monkeypatch.setenv("TOOL_RESEARCH_SPLUNK_SECRET", "Sa7_-" * 8)  # the Secret's value, a stand-in
    assert Settings(_env_file=None).tool_research_tool_names() == ("manuals_search", "splunk_search")


def test_splunk_search_admits_no_monitoring_namespace_and_keeps_metrics(owui_chart):
    """ADR-0017 D4 closes the caller paths of ADR-0012 D3(c) for splunk_search as for z/OS
    reads: with metrics on, no monitoring namespace reaches the agent port and no agent
    ServiceMonitor points at it; unlisting the tool restores both."""
    values = {**_splunk_tool_values(), "metrics": {"enabled": True}}
    on = run_new_template(values, chart=owui_chart)
    assert _cross_namespace_peers(on) == [] and ("ServiceMonitor", "rag-agent") not in on
    assert env_map(on["Deployment", "rag-agent"])["METRICS_ENABLED"]["value"] == "true"
    off = run_new_template({**_splunk_tool_values(tools=("manuals_search",)), "metrics": {"enabled": True}},
                           chart=owui_chart)
    assert _cross_namespace_peers(off) != [] and ("ServiceMonitor", "rag-agent") in off


def test_splunk_search_not_listed_renders_its_values_nowhere(owui_chart):
    """The agent's gateway Secret and the SMF site names, set while splunk_search is not listed
    (with the mode on or off), render the same bytes as no such values (the paced-check record,
    which also lifts the mode deadline's bound, renders whenever it is set)."""
    for tools, enabled in ((("manuals_search",), True), ((), False)):
        values = _splunk_tool_values(tools=tools)
        values["toolResearch"]["enabled"] = enabled
        named = _splunk_render(owui_chart, values)
        values["toolResearch"]["splunk"] = {"pacedCheck": True}
        bare = _splunk_render(owui_chart, values)
        assert named.returncode == bare.returncode == 0, named.stderr + bare.stderr
        assert named.stdout == bare.stdout
        assert "SPLUNK_SMF" not in named.stdout and "agent-secret" not in named.stdout


# --- the GitLab tools: the agent as the GitLab gateway's second caller (ADR-0017 D4) ---

GITLAB_AGENT_REF = {"secretKeyRef": {"name": "rag-tools-gitlab", "key": "agent-secret"}}
_GITLAB_READS = ("manuals_search", "read_file", "read_job_log")


def _gitlab_tool_values(mode: str = "bearer", tools=_GITLAB_READS, gateway: dict | None = None,
                        secret: str | None = "rag-tools-gitlab") -> dict:
    """The GitLab gateway on for every sign-in and admin role, and the mode on with
    `tools` listed: the entry's Secrets and the agent's own gateway Secret (none when None)."""
    values = _gitlab_values(mode, gateway)
    values["toolResearch"] = {
        "enabled": True, "tools": list(tools), "pipeSecret": {"secretName": "rag-tools-pipe"},
        "auditKey": {"secretName": "rag-tools-audit"}, **({"gitlab": {"secretName": secret}} if secret else {})}
    return values


@pytest.mark.parametrize("mode", ["bearer", "oidc"])
def test_gitlab_reads_make_the_agent_the_gateways_second_caller(owui_chart, monkeypatch, mode):
    """In either auth mode, with a GitLab read listed the agent gets the gateway's URL and its own
    bearer by reference, the gateway gets the same reference as GITLAB_GATEWAY_AGENT_SECRET and
    the agent's pods in its ingress, and nothing else changes. The agent starts with the tools
    from the rendered pod."""
    from rosetta.config import Settings

    on = run_new_template(_gitlab_tool_values(mode), chart=owui_chart)
    off = run_new_template(_gitlab_tool_values(mode, tools=("manuals_search",)), chart=owui_chart)
    assert set(on) == set(off)
    assert {key for key in off if on[key] != off[key]} == {
        ("Deployment", "rag-agent"), ("Deployment", "rag-gitlab-gateway"), ("NetworkPolicy", "rag-gitlab-gateway")}
    agent, agent_off = env_map(on["Deployment", "rag-agent"]), env_map(off["Deployment", "rag-agent"])
    assert {n: e for n, e in agent.items() if n not in agent_off} == {
        "TOOL_RESEARCH_GITLAB_URL": {"name": "TOOL_RESEARCH_GITLAB_URL", "value": "http://rag-gitlab-gateway:8080"},
        "TOOL_RESEARCH_GITLAB_SECRET": {"name": "TOOL_RESEARCH_GITLAB_SECRET", "valueFrom": GITLAB_AGENT_REF}}
    env = env_map(on["Deployment", "rag-gitlab-gateway"], "gateway")
    env_off = env_map(off["Deployment", "rag-gitlab-gateway"], "gateway")
    assert {n: e for n, e in env.items() if n not in env_off} == {
        "GITLAB_GATEWAY_AGENT_SECRET": {"name": "GITLAB_GATEWAY_AGENT_SECRET", "valueFrom": GITLAB_AGENT_REF}}
    assert {n: e for n, e in env.items() if n in env_off} == env_off
    policy = on["NetworkPolicy", "rag-gitlab-gateway"]
    for labels in ({"app": "rag-agent"}, {"app": "rag-openwebui"}):
        assert policy_allows(policy, "ns", {}, 8080, labels)
    for labels in ({"app": "rag-feedback"}, {}):
        assert not policy_allows(policy, "ns", {}, 8080, labels)
    assert not policy_allows(policy, "ns", {}, 8081, {"app": "rag-agent"})
    assert not policy_allows(policy, "other", {"kubernetes.io/metadata.name": "other"}, 8080, {"app": "rag-agent"})
    assert not policy_allows(off["NetworkPolicy", "rag-gitlab-gateway"], "ns", {}, 8080, {"app": "rag-agent"})
    assert policy["spec"]["egress"] == off["NetworkPolicy", "rag-gitlab-gateway"]["spec"]["egress"]
    for name in ("TOOL_RESEARCH_ENABLED", "TOOL_RESEARCH_TOOLS", "TOOL_RESEARCH_GITLAB_URL", "REQUEST_DEADLINE_S"):
        monkeypatch.setenv(name, agent[name]["value"])
    monkeypatch.setenv("TOOL_RESEARCH_GITLAB_SECRET", "Ga7_-" * 8)  # the Secret's value, a stand-in
    assert Settings(_env_file=None).tool_research_tool_names() == _GITLAB_READS


def test_gitlab_reads_admit_no_monitoring_namespace_and_keep_metrics(owui_chart):
    """ADR-0017 D4 closes the caller paths of ADR-0012 D3(c) for the GitLab reads: with metrics
    on, no monitoring namespace reaches the agent port and no agent ServiceMonitor points at it;
    unlisting the reads restores both."""
    on = run_new_template({**_gitlab_tool_values(), "metrics": {"enabled": True}}, chart=owui_chart)
    assert _cross_namespace_peers(on) == [] and ("ServiceMonitor", "rag-agent") not in on
    assert env_map(on["Deployment", "rag-agent"])["METRICS_ENABLED"]["value"] == "true"
    off = run_new_template({**_gitlab_tool_values(tools=("manuals_search",)), "metrics": {"enabled": True}},
                           chart=owui_chart)
    assert _cross_namespace_peers(off) != [] and ("ServiceMonitor", "rag-agent") in off


def test_gitlab_reads_not_listed_render_their_values_nowhere(owui_chart):
    """The agent's GitLab Secret, set while no GitLab read is listed (with the mode on or off),
    renders the same bytes as no such value: the GitLab gateway and the agent are unchanged."""
    for tools, enabled in ((("manuals_search",), True), ((), False)):
        named = _gitlab_tool_values(tools=tools)
        named["toolResearch"]["enabled"] = enabled
        bare = _gitlab_tool_values(tools=tools, secret=None)
        bare["toolResearch"]["enabled"] = enabled
        named_r, bare_r = _splunk_render(owui_chart, named), _splunk_render(owui_chart, bare)
        assert named_r.returncode == bare_r.returncode == 0, named_r.stderr + bare_r.stderr
        assert named_r.stdout == bare_r.stdout
        assert "rag-tools-gitlab" not in named_r.stdout and "agent-secret" not in named_r.stdout


_BOTH_TOOLS = ["dataset_read", "manuals_search"]


_ENTRY_TOOLS = [[], ["dataset_read"], ["manuals_search"], _BOTH_TOOLS, _BOTH_TOOLS[::-1], ["member_list"],
                ["dataset_read", "member_list"]]
_ENTRY_REGISTERED = [["dataset_read"], ["job_status"], ["dataset_read", "job_status"], ["dataset_read", "member_list"]]


# The selections whose two lists agree: every listed z/OS tool is registered by the bridge
# (the others are refused at render, test_tool_research_refuses_a_z_os_tool_the_bridge_does_not_register).
@pytest.mark.parametrize(("tools", "registered"), [
    (tools, registered) for registered in _ENTRY_REGISTERED for tools in _ENTRY_TOOLS
    if all(tool in registered for tool in tools if tool != "manuals_search")])
def test_tool_research_entry_is_listed_exactly_when_the_agents_catalogue_is_not_empty(
        zos_chart, tools, registered):
    """ADR-0017 D3, D10: the agent offers the operator's whole list when the bridge registers
    every z/OS tool on it, else nothing, and it refuses every turn with nothing to offer. For
    every selection the chart renders, it lists the docs Pipe's entry for exactly the
    selections the agent's own rule gives a catalogue for, and hands the agent the list as
    written."""
    from rosetta.agent.answer_tools import start_catalogue
    from rosetta.config import Settings

    offered = start_catalogue(
        Settings(_env_file=None, tool_research_enabled=True, tool_research_tools=",".join(tools),
                 zowe_mcp_enabled=True, request_deadline_s=3600.0), registered)
    zos = {"enabledTools": registered,
           **({"jesJobnamePrefixes": ["TEAM"]} if "job_status" in registered else {}),
           **({"libraryAllowlist": ["USER.JCL"]} if "member_list" in registered else {})}
    docs = run_new_template(_tools_values({"tools": tools}, zos=zos), chart=zos_chart)
    agent = env_map(docs["Deployment", "rag-agent"])
    assert agent["TOOL_RESEARCH_ENABLED"]["value"] == "true"
    assert agent.get("TOOL_RESEARCH_TOOLS", {"value": ""})["value"] == ",".join(tools)
    listed = TOOLS_OWUI_ENV in env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert listed is bool(offered), (tools, registered, offered)
    # Written out as well, so the agent's rule cannot move both sides at once unseen.
    assert listed is bool(tools)


def test_tool_research_switch_renders_with_the_shipped_pipe():
    """The shipped Pipe reads the switch the chart renders."""
    pipe = (CHART / "files" / "openwebui" / "docs_pipe.py").read_text(encoding="utf-8")
    assert f'TOOL_RESEARCH_ENV = "{TOOLS_OWUI_ENV}"' in pipe
    docs = run_new_template(_tools_values())
    owui = env_map(docs["Deployment", "rag-openwebui"], "openwebui")
    assert owui[TOOLS_OWUI_ENV]["value"] == "true"
    # The entry's secret and, with z/OS reads off, its audit key, under the names the Pipe reads.
    alone = env_map(run_new_template(_tools_alone_values())["Deployment", "rag-openwebui"], "openwebui")
    for constant, name, rendered in (("TOOL_RESEARCH_SECRET_ENV", "RAG_TOOL_RESEARCH_ENTRY_SECRET", owui),
                                     ("TOOL_RESEARCH_AUDIT_KEY_ENV", "RAG_TOOL_RESEARCH_AUDIT_KEY", alone)):
        assert f'{constant} = "{name}"' in pipe and "secretKeyRef" in rendered[name]["valueFrom"]


def test_no_render_reaches_the_agent_through_a_route_or_an_oauth_port(owui_chart):
    """ADR-0018 (replacing the ADR-0012 D3(c) render refusal): with every optional component
    on, nothing routes to the agent Service, which exposes only its in-cluster HTTP port."""
    docs = _owui(owui_chart, {**FEEDBACK_ON, "metrics": {"enabled": True}})
    backends = {(key[1], doc["spec"]["to"]["name"]) for key, doc in docs.items() if key[0] == "Route"}
    assert backends == {("rag-openwebui", "rag-openwebui")}
    assert ("ServiceAccount", "rag-agent") not in docs
    svc = docs["Service", "rag-agent"]
    assert svc["spec"]["ports"] == [{"name": "http", "port": 8080, "targetPort": "http"}]
    assert "annotations" not in svc["metadata"]
    pod = docs["Deployment", "rag-agent"]["spec"]["template"]["spec"]
    assert [c["name"] for c in pod["containers"]] == ["agent"]
    assert "serviceAccountName" not in pod
    assert not [v for v in pod["volumes"] if "secret" in v]
    policy = docs[POLICY_KEY]["spec"]["ingress"]
    assert {p["port"] for rule in policy for p in rule["ports"]} == {8080}
    assert not [rule for rule in policy for peer in rule["from"]
                if peer.get("namespaceSelector", {}).get("matchLabels") == ROUTER_LABEL]


# ------------------------------------------------- scheduled site evaluation

SITE_EVAL_OBJECTS = {("CronJob", "rag-site-eval"), ("PersistentVolumeClaim", "rag-site-eval")}
SITE_EVAL_ENV = ("SITE_EVAL_WINDOW_MINUTES", "SITE_EVAL_MAX_CALLS", "SITE_EVAL_PAUSE_S", "SITE_EVAL_ROWS",
                 "SITE_EVAL_CONCURRENCY", "SITE_EVAL_STOP_AFTER_FAILURES", "SITE_EVAL_JOB")


def _pod_spec(doc: dict) -> dict:
    """The PodSpec of a workload, a CronJob's included (one level deeper)."""
    if doc["kind"] == "CronJob":
        return doc["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    return doc["spec"]["template"]["spec"]


def _every_agent_env_values(**site_eval) -> dict:
    """Every optional agent env entry on: feedback, z/OS reads, tool research, the gateway key
    and CA, OpenObserve (the base values' tracing), metrics, optional model fields, tunables."""
    values = _tools_values()
    merge_values(values, {
        **FEEDBACK_ON,
        "gateway": {"apiKeySecretName": "gw-keys", "caConfigMapName": "gw-ca"},
        "metrics": {"enabled": True},
        "requestDeadlineSeconds": 200,
        "models": {"embedding": {"maxInputChars": 4000},
                   "reasoning": {"baseUrl": "http://llm/v1", "model": "m", "maxModelLen": 65536,
                                 "chatImagesEnabled": True, "chatImageMaxBytes": 2097152,
                                 "extraBody": {"a": 1}}},
        "tunables": {"agent": {"RESEARCH_MAX_ROUNDS": 1, "HTTP_CONNECT_RETRIES": 3}},
    })
    if site_eval:
        values["siteEval"] = site_eval
    return values


def test_site_eval_off_by_default_renders_nothing_and_changes_nothing(zos_chart):
    """Default off: no rag-site-eval object and no SITE_EVAL_* entry anywhere; an explicit
    off with every other siteEval value set renders the default bytes."""
    for values in (base_values(), merge_values(base_values(), _every_agent_env_values())):
        chart = zos_chart if "zosRead" in values else CHART
        default = _helm_template_with_values(values, chart=chart)
        assert default.returncode == 0, default.stderr
        assert "rag-site-eval" not in default.stdout and "SITE_EVAL" not in default.stdout
        off = merge_values(json.loads(json.dumps(values)), {"siteEval": {
            "enabled": False, "start": "23:59", "windowMinutes": 720, "maxCalls": 102, "pauseSeconds": 0.5,
            "rows": 48, "concurrency": 4, "stopAfterFailures": 10}})
        explicit = _helm_template_with_values(off, chart=chart)
        assert explicit.returncode == 0, explicit.stderr
        assert explicit.stdout == default.stdout


def test_site_eval_on_adds_one_cronjob_and_one_claim_and_changes_nothing_else(zos_chart):
    """On adds exactly the CronJob and the claim, and the evaluation pod's label to the policy of the
    Qdrant pods, which admits callers by label; every other object, the agent Deployment included,
    is unchanged. No policy selects the evaluation pod, so none admits traffic to it."""
    for extra, chart in (({}, CHART), (_every_agent_env_values(), zos_chart)):
        off = run_new_template(extra, chart=chart)
        on = run_new_template({**extra, "siteEval": {"enabled": True}}, chart=chart)
        assert set(on) - set(off) == SITE_EVAL_OBJECTS and set(off) <= set(on)
        assert {key for key in off if on[key] != off[key]} == {QDRANT_POLICY_KEY}
        pod_labels = on["CronJob", "rag-site-eval"]["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"]
        for key, policy in on.items():
            if key[0] == "NetworkPolicy":
                selector = policy["spec"]["podSelector"].get("matchLabels") or {}
                assert selector and any(pod_labels.get(k) != v for k, v in selector.items()), key


# The Secret references the evaluation pod may hold: the read-only Qdrant key and the gateway's
# model keys, the ones its own agent process calls with. Any other is refused by name.
SITE_EVAL_SECRET_ENV = {"QDRANT_API_KEY", "LLM_API_KEY", "EMBED_API_KEY", "RERANK_API_KEY"}


def _secret_refs(doc) -> set:
    """Every (Secret, key) a rendered object references, wherever it sits."""
    found = set()

    def walk(node):
        if isinstance(node, dict):
            ref = node.get("secretKeyRef")
            if isinstance(ref, dict):
                found.add((ref.get("name"), ref.get("key")))
            if isinstance(node.get("secret"), dict):    # a volume, or a projected source
                secret = node["secret"]
                found.add((secret.get("secretName") or secret.get("name"), "*volume*"))
            if isinstance(node.get("secretRef"), dict):
                found.add((node["secretRef"].get("name"), "*envFrom*"))
            for pull in node.get("imagePullSecrets") or ():
                found.add((pull.get("name"), "*imagePullSecrets*"))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(doc)
    return found


def test_site_eval_job_env_is_the_agent_env_in_order_without_unlisted_secrets(zos_chart):
    """One env list: the Job's entries are the agent container's, in the same order, less every
    Secret reference not in the allowed set, then the five SITE_EVAL_* entries; no name twice;
    the agent gains none of them."""
    for extra, chart in (({}, CHART), (_every_agent_env_values(), zos_chart)):
        docs = run_new_template({**extra, "siteEval": {"enabled": True}}, chart=chart)
        agent = container_map(docs["Deployment", "rag-agent"])["agent"]["env"]
        job = next(c for c in _pod_spec(docs["CronJob", "rag-site-eval"])["containers"] if c["name"] == "site-eval")
        names = [e["name"] for e in job["env"]]
        assert len(names) == len(set(names)), "duplicate env name"
        carried = [e for e in agent if "valueFrom" not in e or e["name"] in SITE_EVAL_SECRET_ENV]
        assert job["env"][:len(carried)] == carried
        assert tuple(names[len(carried):]) == SITE_EVAL_ENV
        assert not [e for e in agent if e["name"].startswith("SITE_EVAL")]
        env = {e["name"]: e for e in job["env"]}
        assert env["SITE_EVAL_JOB"] == {"name": "SITE_EVAL_JOB", "valueFrom": {
            "fieldRef": {"fieldPath": "metadata.labels['job-name']"}}}
        # The read-only Qdrant key, never the writer key.
        assert env["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"]["key"] == "read-only-api-key"
    every = env_map({"spec": {"template": {"spec": _pod_spec(docs["CronJob", "rag-site-eval"])}}}, "site-eval")
    for name in ("FEEDBACK_ENABLED", "ZOWE_MCP_ENABLED", "TOOL_RESEARCH_ENABLED", "SSL_CERT_FILE",
                 "LLM_API_KEY", "RESEARCH_MAX_ROUNDS"):
        assert name in every, name
    for name in ("FEEDBACK_API_KEY", "ZOWE_MCP_AUTH_TOKEN", "ZOWE_MCP_PIPE_SECRET", "OTEL_EXPORTER_OTLP_HEADERS",
                 "TOOL_RESEARCH_ENTRY_SECRET"):
        assert name not in every, name


@pytest.mark.parametrize("key", [None, "shared-key"])
def test_site_eval_pod_holds_only_the_secrets_its_agent_process_calls_with(zos_chart, key):
    """Every integration on (feedback, z/OS reads with their bridge token, Pipe secret and audit
    key, tool research, Open WebUI, OpenObserve, the gateway key and CA, metrics): the CronJob
    references exactly the read-only Qdrant key and the gateway's three model keys, and no
    other Secret by env, envFrom, volume or projected volume; the image pull Secret (the
    kubelet's, not the process's) is the only other reference. The agent Deployment keeps every reference it had."""
    values = _every_agent_env_values()
    merge_values(values, {"pullSecret": {"name": "pull"}})
    if key:
        merge_values(values, {"gateway": {"apiKeySecretKey": key}})
    docs = run_new_template({**values, "siteEval": {"enabled": True}}, chart=zos_chart)
    agent_env = env_map(docs["Deployment", "rag-agent"])
    qdrant = agent_env["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"]["name"]
    assert agent_env["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"]["key"] == "read-only-api-key"
    allowed = {(qdrant, "read-only-api-key")} | {
        ("gw-keys", key or default) for default in ("llm-api-key", "embed-api-key", "rerank-api-key")}
    # The image pull Secret is the kubelet's, never in the process environment.
    assert _secret_refs(docs["CronJob", "rag-site-eval"]) == allowed | {("pull", "*imagePullSecrets*")}
    held = {(e["valueFrom"]["secretKeyRef"]["name"], e["valueFrom"]["secretKeyRef"]["key"])
            for e in agent_env.values() if "secretKeyRef" in e.get("valueFrom", {})}
    assert held > allowed       # the serving agent still holds its integration credentials
    for name in ("fb-secret", "zos-bridge", "zos-pipe", "zos-audit", "zos-read", "rag-tools-pipe",
                 "openobserve-credentials", "owui-secrets"):
        assert name not in {n for n, _ in _secret_refs(docs["CronJob", "rag-site-eval"])}
    # The tool-research entry's own Secret is in the agent's list, and only there filtered out.
    assert ("rag-tools-pipe", "pipe-secret") in held


def test_site_eval_pod_holds_only_the_qdrant_key_with_tool_research_alone(zos_chart):
    """Tool research on with z/OS reads off: the entry's Secret (agent) and its audit key (Open
    WebUI only) stay with the serving pods; without a gateway key the pod holds the read-only
    Qdrant key alone."""
    docs = run_new_template({**_tools_alone_values(), "siteEval": {"enabled": True}}, chart=zos_chart)
    qdrant = env_map(docs["Deployment", "rag-agent"])["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"]["name"]
    assert _secret_refs(docs["CronJob", "rag-site-eval"]) == {(qdrant, "read-only-api-key")}
    assert ("rag-tools-pipe", "pipe-secret") in _secret_refs(docs["Deployment", "rag-agent"])
    assert ("rag-tools-audit", "audit-key") in _secret_refs(docs["Deployment", "rag-openwebui"])


def _night_env(container: dict) -> dict:
    """A rendered container's environment as a process would see it: a Secret reference reads
    as a stand-in value; the job-name label as a Job started by hand."""
    env = {}
    for entry in container["env"]:
        source = entry.get("valueFrom") or {}
        if "secretKeyRef" in source:
            env[entry["name"]] = "secret-" + source["secretKeyRef"]["key"]
        elif "fieldRef" in source:
            env[entry["name"]] = "rag-site-eval-rehearse-1"
        else:
            env[entry["name"]] = entry["value"]
    return env


# Each serving integration the night switches off, as chart values (z/OS reads, tool research
# and Open WebUI need the z/OS chart); research mode stays on, as served.
SITE_EVAL_SWITCH_VALUES = {
    "feedback": FEEDBACK_ON,
    "metrics": {"metrics": {"enabled": True}},
    "zos_reads": _zos_values(),
    "tool_research": _tools_values({"tools": ["dataset_read", "manuals_search"]}),
    "tool_research_alone": _tools_alone_values(),
    "research_mode": {"requestDeadlineSeconds": 270, "models": {"reasoning": {"researchModeEnabled": True}}},
}

_CHILD_AGENT = """
import http.server, json, sys
from rosetta.config import Settings
port = int(sys.argv[sys.argv.index("--port") + 1])
print(json.dumps({"action": "settings_away_from_default", "settings": Settings().away_from_default()}),
      flush=True)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/livez" else 404)
        self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer(("127.0.0.1", port), H).serve_forever()
"""


# "all": every switch together; tool research alone means z/OS reads off, so it is not among them.
@pytest.mark.parametrize("switches", [(name,) for name in SITE_EVAL_SWITCH_VALUES] + [
    tuple(name for name in SITE_EVAL_SWITCH_VALUES if name != "tool_research_alone")],
                         ids=[*SITE_EVAL_SWITCH_VALUES, "all"])
def test_site_eval_pod_runs_a_night_with_every_serving_switch_on(zos_chart, tmp_path, monkeypatch, switches):
    """The rendered pod environment, each serving integration on alone and all together (trace
    export is the base values' OpenObserve): the night's configuration loads, its own agent
    process (a real Settings in a child of the module's own launcher) reports the expected
    start-up list, and the night ends ran / rehearsed. The expected list is the same whether it
    is derived from the CronJob's environment or the serving Deployment's."""
    import sys

    from rosetta.eval import site_night as sn

    values = {"siteEval": {"enabled": True}}
    for name in switches:
        values = merge_values(values, json.loads(json.dumps(SITE_EVAL_SWITCH_VALUES[name])))
    docs = run_new_template(values, chart=zos_chart)
    job = next(c for c in _pod_spec(docs["CronJob", "rag-site-eval"])["containers"] if c["name"] == "site-eval")
    env = _night_env(job)
    serving = _night_env(container_map(docs["Deployment", "rag-agent"])["agent"])
    assert sn.expected_settings(env) == sn.expected_settings(serving)
    src = str(Path(sn.__file__).resolve().parents[2])
    env.update(PATH=os.environ.get("PATH", ""), PYTHONPATH=src, ORT_DISABLE_TELEMETRY="1",
               SITE_EVAL_PAUSE_S="0")

    class Identity:
        def __init__(self, _settings, expected, release):
            self.expected = expected

        def read(self):
            return sn.Identity(servable=True, release="r", build="b", model="m", settings=self.expected)

        def build(self):
            return "b"

    class Generator:
        def __init__(self, *_args):
            pass

        def part(self, *, seed, positions, want, seen, gate):
            asked = list(positions)[:want or 2]
            for _ in asked:
                gate.call(lambda: True, 1)
            rows = [{"id": f"GEN-{i:012x}", "query": "q", "gold_chunk_ids": ["c"]} for i in asked]
            return sn.GoldPart(rows=rows, manifest={"counts": {"sampled": len(rows), "kept": len(rows)}},
                               asked=asked, failed=[])

    class Agents(sn.SiteAgents):
        def __init__(self, pod_env, tmp):
            super().__init__(pod_env, tmp, start_s=60, argv=[sys.executable, "-c", _CHILD_AGENT])

    monkeypatch.setattr(sn, "SiteIdentity", Identity)
    monkeypatch.setattr(sn, "SiteGenerator", Generator)
    monkeypatch.setattr(sn, "SiteAgents", Agents)
    # The launcher looks twice a second whether the agent is up: here twenty times.
    pause = sn.time.sleep
    monkeypatch.setattr(sn.time, "sleep", lambda seconds: pause(min(seconds, 0.05)))
    monkeypatch.setattr(sn.SiteAgent, "ask", lambda self, row: {"verdict": "pass", "seconds": 1.0})
    root, receipt = tmp_path / "lab", tmp_path / "termination"
    assert sn._main(root, receipt, env) == 0
    got = json.loads(receipt.read_text())
    assert (got["state"], got["reason"], got["units"]) == ("ran", "rehearsed", "4/4")


@pytest.mark.parametrize(("site", "schedule", "deadline", "numbers"), [
    ({}, "30 1 * * *", 240 * 60 + 1200, ("240", "600", "2", "200", "1", "3")),
    ({"start": "08:09", "windowMinutes": 30, "maxCalls": 102, "pauseSeconds": 0, "rows": 48, "concurrency": 2,
      "stopAfterFailures": 1}, "9 8 * * *", 30 * 60 + 1200, ("30", "102", "0", "48", "2", "1")),
    ({"start": "23:59", "windowMinutes": 720, "maxCalls": 20000, "pauseSeconds": 0.5, "rows": 400,
      "concurrency": 4, "stopAfterFailures": 10}, "59 23 * * *", 720 * 60 + 1200,
     ("720", "20000", "0.5", "400", "4", "10")),
    ({"start": "00:00"}, "0 0 * * *", 240 * 60 + 1200, ("240", "600", "2", "200", "1", "3")),
])
def test_site_eval_cronjob_contract(site, schedule, deadline, numbers):
    resources = {"requests": {"cpu": "300m", "memory": "600Mi"}, "limits": {"cpu": "3", "memory": "3Gi"}}
    docs = run_new_template({"siteEval": {"enabled": True, **site}, "resources": {"agent": resources},
                             "gateway": {"caConfigMapName": "model-ca"}, "pullSecret": {"name": "pull"},
                             "_namespace": "rag-ns"})
    cron = docs["CronJob", "rag-site-eval"]
    assert cron["metadata"] == {"name": "rag-site-eval", "namespace": "rag-ns", "labels": {"app": "rag-site-eval"}}
    spec = cron["spec"]
    assert spec["schedule"] == schedule
    assert (spec["concurrencyPolicy"], spec["startingDeadlineSeconds"]) == ("Forbid", 3600)
    assert (spec["successfulJobsHistoryLimit"], spec["failedJobsHistoryLimit"]) == (7, 7)
    job = spec["jobTemplate"]["spec"]
    assert spec["jobTemplate"]["metadata"]["labels"] == {"app": "rag-site-eval"}
    assert job["backoffLimit"] == 2 and job["activeDeadlineSeconds"] == deadline
    assert job["podFailurePolicy"] == {"rules": [
        {"action": "FailJob", "onExitCodes": {"containerName": "site-eval", "operator": "In", "values": [3]}},
        {"action": "Ignore", "onPodConditions": [{"type": "DisruptionTarget", "status": "True"}]},
    ]}
    assert job["template"]["metadata"]["labels"] == {"app": "rag-site-eval"}
    pod = _pod_spec(cron)
    assert pod["restartPolicy"] == "Never" and pod["automountServiceAccountToken"] is False
    assert "serviceAccountName" not in pod and "serviceAccount" not in pod
    assert pod["imagePullSecrets"] == [{"name": "pull"}]
    # The ingest Job's pod and container hardening, exactly.
    ingest = _pod_spec(run_new_job_only({"ingest": {"corpusPVC": "corpus"}})["Job", "ingest"])
    assert pod["securityContext"] == ingest["securityContext"]
    (container,) = pod["containers"]
    assert container["securityContext"] == ingest["containers"][0]["securityContext"]
    agent = container_map(docs["Deployment", "rag-agent"])["agent"]
    assert container["name"] == "site-eval" and container["image"] == agent["image"]
    assert container["imagePullPolicy"] == agent["imagePullPolicy"]
    assert container["command"] == ["python3", "-m", "rosetta.eval.site_night"]
    assert container["args"] == ["--root", "/lab"]
    assert (container["terminationMessagePath"], container["terminationMessagePolicy"]) == (
        "/dev/termination-log", "File")
    assert container["resources"] == resources == agent["resources"]
    assert "ports" not in container and "readinessProbe" not in container
    env = {e["name"]: e.get("value") for e in container["env"]}
    assert tuple(env[name] for name in SITE_EVAL_ENV[:6]) == numbers
    _assert_app_read_only_paths(pod, "site-eval", {"/tmp", "/lab"})
    mounts = {m["mountPath"]: m for m in container["volumeMounts"]}
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes[mounts["/lab"]["name"]]["persistentVolumeClaim"] == {"claimName": "rag-site-eval"}
    assert mounts["/etc/gateway-ca"]["readOnly"] is True
    assert volumes[mounts["/etc/gateway-ca"]["name"]] == next(
        v for v in _pod_spec(docs["Deployment", "rag-agent"])["volumes"] if v["name"] == "gateway-ca")


def test_site_eval_arms_render_one_variable_only_when_set():
    """Unset (no arm) renders the CronJob of main byte for byte; set, the pod gains
    SITE_EVAL_ARMS as its last entry and nothing else changes: no arm key is in the pod's own
    environment (the night applies the arm to its candidate process only), no other object
    moves."""
    off = run_new_template({"siteEval": {"enabled": True}})
    unset = run_new_template({"siteEval": {"enabled": True, "arms": ""}})
    on = run_new_template({"siteEval": {"enabled": True, "arms": "ANSWER_HIT_LIMIT:32,ANSWER_SELECT_ENABLED:false"}})
    assert unset == off
    assert {key for key in off if on[key] != off[key]} == {("CronJob", "rag-site-eval")}
    before = _pod_spec(off["CronJob", "rag-site-eval"])["containers"][0]["env"]
    after = _pod_spec(on["CronJob", "rag-site-eval"])["containers"][0]["env"]
    assert after == [*before, {"name": "SITE_EVAL_ARMS", "value": "ANSWER_HIT_LIMIT:32,ANSWER_SELECT_ENABLED:false"}]


def test_site_eval_claim_is_kept_rwo_1gi_on_the_data_class():
    """Turning the key off removes the CronJob (Helm prunes what the release no longer renders)
    and keeps the claim: helm.sh/resource-policy keep, like the chart's other data claims."""
    on = run_new_template({"siteEval": {"enabled": True}, "storage": {"className": "block-rwo"}})
    claim = on["PersistentVolumeClaim", "rag-site-eval"]
    assert claim["metadata"]["annotations"] == {"helm.sh/resource-policy": "keep"}
    assert claim["metadata"]["labels"] == {"app": "rag-site-eval"}
    assert claim["spec"] == {"accessModes": ["ReadWriteOnce"], "storageClassName": "block-rwo",
                             "resources": {"requests": {"storage": "1Gi"}}}
    feedback = run_new_template({**FEEDBACK_ON, "storage": {"className": "block-rwo"}})
    assert claim["spec"]["storageClassName"] == feedback["PersistentVolumeClaim", "rag-feedback-data"]["spec"][
        "storageClassName"]
    off = run_new_template({"siteEval": {"enabled": False}, "storage": {"className": "block-rwo"}})
    assert not SITE_EVAL_OBJECTS & set(off)


def test_site_eval_never_renders_in_the_ingest_or_generations_render(tmp_path):
    """ingest.sh and generations.sh render only the ingest Job (and the work claim) templates:
    with the key on, those renders are the bytes of the key off and hold neither object."""
    on = {"siteEval": {"enabled": True}}
    for mode, templates in (
            ({"ingest": {"enabled": True, "corpusPVC": "corpus"}},
             ("templates/ingest-job.yaml", "templates/ingest-work-pvc.yaml")),
            ({"ingest": {"enabled": False, "generations": {"args": ["list"]}}}, ("templates/ingest-job.yaml",))):
        for template in templates:
            renders = []
            for extra in ({}, on):
                values_file = tmp_path / "values.yaml"
                values_file.write_text(yaml.safe_dump(
                    merge_values(merge_values(base_values(), json.loads(json.dumps(mode))), extra)))
                r = run(["helm", "template", "mainframe-rag", str(CHART), "--namespace", "ns",
                         "-f", str(values_file), "--show-only", template], cwd=REPO)
                assert r.returncode == 0, r.stderr
                renders.append(r.stdout)
            assert renders[0] == renders[1], (mode, template)
            assert "rag-site-eval" not in renders[1] and "CronJob" not in renders[1]


def test_site_eval_objects_are_in_the_deploy_ownership_inventory():
    """The next deploy adopts what this one created: every object the release renders with the
    key on passes the application ownership preflight."""
    from scripts.airgap import check_app_ownership

    docs = run_new_template({"siteEval": {"enabled": True}, **FEEDBACK_ON})
    items = [{"apiVersion": d["apiVersion"], "kind": d["kind"],
              "metadata": {"name": d["metadata"]["name"], "namespace": d["metadata"]["namespace"]}}
             for d in docs.values()]
    assert {(i["kind"], i["metadata"]["name"]) for i in items} >= SITE_EVAL_OBJECTS
    check_app_ownership.check({"kind": "List", "items": items}, "ns")


# ---- what the values schema refuses

# Wrong values by part and key. The schema speaks before any template and names every refused place of one render, so
# all of these share a handful of renders. Written by hand: read from the schema, a dropped rule would take its row along.
# "false" as a text would switch a part on.
WRONG_VALUES = {
    "models.reasoning": {
        "maxModelLen": [511, 1048577, "16384"], "reservedOutputTokens": [127, "x"], "thinkingReserveTokensComplex": [65537, "x"],
        "thinkingReserveTokensSimple": ["x"], "model": [" "], "modelId": ["a b"], "otherModels.keys": [["a, b"]],
        "otherModels.models.0.id": ["a b"], "otherModels.models.0.label": ["", "a" * 61],
        "levels.low.model": ["a b"], "levels.low.effort": ["hard"], "levels.low.plan_steps": [0, 31, "x"],
        **dict.fromkeys(("chatImagesEnabled", "codingModeEnabled", "researchModeEnabled", "splModeEnabled"), ("false",)),
        "reasoningEffortSimple": ["unsupported"], "reasoningEffortComplex": ["unsupported"],
        "reasoningEfforts": ["low,maximal", "low, medium", ""], "stream": ["true"],
        "chatMaxPriorTurnChars": [199, 200001, "4000"], "chatMaxTurns": [0, 201, "x"], "answerHitLimit": [0, 101, "16"],
        "retrieveMaxChunksPerDoc": [0, 101, "x"], "imageTokenReserve": [255, 65537, "6144"], "answerSelectEnabled": ["false"],
        "answerExpandEnabled": ["true"], "chatImageMaxBytes": [1023, 20971521, "x"], "chatImageMaxCount": [0, 9, "x"],
        "chatImageMaxPixels": [4095, "4194304"], "followupAnchorEnabled": ["true"],
        "tokenCountSource": ["usage", "", "Tokenize"], "effortTransport": ["template", "top-level"], "extraBody": ["{}"]},
    "models.embedding": {"baseUrl": ["vllm:8000"], "dimension": [0, "x"], "revision": ["   "], "maxInputChars": [-1, 999, 1000001, 1000.5, "1000"]},
    "models.rerank": {"enabled": ["false"], "endpointOrder": ["nope"]},
    "": {"requestDeadlineSeconds": [-1, 3601, "300", 1.5], "requestMaxConcurrent": [-1, 1001, "2"], "requestQueueMax": [1.5, "x"],
         "requestQueueWaitSeconds": [301, -1, "x"], "requestMaxBodyBytes": [1048575, 268435457, "25165824", 25165824.5],
         "requestBodyBudgetBytes": [1048575, 4294967297, "134217728"], "gateway.apiKeySecretName": ["Bad_Name!"],
         "gateway.apiKeySecretKey": ["a b"], "gateway.caConfigMapName": ["Bad_Name"], "groupStatement.secretName": ["Bad_Name"],
         "pullSecret.name": ["Bad_Name"], "openobserve.credentialsSecretName": ["Bad_Name"], "openobserve.retentionDays": ["x"],
         "openobserve.storage.size": ["10"], "replicaCount": [0, 9, "x"], "tracing.serviceName": ["a b"],
         "storage.className": ["nfs-client", "managed-NFS"], "route.timeoutSeconds": [0], "tracing.endpoint": ["oo:4318"],
         "metrics.enabled": ["false"], "metrics.collector.enabled": ["false"], "qdrantRelease": [""]},
    "images": {"agent.repository": [""], "agent.tag": ["HEAD"], "agent.digest": ["sha256:abc"], "ingest.tag": ["latest"], "openobserve.digest": ["v1.1.2"],
               "openobserve.tag": [""], "otelcol.tag": [""]},
    "ingest": {"workers": [0, "x"], "peerUrls": [["http://peer-0:6333"]], "retireDocs": [['bad"quote'], ["SA22*"], ["a__DOC__"], [""]],
               "collectionPolicy.shardNumber": [0, "x"], "collectionPolicy.replicationFactor": ["x"], "collectionPolicy.writeConsistencyFactor": ["x"], "workSize": ["10"],
               **dict.fromkeys(("enabled", "reingest", "contextualEnabled", "authorizeFromCatalog"), ("false",)),
               "embedTimeoutSeconds": [9, 601, "60"], "qdrantIngestTimeoutSeconds": [29, 601, 30.5, "x"],
               "generations.args": [["list", "a b"], ["list", "$(id)"], "list"]},
    "networkPolicy": {"enabled": ["false"], "allowedNamespaces": [["Bad_Name"], ["mcp", "mcp"], ["a" * 64], [""], "mcp"]},
    "feedback": {"enabled": ["true"], "secretName": ["Bad_Name"], "storageSize": ["ten", "0Gi"], "retentionDays": [0, 3651, "180"]},
    "siteEval": {
        "enabled": ["true"], "start": ["25:00", "1:30", "24:00", "12:60", "", "01:30:00"], "windowMinutes": [5, 29, 721, 240.5, "x"],
        "maxCalls": [20001, -1, 0, 101, "x"], "rows": [47, 401, "x"], "pauseSeconds": [61, -1, "2"], "concurrency": [0, 5, 1.5, "x"],
        "stopAfterFailures": [0, 11, "x"], "arms": ["x", "ANSWER_HIT_LIMIT:32,", "ANSWER_HIT_LIMIT=32;RERANK_ENABLED=true"]},
    "openwebui": {
        "enabled": ["true"], "secretName": ["Bad_Name"], "host": ["https://docs.example"], "retentionDays": [0, 3651, "30"],
        "storageSize": ["lots"], "chats.share": ["yes"], "chats.temporaryEnforced": [1, "false"],
        "chats.shareWithAllUsers": ["false"], "ratings.enabled": ["false"], "oidc.clientId": ["a,b", "a b"],
        "oidc.providerUrl": ["http://idp.example/.well-known/openid-configuration", "https://idp.example/realms/x"],
        "oidc.groupClaim": ["", " "], "oidc.rolesClaim": ["", " "],
        "oidc.emailClaim": ["", " "], "oidc.usernameClaim": [""], "oidc.allowedRoles": ["docs staff"], "oidc.adminRoles": ["staff,"],
        "oidc.scopes": ["", " ", "email profile", "openid,email", "openid  email", "openidx email"],
        "idpEgress.cidrs": [["0.0.0.0/33"], ["idp.example"]], "idpEgress.port": [0, "443", "", " "]},
    "teamTools": {
        "splunk.authMode": ["basic", "none"], "splunk.splunkEgress.port": [0], "splunk.splunkEgress.cidrs": [["splunk.example.test"]],
        "splunk.secretName": ["Bad_Name"], "gitlab.authMode": ["basic", "none"], "gitlab.gitlabEgress.port": [0],
        "gitlab.gitlabEgress.cidrs": [["gitlab.example.test"]], "gitlab.secretName": ["Bad_Name"],
        "model.apiKeySecretKey": ["a b"], "splunk.enabled": ["false"], "gitlab.enabled": ["false"],
        **dict.fromkeys(("model.egress.cidrs", "splunk.idpEgress.cidrs", "gitlab.idpEgress.cidrs"), (["idp.example"],))},
    "tunables.agent": {"SPLUNK_TOOL_GROUPS": [["docs-admins", "docs-owners"], "docs-admins,docs-owners ", "docs-admins,,docs-owners"]},
    "zosRead": {
        "datasetAllowlist": [["sys1.parmlib"], ["SYS1.*"], ["SYS1.GDG(-1)"], ["'SYS1.PARMLIB'"], ["SYS1.PARMLIB,SYS1.PROCLIB"]],
        "libraryAllowlist": [["SYS1.PARMLIB(IEASYS00)"], "SYS1.PARMLIB", ["SYS1.*"]], "enabledTools": [["write_dataset"], ["dataset_read", "uss_read"]], "datasetAttributes": ["true"],
        "jesJobnamePrefixes": [["PAY*"]], "jesOwnerPrefixes": [[""]], "spoolDds": [["*"]], "programReader": ["true"], "javaReader": ["true"], "programMap": ["true"], "ftp.hostIp": ["192.0.2.0/24", "zos.example.invalid"], "ftp.transportMode": ["auto"],
        "enabled": ["false"], "ftp.plainAccepted": ["false"], "ftp.encoding": ["a b"], "defaultSystem": ["sysa"],
        "ftp.passivePorts.first": [-1, "x"], "ftp.passivePorts.last": [65536],
        "ftp.port": [0, "x"], "ftp.host": ["ftp://192.0.2.44"], "ftp.maxSessions": [33, "x"], "ftp.memberForm": ["'{dsn}{member}'"], "ftp.datasetForm": ["AUTO"], "secretName": ["Bad_Name"], "securityProductDecides": [["libraries"], ["all"]],
        "auditKey.secretName": ["Bad_Name"], "bridgeToken.secretName": ["Bad_Name"], "pipeSecret.secretName": ["Bad_Name"],
        "auditKey.key": ["bad key"], "nodeNames": [["worker_a!"], ["a" * 64], "worker-a"]},
    "zosRead.connectors.0": {
        "id": ["Prod"], "systems": [["sysa"], []], "groups": [["a,b"], [], [""]], "connection": ["https"], "spoolDds": [["*"]], "programReader": ["true"], "javaReader": ["true"], "programMap": ["true"], "zosmf.codePage": ["037"],
        "hints.0.name": ["<", "a" * 45], "hints.0.says": ["<", "a" * 161], "jobs.system": ["sysa"], "jobs.groups": [["a,b"], [], [""]],
        "jobs.prefix": ["ONE"], "jobs.volume": ["VOLUME1"], "jobs.job_prefix": ["LONGER"], "jobs.job_card": ["", "a" * 4097],
        "jobs.code_page": ["IBM-1140"], "jobs.results": ["tape"], "jobs.macro_libraries": [["A" * 45]], "jobs.step_libraries": [["A" * 45]]},
    "toolResearch": {
        "enabled": ["true", 1], "tools": ["dataset_read", [1], ["dataset_read", "dataset_read"], ["Dataset Read"], [""]],
        "pipeSecret.secretName": ["Bad_Name"], "auditKey.key": ["bad key"],
        "auditKey.secretName": ["Bad_Name"], "splunk.secretName": ["Bad_Name"], "splunk.pacedCheck": ["false"], "siteMap": ["a" * 65537]},
}
# Right values that the schema must go on taking: at the site only a new release could give one back.
RIGHT_VALUES = {
    "images.agent.pullPolicy": ["Always", "Never"], "models.rerank.endpointOrder": ["rerank_first"],
    "models.reasoning.reasoningEffortSimple": ["low", "high", "xhigh"], "models.reasoning.reasoningEffortComplex": ["low", "high"],
    "models.reasoning.levels.low.effort": ["quick", "standard", "thorough"], "models.reasoning.levels.low.plan_steps": [30],
    "models.reasoning.extraBody": [{"top_k": 1}, {"chat_template_kwargs": {}}], "ingest.retireDocs": [["SA22"]],
    "zosRead.ftp.transportMode": ["ftps"], "zosRead.securityProductDecides": [["datasets", "jobs"]],
    "zosRead.connectors.0.connection": ["ftp", "zosmf"], "zosRead.connectors.0.jobs.results": ["data_sets", "spool"],
    "zosRead.connectors.0.jobs.code_page": ["IBM-037", "IBM-1047", "IBM-500"],
}
# Keys the schema does not know: retired ones, and places where a password or a pattern must never stand. A misspelt key in
# any other block would be a setting that nobody applies.
UNKNOWN_KEYS = (
    "ui", "route.enabled", "models.reasoning.condenseEnabled", "ingest.aliasPublish", "ingest.generations.extra", "tracing.backend",
    "tracing.jaeger", "images.jaeger", "images.oauthProxy", "networkPolicy.extra", "feedback.extra", "siteEval.storageSize",
    "siteEval.resources", "openwebui.replicas", "openwebui.extra", "openwebui.chats.openSharing", "teamTools.groupId",
    "teamTools.splunk.approvedRoles", "teamTools.gitlab.approvedRoles", "teamTools.gitlab.tokenScopes", "zosRead.approvedRoles", "zosRead.mock", "toolResearch.tiers",
    "toolResearch.deadlineSeconds", "toolResearch.pipeSecret.value", "toolResearch.pipeSecret.key", "toolResearch.auditKey.value",
)
MISSPELT_IN = """
    gateway groupStatement images.agent ingest.collectionPolicy metrics metrics.collector metrics.serviceMonitor models models.embedding
    models.reasoning.levels models.reasoning.levels.low models.reasoning.otherModels models.reasoning.otherModels.models.0 models.rerank
    openobserve openobserve.storage openwebui.idpEgress openwebui.oidc openwebui.ratings pullSecret resources storage teamTools.model
    teamTools.model.egress teamTools.splunk.splunkEgress teamTools.splunk.idpEgress teamTools.gitlab.gitlabEgress teamTools.gitlab.idpEgress
    toolResearch.gitlab toolResearch.splunk toolResearch.splunk.smf zosRead.auditKey zosRead.bridgeToken zosRead.pipeSecret zosRead.ftp
    zosRead.ftp.passivePorts zosRead.connectors.0 zosRead.connectors.0.hints.0 zosRead.connectors.0.jobs zosRead.connectors.0.zosmf
"""
# Keys that a null may not take away: the pod would run with a default that no check has seen.
NEEDED_KEYS = """
    requestQueueWaitSeconds requestMaxBodyBytes requestBodyBudgetBytes openwebui.oidc.groupClaim openwebui.oidc.rolesClaim
    openwebui.idpEgress.port siteEval.start siteEval.windowMinutes siteEval.maxCalls siteEval.pauseSeconds siteEval.rows siteEval.concurrency
    siteEval.stopAfterFailures storage ingest.collectionPolicy.replicationFactor ingest.collectionPolicy.shardNumber
    ingest.collectionPolicy.writeConsistencyFactor ingest.enabled ingest.workers images.ingest.repository replicaCount metrics.enabled
    tracing.enabled route.timeoutSeconds pullSecret.name resources.agent models.embedding.baseUrl models.embedding.model
    models.embedding.dimension models.rerank.enabled models.rerank.model models.rerank.endpointOrder models.reasoning.baseUrl
    networkPolicy requestDeadlineSeconds requestMaxConcurrent openobserve.retentionDays feedback.retentionDays resources.feedback resources.goals
    resources.openwebui teamTools.splunk.resources teamTools.gitlab.resources zosRead.resources ingest.resources
""", "networkPolicy.enabled resources.agent.limits zosRead.resources.limits.memory"  # below them


def _everything() -> dict:
    """Values with every part on, so that a rule which asks for a neighbour finds it."""
    values = merge_values(base_values(), _gitlab_values(splunk=True))
    merge_values(values, _splunk_tool_values(tools=("dataset_read", "splunk_search", "read_file")))
    merge_values(values, {
        **FEEDBACK_ON, "zosRead": _zos_values()["zosRead"], "siteEval": {"enabled": True},
        "toolResearch": {"auditKey": {"secretName": "zos-audit"}, "gitlab": {"secretName": "rag-tools-gitlab"}}})
    return json.loads(json.dumps(values))  # a caller changes them


def _refused_places(values: dict) -> set[str]:
    """The places that the schema names, dotted: "+" stands before a key it does not know, "-" before one it misses."""
    done = _helm_template_with_values(values)
    assert (done.returncode, done.stdout) == (1, ""), done.stderr
    places = set()
    for pointer, reason in re.findall(r"- at '([^']*)': (.*)", done.stderr):
        place, names = pointer.strip("/").replace("/", "."), re.findall(r"'([^']*)'", reason)
        if kind := {"additional": "+", "missing": "-"}.get(reason.split()[0]):
            places |= {kind + f"{place}.{name}".strip(".") for name in names}
        elif reason.startswith("invalid propertyName"):
            places.add("+" + names[0])  # helm names no place for this rule
        elif place and not re.fullmatch(r"(validation|'(allOf|anyOf|oneOf)') failed", reason):
            places.add(re.sub(r"\.\d+$", "", place))
    return places


def _every_entry() -> dict:
    """The same with what stands in lists: one system with jobs, one other model."""
    return merge_values(_everything(), {
        "models": {"reasoning": {"otherModels": {"keys": ["B_KEY"], "models": [{"id": "b", "label": "B", "settings": {}}]}}},
        "zosRead": {"connectors": [{
            "id": "prod", "systems": ["SYSA"], "groups": ["staff"], "secretName": "zos", "bridgeToken": {"secretName": "zos"},
            "hints": [{"name": "A", "says": "a"}], "jobs": {
                "system": "SYSA", "groups": ["staff"], "prefix": "A.B", "volume": "V", "job_prefix": "J", "job_card": "a", "code_page": "IBM-037",
                "results": "spool", "macro_libraries": [], "step_libraries": [], "volume_hints": {}, "max_kept": 1}}]}})


def test_the_schema_refuses_every_wrong_unknown_or_missing_value_by_name():
    rows = {f"{part}.{key}".strip("."): wrong for part, keys in WRONG_VALUES.items() for key, wrong in keys.items()}
    rows["storage"] = [{"className": wrong} for wrong in rows.pop("storage.className")]  # the rule stands one place higher
    rounds = [({path: wrong[turn] for path, wrong in rows.items() if turn < len(wrong)}, "") for turn in range(max(map(len, rows.values())))]
    unknown = [*UNKNOWN_KEYS, *(f"{block}.extra" for block in MISSPELT_IN.split())]
    for turn, (wrong, kind) in enumerate([*rounds, (dict.fromkeys(unknown, 1), "+"),
                                          *((dict.fromkeys(keys.split()), "-") for keys in NEEDED_KEYS)]):
        values = _every_entry()
        right = {} if kind else {path: right[turn % len(right)] for path, right in RIGHT_VALUES.items()}
        for path, value in {**right, **wrong}.items():
            set_path(values, path, value)
        assert _refused_places(values) == {kind + path for path in wrong}


def test_the_schema_refuses_a_value_whose_partner_is_missing_and_request_fields_with_an_owner():
    values = merge_values(_everything(), {
        "models": {"reasoning": {"model": "foo", "baseUrl": "", "effortTransport": "chat_template", "otherModels": {"models": [{}]},
                                 "extraBody": {"chat_template_kwargs": {"reasoning_effort": "low"}}}},
        "gateway": {"apiKeySecretName": "", "apiKeySecretKey": ""},  # no key at all is fine
        "storage": {"className": ""}, "tracing": {"enabled": "false"},
        "ingest": {"enabled": True, "corpusPVC": "", "authorizeFromCatalog": True},
        "networkPolicy": {"enabled": False, "allowedNamespaces": ["mcp"]},
        "feedback": {"secretName": ""}, "requestQueueWaitSeconds": 0})
    assert _refused_places(values) == {
        "models.reasoning.baseUrl", "models.reasoning.effortTransport", "ingest.corpusPVC", "ingest.retireDocs",
        "networkPolicy.allowedNamespaces", "feedback.secretName", "requestQueueWaitSeconds", "storage.className", "tracing.enabled",
        "-models.reasoning.otherModels.keys", *(f"-models.reasoning.otherModels.models.0.{name}" for name in ("id", "label", "settings"))}
    owned = ("model", "messages", "stream", "stream_options", "max_tokens", "max_completion_tokens", "temperature", "reasoning_effort")
    values = _everything()
    values["models"]["reasoning"] = {"baseUrl": "http://vllm:8000/v1", "model": None, "otherModels": {"keys": []}, "extraBody": {
        **dict.fromkeys(owned, 1), "chat_template_kwargs": "text"}}
    values["gateway"] = {"apiKeySecretName": "", "apiKeySecretKey": "k"}
    values.update(requestMaxConcurrent=0, requestQueueWaitSeconds=0)  # no limit needs no time to wait
    values["toolResearch"]["pipeSecret"] = "rag-tools"
    values["ingest"].update(authorizeFromCatalog=True, retireDocs=None)
    values["zosRead"]["connectors"] = [{"hints": [{}], "jobs": {}}]
    entry = ("id", "systems", "groups", "secretName", "bridgeToken", "hints.0.name", "hints.0.says", *(f"jobs.{name}" for name in (
        "system", "groups", "prefix", "volume", "job_prefix", "job_card", "code_page", "results", "macro_libraries", "step_libraries", "volume_hints", "max_kept")))
    assert _refused_places(values) == {
        "toolResearch.pipeSecret", "-models.reasoning.model", "models.reasoning.extraBody.chat_template_kwargs", "-models.reasoning.effortTransport",
        "-models.reasoning.otherModels.models", "gateway.apiKeySecretName",
        "-ingest.retireDocs", *(f"-zosRead.connectors.0.{name}" for name in entry), *(f"+{name}" for name in owned)}


# ---- what the templates refuse

PRIVATE_KEY = f"-----BEGIN PRIVATE KEY-----\n{SECRET_KEY_BODY}\n-----END PRIVATE KEY-----\n"
CA_BUNDLES = ("openwebui.oidc.caBundle", "teamTools.splunk.caBundle", "teamTools.gitlab.caBundle", "zosRead.ftp.caBundle")
NO_PEM = tuple(f"{path} must hold only PEM certificates (-----BEGIN CERTIFICATE----- blocks, no key or other text); the value is not shown" for path in CA_BUNDLES)
OWUI_MISSING = "Open WebUI is enabled by default (ADR-0008) but required site inputs are missing: "
WILD_ROLE = "openwebui.oidc.allowedRoles and adminRoles must not contain * or the baseline role signed-in"
OWN_KEY = ("teamTools.model.apiKeySecretKey must name Open WebUI's own LiteLLM key (ADR-0010 TD3), not the shared "
           "gateway.apiKeySecretKey or another model leg's key")
SPLUNK_MISSING, GITLAB_MISSING, ZOS_MISSING = (
    f"{part}.enabled=true but required inputs are missing: " for part in ("teamTools.splunk", "teamTools.gitlab", "zosRead"))
NOT_REGISTERED = "toolResearch.tools names dataset_read, member_list, dataset_list, dataset_lines, job_status or jes_spool_read that zosRead.enabledTools does not name"
DECIDES = "zosRead.securityProductDecides names a kind (datasets, jobs) that has a list"
TOKEN_SHARED = "zosRead.bridgeToken.secretName must differ from zosRead.secretName and zosRead.auditKey.secretName"
PIPE_SHARED = "zosRead.pipeSecret.secretName must differ from zosRead.secretName, zosRead.bridgeToken.secretName and zosRead.auditKey.secretName"
ENTRY_SHARED = "toolResearch.pipeSecret.secretName must differ from every zosRead Secret and from toolResearch.auditKey.secretName"
LONG_ANSWER = "toolResearch.tools names splunk_search before ADR-0017 D6's precondition holds"
ONE_AUDIT_KEY = "toolResearch.auditKey must be empty or name the Secret and key of zosRead.auditKey while zosRead.enabled=true"
LIVE = ("zosRead", "teamTools.splunk", "teamTools.gitlab")
READERS = ("zosRead.enabled=true refused", "toolResearch.tools names splunk_search", GITLAB_NAMED)


def _each(text: str, *parts: str) -> tuple[str, ...]:
    return tuple(text.format(part) for part in parts)


# Deployments with every part on, each wrong in many places at once: how each message starts, and what calls for it.
REFUSED = {
    "a front end without its names, numbers that do not fit": [
        (OWUI_MISSING + "openwebui.secretName, openwebui.host, openwebui.oidc.providerUrl, openwebui.oidc.clientId. Set them, or opt out",
         {"openwebui.secretName": "", "openwebui.host": "", "openwebui.oidc.providerUrl": "", "openwebui.oidc.clientId": ""}),
        (WILD_ROLE, {"openwebui.oidc.allowedRoles": "staff,*"}),
        (NO_PEM[0], {"openwebui.oidc.caBundle": "  \n"}),
        ("openwebui.ratings.enabled=true requires feedback.enabled=true", {"openwebui.ratings": {"enabled": True}, "feedback.enabled": False}),
        ("metrics.collector.enabled=true requires metrics.enabled=true", {"metrics.collector": {"enabled": True}}),
        ("metrics.serviceMonitor.enabled=true requires metrics.enabled=true", {"metrics.serviceMonitor": {"enabled": True}}),
        ("openobserve.credentialsSecretName is required", {"openobserve.credentialsSecretName": ""}),
        ("requestBodyBudgetBytes must be at least requestMaxBodyBytes", {"requestMaxBodyBytes": 268435456, "requestBodyBudgetBytes": 268435455}),
        ("DEPARTMENT_KEY_GROUPS needs CALLER_MODEL_KEYS_ENABLED=true", {"tunables.agent.DEPARTMENT_KEY_GROUPS": "A=a"}),
        (("DEPARTMENT_KEY_GROUPS needs groupStatement.secretName", *_each("{}.enabled=true refused without groupStatement.secretName", *LIVE)),
         {"groupStatement.secretName": ""}),
        (("tunables.agent.TOOL_RESEARCH_DEADLINE_S must be a number from 1 to 299 without toolResearch.splunk.pacedCheck=true",
          LONG_ANSWER),
         {"toolResearch.splunk.pacedCheck": False, "tunables.agent.TOOL_RESEARCH_DEADLINE_S": 300}),
        ((SPLUNK_MISSING + "teamTools.splunk.secretName, teamTools.splunk.splunkEgress.cidrs, gateway.apiKeySecretName. ",
          GITLAB_MISSING + "teamTools.gitlab.secretName, teamTools.gitlab.gitlabEgress.cidrs, gateway.apiKeySecretName. "),
         {"teamTools.splunk.secretName": "", "teamTools.splunk.splunkEgress.cidrs": [], "teamTools.gitlab.secretName": "",
          "teamTools.gitlab.gitlabEgress.cidrs": [], "gateway.apiKeySecretName": ""}),
        (ZOS_MISSING + "zosRead.ftp.host, zosRead.ftp.hostIp, zosRead.ftp.passivePorts, zosRead.ftp.caBundle. ",
         {"zosRead.ftp.host": "", "zosRead.ftp.hostIp": "", "zosRead.ftp.passivePorts": {"first": 0, "last": 0}, "zosRead.ftp.transportMode": "ftps"}),
        ("zosRead.enabled=true refused without zosRead.auditKey.secretName", {"zosRead.auditKey.secretName": ""}),
        ("zosRead.auditKey.key must not be empty", {"zosRead.auditKey.key": ""}),
        ("zosRead.enabled=true refused without zosRead.bridgeToken.secretName", {"zosRead.bridgeToken.secretName": ""}),
        ("toolResearch.tools names splunk_search without toolResearch.splunk.secretName", {"toolResearch.splunk.secretName": ""}),
        ("toolResearch.tools names splunk_search with nothing to search with", {"toolResearch.splunk.smf": {}}),
        ("zosRead.enabledTools names a JES tool but zosRead.jesJobnamePrefixes and zosRead.jesOwnerPrefixes are both empty",
         {"zosRead.enabledTools": ["dataset_read", "jes_spool_read"]}),
        (f"{GITLAB_NAMED} without toolResearch.gitlab.secretName", {"toolResearch.gitlab.secretName": ""}),
    ],
    "nobody named and no network policy": [
        ((OWUI_MISSING + "openwebui.oidc.allowedRoles, openwebui.oidc.adminRoles, openwebui.idpEgress.cidrs, route.destinationCA. Set them, or opt out",
          f"{GITLAB_NAMED} without openwebui.oidc.allowedRoles"),
         {"openwebui.oidc.allowedRoles": "", "openwebui.oidc.adminRoles": "", "openwebui.idpEgress.cidrs": [], "route.destinationCA": "  "}),
        (("zosRead.enabled=true refused without tunables.agent.ZOS_TOOL_GROUPS", "teamTools.splunk.enabled=true refused without tunables.agent.SPLUNK_TOOL_GROUPS",
          "teamTools.gitlab.enabled=true refused without tunables.agent.GITLAB_TOOL_GROUPS"), {"tunables.agent": {}}),
        (("feedback.enabled=true requires networkPolicy.enabled=true", *_each("{} with networkPolicy.enabled=false (AGENT_NETWORK_POLICY)", *READERS)),
         {"networkPolicy.enabled": False}),
        (NO_PEM, {"zosRead.ftp.transportMode": "ftps", **dict.fromkeys(CA_BUNDLES, SPLUNK_CA + PRIVATE_KEY)}),
        (_each("{}.enabled=true with gateway.caConfigMapName", "teamTools.splunk", "teamTools.gitlab"), {"gateway.caConfigMapName": "site-ca"}),
        ("the operation deadline (tunables.agent.TOOL_RESEARCH_DEADLINE_S, else requestDeadlineSeconds) must be below route.timeoutSeconds",
         {"route.timeoutSeconds": 301}),
        ("metrics.collector.enabled=true requires metrics.enabled=true",
         {"metrics.enabled": True, "metrics.collector": {"enabled": True}, "tracing.endpoint": "http://collector.platform:4318"}),
        (ZOS_MISSING + "zosRead.secretName, zosRead.datasetAllowlist. ", {"zosRead.secretName": "", "zosRead.datasetAllowlist": []}),
        ("zosRead.ftp.passivePorts.first must not be above zosRead.ftp.passivePorts.last", {"zosRead.ftp.passivePorts": {"first": 50100, "last": 50000}}),
        ("zosRead.ftp.host is an IPv4 address that differs from zosRead.ftp.hostIp", {"zosRead.ftp.host": "192.0.2.45"}),
        ("zosRead.enabledTools must name at least one approved tool", {"zosRead.enabledTools": []}),
    ],
    "admin roles and namespaces outside the groups": [
        (_each("{} with networkPolicy.allowedNamespaces set (AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES)", *READERS), {"networkPolicy.allowedNamespaces": ["tools"]}),
        # The second role, the first role, and a role that only begins like a group.
        (_each("{}.enabled=true refused: every role in openwebui.oidc.adminRoles must be listed in tunables.agent.", *LIVE),
         {"openwebui.oidc.adminRoles": "zq-leads,zq-it", "tunables.agent.ZOS_TOOL_GROUPS": "zq-leads", "tunables.agent.SPLUNK_TOOL_GROUPS": "zq-it",
          "tunables.agent.GITLAB_TOOL_GROUPS": "zq-lead,zq-it"}),
        ("openwebui.chats.share and openwebui.chats.shareWithAllUsers are refused while a live source (z/OS, Splunk or GitLab) is on for only some",
         {"openwebui.chats.share": True}),
        (WILD_ROLE, {"openwebui.oidc.allowedRoles": "signed-in"}),
        (NO_PEM, {"zosRead.ftp.transportMode": "ftps", **dict.fromkeys(CA_BUNDLES, PRIVATE_KEY + SPLUNK_CA)}),
        (OWN_KEY, {"teamTools.model.apiKeySecretKey": "embed-api-key"}),
        (("teamTools.splunk.config: key gateway must be \"splunk\"", "teamTools.splunk.config: backend.ca_file must be /etc/mainframe-rag/splunk-gateway/ca-bundle.crt",
          "teamTools.splunk.config: key auth is required in oidc mode",
          "teamTools.splunk.config: token_exchange.client_secret_env must be SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"),
         {"teamTools.splunk.authMode": "oidc", "teamTools.splunk.config": json.dumps({
             "gateway": "gitlab", "backend": {"ca_file": "/etc/pki/site-ca/ca.pem"}, "token_exchange": {"client_secret_env": "OTHER_ENV"}})}),
        (("teamTools.gitlab.config: key gateway must be \"gitlab\"", "teamTools.gitlab.config: backend.ca_file must be /etc/mainframe-rag/gitlab-gateway/ca-bundle.crt",
          "teamTools.gitlab.config: key auth is required in oidc mode",
          "teamTools.gitlab.config: token_exchange.client_secret_env must be GITLAB_GATEWAY_TOKEN_EXCHANGE_SECRET"),
         {"teamTools.gitlab.authMode": "oidc", "teamTools.gitlab.config": json.dumps({
             "gateway": "splunk", "backend": {}, "token_exchange": {"client_secret_env": "SPLUNK_GATEWAY_TOKEN_EXCHANGE_SECRET"}})}),
        ((SPLUNK_MISSING + "teamTools.splunk.idpEgress.cidrs. ", GITLAB_MISSING + "teamTools.gitlab.idpEgress.cidrs. "),
         {"teamTools.splunk.idpEgress.cidrs": [], "teamTools.gitlab.idpEgress.cidrs": []}),
        (TOKEN_SHARED, {"zosRead.bridgeToken.secretName": "zos-audit"}),
        (PIPE_SHARED, {"zosRead.pipeSecret.secretName": "zos-read"}),
        (ENTRY_SHARED, {"toolResearch.pipeSecret.secretName": "rag-tools-audit"}),
        (ONE_AUDIT_KEY, {"toolResearch.auditKey.secretName": "rag-tools-audit"}),
        ("toolResearch.splunk.secretName must differ from teamTools.splunk.secretName, ", {"toolResearch.splunk.secretName": "splunk-gw"}),
        ("toolResearch.gitlab.secretName must differ from teamTools.gitlab.secretName, toolResearch.splunk.secretName, ", {"toolResearch.gitlab.secretName": "gitlab-gw"}),
        ("toolResearch.tools must be a subset of dataset_read, manuals_search,", {"toolResearch.tools": ["dataset_read", "splunk_search", "read_file", "gitlab_search"]}),
        (DECIDES, {"zosRead.securityProductDecides": ["jobs"], "zosRead.jesJobnamePrefixes": ["TEAM"]}),
        (ZOS_MISSING + "zosRead.datasetAllowlist. ", {"zosRead.datasetAllowlist": []}),  # the word opens its own kind only
        (NOT_REGISTERED, {"zosRead.enabledTools": ["job_status"]}),
        (LONG_ANSWER, {"tunables.agent.TOOL_RESEARCH_DEADLINE_S": 299}),  # the mode's own deadline goes before the request's
    ],
    "names that only look alike": [
        # Another case, a role that a group begins with, and a group that the role begins with.
        (_each("{}.enabled=true refused: every role in openwebui.oidc.adminRoles must be listed in tunables.agent.", *LIVE),
         {"openwebui.oidc.adminRoles": "zq-lead", "tunables.agent.ZOS_TOOL_GROUPS": "ZQ-LEAD", "tunables.agent.SPLUNK_TOOL_GROUPS": "zq-leads",
          "tunables.agent.GITLAB_TOOL_GROUPS": "zq"}),
        ("openwebui.chats.share and openwebui.chats.shareWithAllUsers are refused", {"openwebui.chats.shareWithAllUsers": True}),
        (WILD_ROLE, {"openwebui.oidc.allowedRoles": "staff,signed-in"}),
        (NO_PEM[0], {"openwebui.oidc.caBundle": "-----BEGIN CERTIFICATE-----\n%%%\n-----END CERTIFICATE-----\n"}),
        (OWN_KEY, {"teamTools.model.apiKeySecretKey": "rerank-api-key"}),
        (_each("teamTools.{}.config must be one JSON object", "splunk", "gitlab"), {"teamTools.splunk.config": "{not json", "teamTools.gitlab.config": "{not json"}),
        ("zosRead.auditKey.secretName must not be zosRead.secretName", {"zosRead.auditKey.secretName": "zos-read"}),
        (PIPE_SHARED, {"zosRead.pipeSecret.secretName": "zos-bridge"}),
        ("toolResearch.splunk.smf.smf30 must have exactly the keys index, sourcetype, ",
         {"toolResearch.splunk.smf": {"smf30": {key: value for key, value in SPLUNK_SMF30.items() if key != "abend"}}}),
        ("zosRead.ftp.transportMode=plain requires zosRead.ftp.plainAccepted=true", {"zosRead.ftp.plainAccepted": False}),
        (LONG_ANSWER, {"requestDeadlineSeconds": 300}),
        (DECIDES, {"zosRead.securityProductDecides": ["datasets"]}),
        ("zosRead.enabledTools names a JES tool but zosRead.jesJobnamePrefixes and zosRead.jesOwnerPrefixes are both empty",
         {"zosRead.enabledTools": ["dataset_read", "job_status"]}),  # the word opens its own kind only
    ],
    "z/OS reads off beside its tool": [
        ("toolResearch.tools names dataset_read, member_list, dataset_list, dataset_lines, job_status or jes_spool_read without zosRead.enabled=true",
         {"zosRead.enabled": False}),
        ("toolResearch.tools lists a tool without toolResearch.auditKey.secretName while zosRead.enabled=false", {"toolResearch.auditKey.secretName": ""}),
        ("goals.secretName needs zosRead.enabled and a connector with jobs.programs", {"goals.secretName": "rosetta-goals"}),
        (ENTRY_SHARED, {"toolResearch.pipeSecret.secretName": "zos-pipe"}),
        # Each gateway needs a caller of its own: the other one's tool is not one.
        (SPLUNK_MISSING + "teamTools.model.egress.cidrs. ", {"toolResearch.tools": ["dataset_read", "read_job_log"], "teamTools.model.egress.cidrs": []}),
        (WILD_ROLE, {"openwebui.oidc.adminRoles": "signed-in"}),
        (NO_PEM[0], {"openwebui.oidc.caBundle": SPLUNK_CA + "trailing junk\n"}),
        (OWN_KEY, {"teamTools.model.apiKeySecretKey": "context-llm-api-key"}),
        ("teamTools.splunk.config must be one JSON object", {"teamTools.splunk.config": "[]"}),
        (("ingest.generations.args renders the generations Job and is exclusive with ingest.enabled",
          "ingest.generations.args must start with list, dispose-snapshots, dispose-unpublished or dispose"),
         {"ingest.enabled": True, "ingest.corpusPVC": "pvc", "ingest.generations": {"args": ["--execute", "dispose"]}}),
    ],
    "z/OS reads off, and the audit Secret without its key": [
        ("toolResearch.auditKey.key must not be empty", {"zosRead.enabled": False, "toolResearch.auditKey.key": ""}),
    ],
    "the mode off beside its tools": [
        (("toolResearch.tools is set while toolResearch.enabled=false", "toolResearch.tools must be a subset of dataset_read, manuals_search,"),
         {"toolResearch.enabled": False, "toolResearch.tools": ["dataset_read", "no_such_tool"]}),
        (tuple(f"{missing}{part}.config, {part}.caBundle, teamTools.model.egress.cidrs, models.reasoning.baseUrl, models.reasoning.model. "
               for missing, part in ((SPLUNK_MISSING, "teamTools.splunk"), (GITLAB_MISSING, "teamTools.gitlab"))),
         {"teamTools.splunk.config": "", "teamTools.splunk.caBundle": "", "teamTools.gitlab.config": "", "teamTools.gitlab.caBundle": "",
          "teamTools.model.egress.cidrs": [], "models.reasoning.baseUrl": "", "models.reasoning.model": ""}),
        (WILD_ROLE, {"openwebui.oidc.adminRoles": "docs-admins,*"}),
        (NO_PEM[0], {"openwebui.oidc.caBundle": "not a certificate"}),
        (TOKEN_SHARED, {"zosRead.bridgeToken.secretName": "zos-read"}),
        (PIPE_SHARED, {"zosRead.pipeSecret.secretName": "zos-audit"}),
        (DECIDES, {"zosRead.securityProductDecides": ["datasets"], "zosRead.datasetAllowlist": [], "zosRead.libraryAllowlist": ["TEAM"]}),
        ("DEPARTMENT_KEY_GROUPS needs groupStatement.secretName",
         {"groupStatement.secretName": "", "tunables.agent.CALLER_MODEL_KEYS_ENABLED": True, "tunables.agent.DEPARTMENT_KEY_GROUPS": "A=a"}),
        ("ingest.generations.args must start with list, dispose-snapshots, dispose-unpublished or dispose",
         {"ingest.generations": {"args": ["purge", "--progress", "/work/inventory.jsonl"]}}),
    ],
    "the front end off": [
        ((*_each("{}.enabled=true requires openwebui.enabled=true", "teamTools.splunk", "teamTools.gitlab"),
          "zosRead.enabled=true with openwebui.enabled=false is accepted only with zosRead.dryRun=true"), {"openwebui.enabled": False}),
        ("zosRead.enabled=true refused without zosRead.pipeSecret.secretName", {"zosRead.pipeSecret.secretName": ""}),
        ("toolResearch.tools lists a tool without toolResearch.pipeSecret.secretName", {"toolResearch.pipeSecret.secretName": ""}),
        ("toolResearch.splunk.smf.smf30 must have exactly the keys index,", {"toolResearch.splunk.smf.smf30.dataset": "F8"}),
        (GITLAB_MISSING + "teamTools.model.egress.cidrs. ", {"toolResearch.tools": ["dataset_read", "splunk_search"], "teamTools.model.egress.cidrs": []}),
        (DECIDES, {"zosRead.securityProductDecides": ["jobs"], "zosRead.jesOwnerPrefixes": ["TEAM"]}),
    ],
    "the front end off, a dry run, Splunk off": [
        (PIPE_SHARED, {"openwebui.enabled": False, "zosRead.dryRun": True, "zosRead.pipeSecret.secretName": "zos-bridge"}),
        ("toolResearch.tools names splunk_search without teamTools.splunk.enabled=true", {"teamTools.splunk.enabled": False}),
        (OWN_KEY, {"gateway.apiKeySecretKey": "api-key", "teamTools.model.apiKeySecretKey": "api-key"}),
        (NOT_REGISTERED, {"toolResearch.tools": ["member_list", "splunk_search"]}),
        (ENTRY_SHARED, {"toolResearch.pipeSecret.secretName": "zos-read"}),
        (ONE_AUDIT_KEY, {"toolResearch.auditKey.key": "other-key"}),
    ],
    "GitLab off": [
        (f"{GITLAB_NAMED} without teamTools.gitlab.enabled=true", {"teamTools.gitlab.enabled": False}),
        (OWN_KEY, {"teamTools.model.apiKeySecretKey": "llm-api-key"}),
        ("zosRead.ftp.transportMode must be ftps or plain", {"zosRead.ftp.transportMode": ""}),
        (("toolResearch.tools names splunk_explore without splunk_search", "toolResearch.tools names splunk_explore without a catalogue"),
         {"toolResearch.tools": ["dataset_read", "read_job_log", "splunk_explore"]}),
        (ENTRY_SHARED, {"toolResearch.pipeSecret.secretName": "zos-bridge"}),
        ("zosRead.enabledTools names member_list but zosRead.libraryAllowlist is empty", {"zosRead.enabledTools": ["dataset_read", "member_list"]}),
        (("toolResearch.splunk.smf.smf30.job must be a field name: a letter, then up to 63 of", "toolResearch.splunk.smf.smf30.good_code must be text matching 0{1,8}",
          "toolResearch.splunk.smf.smf30.index must be listed in backend.allowed_indexes of teamTools.splunk.config"),
         {"toolResearch.splunk.smf.smf30.job": "1st", "toolResearch.splunk.smf.smf30.good_code": "0004", "toolResearch.splunk.smf.smf30.index": "idx_other"}),
        ("teamTools.splunk.config: auth.allowed_groups must name only groups of tunables.agent.SPLUNK_TOOL_GROUPS",
         {"teamTools.splunk.authMode": "oidc", "teamTools.splunk.config": _splunk_config("oidc"), "tunables.agent.SPLUNK_TOOL_GROUPS": "staff,docs-admins,docs-owners"}),
    ],
    "Splunk off": [
        ("teamTools.gitlab.config: auth.allowed_groups must name only groups of tunables.agent.GITLAB_TOOL_GROUPS",
         {"teamTools.splunk.enabled": False, "teamTools.gitlab.authMode": "oidc", "teamTools.gitlab.config": _gitlab_config("oidc"),
          "tunables.agent.GITLAB_TOOL_GROUPS": "staff,docs-admins,docs-owners"}),
        (ENTRY_SHARED, {"toolResearch.pipeSecret.secretName": "zos-audit", "toolResearch.auditKey.secretName": ""}),
    ],
}
# What only a null calls for: lint puts the chart's default back, so these are renders.
TAKEN_AWAY = [
    (lambda: _owui_values(), ("openwebui.oidc.emailClaim", "openwebui.oidc.usernameClaim", "openwebui.oidc.scopes"), "Open WebUI settings must not be empty or null: "),
    (lambda: _owui_values(), ("openwebui.retentionDays",), "openwebui.retentionDays is required when openwebui.enabled=true"),
    *[(lambda build=build: build("oidc"), (f"teamTools.{own}.{own}Egress.port", f"teamTools.{own}.idpEgress.port", "teamTools.model.egress.port",
                                           "teamTools.model.apiKeySecretKey"), "Team-tool settings must not be empty or null: ")
      for build, own in ((_splunk_values, "splunk"), (_gitlab_values, "gitlab"))],
    *[(_zos_values, (path,), "zosRead.ftp.port and zosRead.ftp.encoding must not be empty or null") for path in ("zosRead.ftp.port", "zosRead.ftp.encoding")],
]
# Guards that no values reach, because the schema refuses first (above). tests/test_systems_file.py holds the connectors
# and tests/test_cross_process_contracts.py the limits that agent and bridge share.
GUARDS_ELSEWHERE = (
    "images.%s.", "qdrantRelease is required", "feedback.secretName is required", "teamTools.splunk.authMode must be", "teamTools.gitlab.authMode must be",
    "zosRead.enabledTools must be a subset", "ingest.authorizeFromCatalog requires", "ingest.corpusPVC is required", "zosRead.connectors",
    "zosRead.enabled=true refused: zosRead.ftp.maxBytes", "zosRead.enabled=true refused: ZOWE_MCP_MAX_BYTES",
    "zosRead.enabled=true refused: MCP_FTP_SPOOL_STREAM_MAX_S", *(start for _, _, start in TAKEN_AWAY))
SYNTHETIC = (
    "zos-", "rag-tools-", "splunk-gw", "gitlab-gw", "site-ca", "idx_other", "st:a", "1st", "F8", "zq-", "docs-admins", "staff", "TEAM",
    "team-example", "gitlab_search", "no_such_tool", "other-key", "OTHER_ENV", "SYS1", ".example", "192.0.2", "26843545", SECRET_KEY_BODY,
    "PRIVATE KEY", "junk", "%%%", "not json", "not a certificate", "app_test")


# What each source cannot do without: how the refusal of a deployment that lacks only this begins, and what is taken away for it. Each line is
# a round. It takes one input from each source, and never two that stand near each other.
def _alone(missing: str, *names: str) -> list[tuple[str, ...]]:
    return [(f"{missing}{name}. ", *name.split(", ")) for name in names]


OF_BOTH_GATEWAYS = "teamTools.model.egress.cidrs", "gateway.apiKeySecretName", "models.reasoning.baseUrl, models.reasoning.model"  # the schema wants both or none
ALONE = [list(filter(None, inputs)) for inputs in itertools.zip_longest(
    _alone(OWUI_MISSING, *OWUI_FAIL_CLOSED_KEYS),
    [*_alone(SPLUNK_MISSING, *_each("teamTools.splunk.{}", "secretName", "config", "caBundle", "splunkEgress.cidrs", "idpEgress.cidrs")),
     ("toolResearch.tools names splunk_search without toolResearch.splunk.secretName", "toolResearch.splunk.secretName"),
     *_alone(SPLUNK_MISSING, *OF_BOTH_GATEWAYS)],
    # One place behind Splunk's list: in step, a check of GitLab's input that asks for Splunk's would find that one missing too.
    [(f"{GITLAB_NAMED} without toolResearch.gitlab.secretName", "toolResearch.gitlab.secretName"),
     *_alone(GITLAB_MISSING, *_each("teamTools.gitlab.{}", "secretName", "config", "caBundle", "gitlabEgress.cidrs", "idpEgress.cidrs"), *OF_BOTH_GATEWAYS)],
    [*_alone(ZOS_MISSING, *_each("zosRead.{}", "secretName", "datasetAllowlist", "ftp.host", "ftp.hostIp", "ftp.caBundle")),
     *((f"{ZOS_MISSING}zosRead.ftp.passivePorts. ", f"zosRead.ftp.passivePorts.{end}") for end in ("first", "last")),
     *((f"zosRead.enabled=true refused without {key}", key) for key in _each("zosRead.{}.secretName", "auditKey", "bridgeToken", "pipeSecret")),
     ("toolResearch.tools lists a tool without toolResearch.pipeSecret.secretName", "toolResearch.pipeSecret.secretName"),
     ("zosRead.auditKey.key must not be empty", "zosRead.auditKey.key")])]


def test_a_deployment_that_lacks_one_required_input_is_refused_for_this_one():
    """The table above takes many away at once, and there a check that asks for its neighbour still refuses."""
    for lacking in ALONE:
        values = _everything()
        for path, value in {"teamTools.splunk.authMode": "oidc", "teamTools.gitlab.authMode": "oidc", "zosRead.ftp.transportMode": "ftps",
                            "zosRead.ftp.caBundle": SPLUNK_CA}.items():
            set_path(values, path, value)
        for key in itertools.chain(*(keys for _, *keys in lacking)):
            set_path(values, key, 0 if ".passivePorts." in key else [] if key.endswith(("cidrs", "Allowlist")) else "")
            if key == "teamTools.model.egress.cidrs":
                set_path(values, "toolResearch.tools", ["dataset_read"])  # a gateway that the agent calls needs none
        messages = refusals(values)
        assert [start for start, *_ in lacking if not any(message.startswith(start) for message in messages)] == [], sorted(messages)


def test_the_agents_own_secret_for_a_gateway_is_none_of_the_other_secrets():
    """Each other Secret alone: a name that falls out of one of the two lists is seen only then."""
    secrets = {"toolResearch.pipeSecret": "rag-tools-pipe", "toolResearch.auditKey": "rag-tools-audit", "zosRead": "zos-read",
               "zosRead.bridgeToken": "zos-bridge", "zosRead.pipeSecret": "zos-pipe", "zosRead.auditKey": "zos-audit"}
    # Never the same name for both in one round: GitLab's list holds Splunk's secret too.
    others = {"splunk": ["splunk-gw", *secrets.values()], "gitlab": [*secrets.values(), "gitlab-gw", "rag-tools-splunk"]}
    for taken in itertools.zip_longest(*others.values()):
        values = _everything()
        for part, name in {"teamTools.splunk": "splunk-gw", "teamTools.gitlab": "gitlab-gw", **secrets}.items():
            set_path(values, f"{part}.secretName", name)
        for gateway, name in zip(others, taken, strict=True):
            set_path(values, f"toolResearch.{gateway}.secretName", name or f"rag-tools-{gateway}")
        wanted = {f"toolResearch.{gateway}.secretName must differ from " for gateway, name in zip(others, taken, strict=True) if name}
        messages = refusals(values)
        assert {start for start in wanted if any(message.startswith(start) for message in messages)} == wanted, taken


def test_the_team_model_key_is_none_of_the_keys_of_others():
    """Each gateway holds this list itself and refuses in the same words, so each is asked without the other."""
    for other, key in itertools.product(("splunk", "gitlab"), ("api-key", "llm-api-key", "embed-api-key", "rerank-api-key", "context-llm-api-key")):
        values = _everything()
        for path, value in {f"teamTools.{other}.enabled": False, "gateway.apiKeySecretKey": "api-key", "teamTools.model.apiKeySecretKey": key}.items():
            set_path(values, path, value)
        assert OWN_KEY in refusals(values), (other, key)


def test_the_templates_name_every_refusal_and_show_no_value(tmp_path):
    """Every guard of the templates is asked for by a row, so a new one needs its row here."""
    assert refusals(_everything()) == set()
    seen = set()
    for state, rows in REFUSED.items():
        values, wanted = _everything(), []
        for starts, wrong in rows:
            wanted += [starts] if isinstance(starts, str) else starts
            for path, value in wrong.items():
                set_path(values, path, value)
        messages = refusals(values)
        assert [start for start in wanted if not any(message.startswith(start) for message in messages)] == [], state
        seen |= messages
    chart = tmp_path / "rosetta"
    shutil.copytree(CHART, chart)
    pipe = chart / "files" / "openwebui" / "docs_pipe.py"
    pipe.write_text(OWUI_PIPE, encoding="utf-8")
    untagged = refusals(_everything(), chart)
    assert [message[:69] for message in untagged] == ["zosRead.enabled=true refused: the docs Pipe this chart ships has no z/OS audit tag"[:69]]
    pipe.unlink()
    missing = refusals(_everything(), chart)
    assert any(message.startswith("openwebui.enabled=true needs the repository-owned docs Pipe") for message in missing)
    seen |= untagged | missing
    assert [word for word in SYNTHETIC if any(word in message for message in seen)] == []
    templates = "".join(path.read_text(encoding="utf-8") for path in (CHART / "templates").iterdir() if path.is_file())
    guards = {json.loads(text) for text in re.findall(r'\b(?:fail|required) (?:\(printf )?("(?:[^"\\]|\\.)*")', templates)}
    patterns = {guard: re.escape(guard).replace("%s", ".*") for guard in guards if not guard.startswith(GUARDS_ELSEWHERE)}
    assert len(patterns) > 80 and [guard for guard, pattern in patterns.items() if not any(re.fullmatch(pattern, message) for message in seen)] == []


# What the chart ships empty, because only a site can know it: a refusal of a missing value holds only while the default stays so.
SHIPPED_EMPTY = {
    "models": "reasoning.baseUrl reasoning.model rerank.baseUrl",
    "gateway": "apiKeySecretName apiKeySecretKey caConfigMapName",
    "tracing": "endpoint deploymentEnvironment serviceName",
    "openobserve": "runAsId",
    "metrics": "collector.enabled serviceMonitor.enabled",
    "route": "destinationCA",
    "networkPolicy": "allowedNamespaces",
    "feedback": "secretName",
    "siteEval": "arms",
    "openwebui": "secretName host ratings oidc.providerUrl oidc.clientId oidc.allowedRoles oidc.adminRoles oidc.caBundle idpEgress.cidrs",
    "teamTools": "model.egress.cidrs splunk.secretName splunk.config splunk.caBundle splunk.splunkEgress.cidrs splunk.idpEgress.cidrs "
                 "gitlab.secretName gitlab.config gitlab.caBundle gitlab.gitlabEgress.cidrs gitlab.idpEgress.cidrs",
    "zosRead": "secretName bridgeToken.secretName pipeSecret.secretName auditKey.secretName securityProductDecides datasetAllowlist libraryAllowlist "
               "jesJobnamePrefixes jesOwnerPrefixes spoolDds ftp.host ftp.hostIp ftp.transportMode ftp.caBundle ftp.datasetForm ftp.memberForm connectors "
               "defaultSystem nodeNames",
    "toolResearch": "tools pipeSecret.secretName auditKey.secretName splunk.secretName splunk.smf gitlab.secretName",
    "groupStatement": "secretName",
    "goals": "secretName model",
    "ingest": "corpusPVC peerUrls retireDocs generations.args contextLlmBaseUrl contextLlmModel",
    "pullSecret": "name",
}


# What a site that says nothing gets: a protection that is on, a part that is off until it is set up, the ports of a sign-in
# service, a model or a source, where another number stops every call at the network policy.
SHIPPED = {
    "networkPolicy.enabled": True, "tracing.enabled": True, "metrics.enabled": False, "models.rerank.enabled": False,
    "ingest.contextualEnabled": False, "openobserve.credentialsSecretName": "openobserve-credentials",
    "teamTools.splunk.splunkEgress.port": 8089, **dict.fromkeys((
        "openwebui.idpEgress.port", "teamTools.model.egress.port", "teamTools.splunk.idpEgress.port",
        "teamTools.gitlab.gitlabEgress.port", "teamTools.gitlab.idpEgress.port"), 443),
}


def test_the_chart_ships_empty_what_only_a_site_can_know():
    def empty(node, *path):
        if isinstance(node, dict) and node:
            return {name for key, held in node.items() for name in empty(held, *path, key)}
        return {".".join(path)} if node in ("", [], {}, None) else set()

    shipped = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    assert empty(shipped) == {f"{part}.{name}" for part, names in SHIPPED_EMPTY.items() for name in names.split()}
    assert {path: functools.reduce(dict.get, path.split("."), shipped) for path in SHIPPED} == SHIPPED


@pytest.mark.parametrize(("build", "gone", "start"), TAKEN_AWAY, ids=[gone[0] for _, gone, _ in TAKEN_AWAY])
def test_a_null_that_takes_a_default_away_stops_the_render(build, gone, start):
    """A null port would open an egress rule to every TCP port. A list in the message names each key, in order."""
    values = merge_values(base_values(), build())
    for path in gone:
        set_path(values, path, None)
    done = _helm_template_with_values(values)
    assert (done.returncode, done.stdout) == (1, "")
    assert (start + ", ".join(gone) + " (" if start.endswith(": ") else start) in done.stderr
