"""Real Helm rendering with independent synthetic operator values."""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent

CHART = REPO / "charts" / "rosetta"

IMAGE_SHA = "a" * 40

FAKE_CA = "-----BEGIN CERTIFICATE-----\nFAKE-CA-BUNDLE\n-----END CERTIFICATE-----"

BASE_ENV = {
    "INTERNAL_REGISTRY": "reg.internal",
    "STORAGE_CLASS": "standard",
    "EMBED_MODEL": "embed-model",
    "DENSE_DIM": "768",
    "EMBED_MODEL_REVISION": "rev-1",
    "EMBED_BASE_URL": "http://vllm:8000/v1",
}

def parsed(rendered: str) -> dict[tuple[str, str], dict]:
    """The rendered objects by kind and name, read with libyaml: a render is long text."""
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in yaml.load_all(rendered, Loader=yaml.CSafeLoader) if doc}

def run(cmd, cwd, env=None):
    return subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, env=env, check=False)

def helm(*args: str | Path, values: dict | None = None) -> subprocess.CompletedProcess[str]:
    """The pinned helm, which reads the values from its input ("-f -"). Without Go's garbage collector so short a
    process takes a third less CPU."""
    return subprocess.run(["helm", *map(str, args), *(() if values is None else ("-f", "-"))],
                          input=None if values is None else json.dumps(values), capture_output=True, text=True,
                          cwd=REPO, env={**os.environ, "GOGC": "off"}, check=False)

def merge_values(dst: dict, src: dict) -> dict:
    """Recursive merge of synthetic values (`src` wins on scalars)."""
    for key, value in src.items():
        if isinstance(value, dict) and isinstance(dst.get(key), dict):
            merge_values(dst[key], value)
        else:
            dst[key] = value
    return dst

def set_path(values: dict, path: str, value) -> dict:
    """Assign a dotted path in a values mapping, creating parents as needed; a number is a place in a list."""
    *parents, leaf = path.split(".")
    node = values
    for part in parents:
        node = node[int(part)] if isinstance(node, list) else node.setdefault(part, {})
    node[leaf] = value
    return values

def base_values() -> dict:
    """Independent synthetic operator mapping (not computed from the chart)."""
    return {
        "replicaCount": 3,
        "images": {
            "agent": {
                "repository": f"{BASE_ENV['INTERNAL_REGISTRY']}/rosetta-agent",
                "tag": IMAGE_SHA,
                "pullPolicy": "IfNotPresent",
            },
            "ingest": {
                "repository": f"{BASE_ENV['INTERNAL_REGISTRY']}/rosetta-ingest",
                "tag": IMAGE_SHA,
                "pullPolicy": "IfNotPresent",
            },
            "openobserve": {
                "repository": f"{BASE_ENV['INTERNAL_REGISTRY']}/openobserve/openobserve",
                "tag": "v1.2.0",
                "pullPolicy": "IfNotPresent",
            },
            "otelcol": {
                "repository": f"{BASE_ENV['INTERNAL_REGISTRY']}/otel/opentelemetry-collector-contrib",
                "tag": "0.160.0",
                "pullPolicy": "IfNotPresent",
            },
        },
        "qdrantRelease": "qdrant",
        "models": {
            "embedding": {
                "baseUrl": BASE_ENV["EMBED_BASE_URL"],
                "model": BASE_ENV["EMBED_MODEL"],
                "revision": BASE_ENV["EMBED_MODEL_REVISION"],
                "dimension": int(BASE_ENV["DENSE_DIM"]),
            },
            "reasoning": {"baseUrl": "", "model": ""},
            "rerank": {
                "enabled": False,
                "baseUrl": "",
                "model": "BAAI/bge-reranker-v2-m3",
                "endpointOrder": "score_first",
            },
        },
        "gateway": {"apiKeySecretName": "", "caConfigMapName": ""},
        "tracing": {
            "enabled": True,
            "endpoint": "",
            "deploymentEnvironment": "",
            "serviceName": "",
        },
        "openobserve": {"credentialsSecretName": "openobserve-credentials"},
        "metrics": {"enabled": False},
        # Open WebUI is default-on and fails closed without site inputs; front-end
        # tests override this opt-out with their own.
        "openwebui": {"enabled": False},
        "networkPolicy": {"enabled": True, "allowedNamespaces": []},
        "route": {"timeoutSeconds": 300, "destinationCA": ""},
        "storage": {"className": BASE_ENV["STORAGE_CLASS"]},
        "ingest": {
            "enabled": False,
            "corpusPVC": "",
            "workers": 4,
            "reingest": False,
            "retireDocs": [],
            "contextualEnabled": False,
            "contextLlmBaseUrl": "",
            "contextLlmModel": "",
            "collectionPolicy": {
                "shardNumber": 6,
                "replicationFactor": 3,
                "writeConsistencyFactor": 2,
            },
            "resources": {
                "requests": {"cpu": "4", "memory": "8Gi"},
                "limits": {"cpu": "16", "memory": "32Gi"},
            },
        },
        "pullSecret": {"name": ""},
        "resources": {
            "agent": {
                "requests": {"cpu": "250m", "memory": "512Mi"},
                "limits": {"cpu": "2", "memory": "2Gi"},
            }
        },
    }

def run_new_template(extra_values: dict, namespace: str = "ns", *, job_only: bool = False,
                     chart: Path = CHART) -> dict:
    """Render the new chart (or a test copy of it) with synthetic values; return parsed docs."""
    values = base_values()
    if job_only:
        values["ingest"]["enabled"] = True
    ns = namespace
    extras = dict(extra_values)
    if "_namespace" in extras:
        ns = extras.pop("_namespace")

    merge_values(values, extras)
    r = _helm_template_with_values(values, ns, job_only=job_only, chart=chart)
    assert r.returncode == 0, f"helm template failed: {r.stderr}"
    if not job_only:
        # fail_on_placeholders' form; Open WebUI ConfigMap Python dunders are not placeholders.
        assert not re.search(r"__[A-Z][A-Z0-9_]*__", r.stdout), "placeholder leaked through chart render"
    docs = parsed(r.stdout)
    assert not job_only or list(docs) == [("Job", "ingest")], r.stdout[:500]
    return docs

def run_new_job_only(extra_values: dict, namespace: str = "ns") -> dict:
    """Render only the ingest Job template (the explicit-operation path)."""
    return run_new_template(extra_values, namespace, job_only=True)

def env_map(deployment: dict, container: str = "agent") -> dict:
    containers = deployment["spec"]["template"]["spec"]["containers"]
    c = next(x for x in containers if x["name"] == container)
    names = [e["name"] for e in c.get("env", [])]
    # Kubernetes keeps the last same-named entry, so a duplicate silently overrides a pin.
    duplicates = sorted({n for n in names if names.count(n) > 1})
    assert not duplicates, f"duplicate env names in {container}: {duplicates}"
    return {e["name"]: e for e in c.get("env", [])}

def container_map(deployment: dict) -> dict:
    containers = deployment["spec"]["template"]["spec"]["containers"]
    return {c["name"]: c for c in containers}

def ingest_env_map(job: dict) -> dict:
    c = next(x for x in job["spec"]["template"]["spec"]["containers"] if x["name"] == "ingest")
    return {e["name"]: e for e in c.get("env", [])}

def _helm_template_with_values(values: dict, namespace: str = "ns", *, job_only: bool = False,
                               chart: Path = CHART):
    return helm("template", "test", chart, "--namespace", namespace,
                *(("--show-only", "templates/ingest-job.yaml") if job_only else ()), values=values)

def refusals(values: dict, chart: Path = CHART, *flags: str) -> set[str]:
    """Every message with which the chart's templates refuse these values. A render stops at the first one; lint goes
    on and logs each, once for every place that asks. The schema speaks before them, and then alone."""
    done = helm("lint", chart, "--namespace", "ns", *flags, values=values)
    assert "values.yaml" not in done.stdout, done.stdout
    return {json.loads(text) for text in re.findall(r'message=("(?:[^"\\]|\\.)*")', done.stderr)}
