"""scripts/airgap/prove.sh: one read-only command says whether the applied release is serving.

Hermetic: a real git checkout and a real signed MANIFEST in a temporary tree, a registry, a
client and a Helm stand-in. The client runs the real pod-side listing program (it arrives on
stdin) over a stand-in for each pod's /app, started as the container starts (working directory,
PYTHONPATH), and the real smoke.sh runs unchanged. The workload listing and Helm's record are
written by hand here: the live objects carry the fields an API server adds.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from scripts.airgap import check_agent_rollout, code_tree

from tests.helpers_airgap import (
    REPO,
    UI_ENABLED_RETIRED_LINE,
    connected_checkout,
    copy_gap_tools,
    make_bin_tree,
    release_anchor,
    release_identity,
    retired_keys_listed,
    run_sh,
    sha256_bytes,
    system_path,
    write_signed_manifest,
    write_stub,
)
from tests.test_airgap_generations_sh import in_turn, keep_python_answers

GIT_ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    "GIT_AUTHOR_NAME": "Prove Tester", "GIT_AUTHOR_EMAIL": "prove@example.invalid",
    "GIT_COMMITTER_NAME": "Prove Tester", "GIT_COMMITTER_EMAIL": "prove@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.environ["GIT_CONFIG_SYSTEM"],
    # One release commit for every test, so that what the programs say of it is asked once.
    "GIT_AUTHOR_DATE": "2026-01-02T03:04:05Z", "GIT_COMMITTER_DATE": "2026-01-02T03:04:05Z",
}
# The release commit: what git tracks. scripts/ci is excluded from the image by .dockerignore.
TRACKED: dict[str, tuple[int, bytes]] = {
    ".dockerignore": (0o644, b"**/__pycache__\nscripts/ci\n"),
    "src/pkg/__init__.py": (0o644, b""),
    "src/pkg/mod.py": (0o644, b"X = 1\n"),
    "scripts/run.sh": (0o755, b"#!/bin/sh\ntrue\n"),
    "scripts/more/last.py": (0o644, b"Y = 1\n"),
    "scripts/ci/lane.sh": (0o755, b"#!/bin/sh\necho ci\n"),
}
# What the image of that commit holds under /app, written by hand: (mode, bytes), None = directory.
SERVED: dict[str, tuple[int, bytes] | None] = {
    "app": None,
    "app/src": None,
    "app/src/pkg": None,
    "app/src/pkg/__init__.py": (0o644, b""),
    "app/src/pkg/mod.py": (0o644, b"X = 1\n"),
    "app/scripts": None,
    "app/scripts/run.sh": (0o755, b"#!/bin/sh\ntrue\n"),
    "app/scripts/more": None,
    "app/scripts/more/last.py": (0o644, b"Y = 1\n"),
}
SERVED_FILES = 4
REGISTRY = "reg.internal"
REFS = {
    "qdrant": f"{REGISTRY}/qdrant/qdrant:v1.19.2-unprivileged",
    "agent": f"{REGISTRY}/rosetta-agent:{{sha}}",
    "ingest": f"{REGISTRY}/rosetta-ingest:{{sha}}",
    "openobserve": f"{REGISTRY}/openobserve/openobserve:v1.2.0",
    "openwebui": f"{REGISTRY}/rosetta-openwebui:v0.13.4-slim",
    "openwebui_proxy": f"{REGISTRY}/nginxinc/nginx-unprivileged:1.30.6-alpine",
    "decompiler": f"{REGISTRY}/rosetta-decompiler:src-e3b0c44298fc1c14",  # of no sources: the checkout here has none
}
AGENT_IMAGE = f"{REGISTRY}/rosetta-agent:tag"
# role -> (kind, workload name, container, image role)
WORKLOADS = {
    "qdrant": ("StatefulSet", "qdrant", "qdrant", "qdrant"),
    "agent": ("Deployment", "rag-agent", "agent", "agent"),
    "openobserve": ("Deployment", "openobserve", "openobserve", "openobserve"),
    "feedback": ("StatefulSet", "rag-feedback", "feedback", "agent"),
    "splunk_gateway": ("Deployment", "rag-splunk-gateway", "gateway", "agent"),
    "gitlab_gateway": ("Deployment", "rag-gitlab-gateway", "gateway", "agent"),
    "zos_bridge": ("Deployment", "rag-mcp-ftp", "bridge", "agent"),
    "zos_bridge.test": ("Deployment", "rag-mcp-ftp-test", "bridge", "agent"),
    "goals": ("Deployment", "rag-goals", "goals", "agent"),
    "site_tools": ("Deployment", "rag-site-tools", "runner", "agent"),
    "decompiler": ("Deployment", "rag-decompiler", "decompiler", "decompiler"),
    "openwebui": ("Deployment", "rag-openwebui", "openwebui", "openwebui"),
}
REVISION = "deployment.kubernetes.io/revision"
# What Helm recorded for the release: the agent Deployment as the chart renders it, beside another
# object. {image} is the agent image reference.
RECORDED = """\
---
# Source: rosetta/templates/agent-service.yaml
apiVersion: v1
kind: Service
metadata:
  name: rag-agent
---
# Source: rosetta/templates/agent-deployment.yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: rag-agent
spec:
  replicas: 1
  selector:
    matchLabels:
      app: rag-agent
  template:
    metadata:
      labels:
        app: rag-agent
    spec:
      automountServiceAccountToken: false
      imagePullSecrets: []
      containers:
        - name: agent
          image: {image}
          env:
            - name: QDRANT_URL
              value: "http://qdrant:6333"
            - name: QDRANT_API_KEY
              valueFrom:
                secretKeyRef:
                  key: read-only-api-key
                  name: qdrant-keys
            - name: EMBED_MODEL_REVISION
              value: ""
            - name: EMBED_MODEL
              value: "embed"
            - name: POD_NAMESPACE
              valueFrom:
                fieldRef:
                  fieldPath: metadata.namespace
          volumeMounts:
            - name: tmp
              mountPath: /tmp
            - name: gateway-ca
              mountPath: /etc/gateway-ca
              readOnly: true
      volumes:
        - name: tmp
          emptyDir: {{}}
        - name: gateway-ca
          configMap:
            name: gateway-ca
            items:
              - key: ca-bundle.crt
                path: ca-bundle.crt
        - name: token
          projected:
            sources:
              - serviceAccountToken:
                  path: token
              - downwardAPI:
                  items:
                    - path: namespace
                      fieldRef:
                        fieldPath: metadata.namespace
        - name: keys
          secret:
            secretName: agent-keys
"""


def live_pod_spec(image: str) -> dict:
    """The pod template an API server returns for RECORDED: the same settings, the empty ones
    dropped and its own defaults added."""
    return {
        "automountServiceAccountToken": False,
        "dnsPolicy": "ClusterFirst", "restartPolicy": "Always", "schedulerName": "default-scheduler",
        "securityContext": {}, "terminationGracePeriodSeconds": 30,
        "containers": [{
            "name": "agent", "image": image, "imagePullPolicy": "IfNotPresent", "resources": {},
            "terminationMessagePath": "/dev/termination-log", "terminationMessagePolicy": "File",
            "env": [
                {"name": "QDRANT_URL", "value": "http://qdrant:6333"},
                {"name": "QDRANT_API_KEY", "valueFrom": {"secretKeyRef": {"key": "read-only-api-key", "name": "qdrant-keys"}}},
                {"name": "EMBED_MODEL_REVISION"},
                {"name": "EMBED_MODEL", "value": "embed"},
                {"name": "POD_NAMESPACE", "valueFrom": {"fieldRef": {"apiVersion": "v1", "fieldPath": "metadata.namespace"}}},
            ],
            "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"},
                             {"name": "gateway-ca", "mountPath": "/etc/gateway-ca", "readOnly": True}],
        }],
        "volumes": [
            {"name": "tmp", "emptyDir": {}},
            {"name": "gateway-ca", "configMap": {"name": "gateway-ca", "defaultMode": 420,
                                                 "items": [{"key": "ca-bundle.crt", "path": "ca-bundle.crt"}]}},
            {"name": "token", "projected": {"defaultMode": 420, "sources": [
                {"serviceAccountToken": {"path": "token", "expirationSeconds": 3600}},
                {"downwardAPI": {"items": [{"path": "namespace", "fieldRef": {
                    "apiVersion": "v1", "fieldPath": "metadata.namespace"}}]}}]}},
            {"name": "keys", "secret": {"secretName": "agent-keys", "defaultMode": 420}},
        ],
    }


NOT_CHECKED = (
    "receipt: not checked: that Helm's record is this checkout's render of airgap.env; pod template fields other "
    "than image, command, args, working directory, variables, mounts and volumes; the content of the Secrets and "
    "ConfigMaps the template names; changes made to a pod at admission; the interpreter and installed packages "
    "(image id only); the pods of every other workload beyond image id and Ready")
LEFT_TO_A_PERSON = ("receipt: left to a person: unexpected workloads, the Open WebUI pod identity, sign-in, a saved chat, "
                    "a rating, the eval session")

# What the operator file sets to run each workload that is not always there.
ENABLED = {
    "openobserve": {"OTEL_EXPORTER_OTLP_ENDPOINT": "", "TRACE_QUERY_USER": "ops@example.invalid", "TRACE_QUERY_PASSWORD": "stub-secret"},
    "feedback": {"FEEDBACK_ENABLED": "true", "FEEDBACK_SECRET": "feedback"},
    "splunk_gateway": {"SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_SECRET": "splunk-gw"},
    "gitlab_gateway": {"GITLAB_GATEWAY_ENABLED": "true", "GITLAB_GATEWAY_SECRET": "gitlab-gw"},
    "zos_bridge": {"ZOS_READ_ENABLED": "true", "ZOS_READ_SECRET": "zos", "ZOS_READ_AUDIT_SECRET": "zos-audit",
                   "ZOS_BRIDGE_TOKEN_SECRET": "zos-bridge", "ZOS_READ_PIPE_SECRET": "zos-pipe"},
    "openwebui": {"OPENWEBUI_ENABLED": "true", "OPENWEBUI_SECRET": "owui"},
}

STUB_KC = r"""#!/bin/sh
printf '%s\n' "$*" >> "$KC_LOG"
case "$*" in
  *'get deployments,statefulsets,replicasets,pods -o json'*)
    # The listing read again after the smoke is "$PODS_FILE.after" when a test wrote one.
    if [ -f "$PODS_FILE.read" ] && [ -f "$PODS_FILE.after" ]; then cat "$PODS_FILE.after"; else cat "$PODS_FILE"; fi
    : > "$PODS_FILE.read" ;;
  *'exec -i pod/'*' -c agent -- python3 -I - list')
    all=$*; pod=${all#*exec -i pod/}
    pod=${pod%% *}
    root=$POD_ROOT
    [ ! -d "$POD_ROOT-$pod" ] || root="$POD_ROOT-$pod"
    # As the container starts a process: in the image's working directory, with its PYTHONPATH.
    cd "$root/${POD_CWD:-app}" || exit 1
    export PYTHONPATH="${POD_PYTHONPATH-/app/src}"
    case "${LIST_MODE:-}" in
      cut) python3 -I - list "$root" | sed -n '1,3p' ;;
      *) exec python3 -I - list "$root" ;;
    esac ;;
  *'exec pod/'*' -c agent -- python3 /app/scripts/probe_gateway.py --max-tokens '*)
    [ -z "${PROBE_HOLD:-}" ] || { : > "$PROBE_HOLD"; while [ -e "$PROBE_HOLD" ]; do sleep 0.05; done; }
    [ "${PROBE_FAIL:-}" != 1 ] || { echo 'GATEWAY PROBE FAILED'; exit 1; }
    echo 'GATEWAY PROBE PASSED' ;;
  *'exec -i deploy/rag-openwebui -c openwebui -- python3 -I -')
    # The program itself runs in the pinned image (tests/openwebui_image_contracts.py).
    grep -q OPENID_PROVIDER_URL && [ "${SIGNIN_FAIL:-}" != 1 ] || exit 1 ;;
  *'exec -i pod/'*' -c agent -- python3 -')
    # The program itself is asked in tests/test_chat_api.py, against the agent.
    all=$*; pod=${all#*exec -i pod/}
    grep -q live_tools && [ "${NO_LIVE_TOOLS:-}" != "${pod%% *}" ] || { echo 'nobody gets a live tool' >&2; exit 1; } ;;
  *'get secret openobserve-credentials '*)
    printf 'dGVzdA==' ;;
  *trace_arrival*)
    cat > /dev/null ;;
  *)
    content=$(cat)
    case "$content" in
      *healthz*) exit "${HEALTH_EXIT:-0}" ;;
      *v1/search*) exit "${SEARCH_EXIT:-0}" ;;
    esac ;;
esac
exit 0
"""

STUB_HELM = r"""#!/bin/sh
printf '%s\n' "$*" >> "$HELM_LOG"
case "$1 $2" in
  'get metadata') cat "$HELM_DIR/metadata.json" ;;
  'get manifest') cat "$HELM_DIR/manifest.yaml" ;;
  *) echo "the stand-in Helm only reads" >&2; exit 2 ;;
esac
"""

STUB_SKOPEO = r"""#!/bin/sh
printf '%s\n' "$*" >> "$SKOPEO_LOG"
[ "$1" = inspect ] || exit 0
for a in "$@"; do case "$a" in docker://*) ref="${a#docker://}" ;; esac; done
f="$SKOPEO_REGISTRY/$(printf '%s' "$ref" | tr '/:@' '___').raw"
[ -f "$f" ] || { echo "manifest unknown" >&2; exit 1; }
cat "$f"
"""


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], env=GIT_ENV, capture_output=True,
                          check=True).stdout.decode().strip()


def _digest(text: str) -> str:
    return "sha256:" + sha256_bytes(text.encode())


def _registry_manifest(role: str, config: str | None = None) -> bytes:
    body = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
        "config": {"digest": config or _digest(f"config-{role}"), "size": 7},
        "layers": [{"digest": _digest(f"layer-{role}"), "size": 9}],
    }
    return json.dumps(body, separators=(",", ":")).encode() + b"\n"


DIGESTS = {role: "sha256:" + sha256_bytes(_registry_manifest(role)) for role in REFS}


def pod(role: str, index: int = 0, *, owner: str | None = None, digest: str | None = None, ready: bool = True,
        leaving: bool = False) -> dict:
    """One pod of role's workload: of its current ReplicaSet (or the workload itself), Running
    and Ready on the verified image unless said otherwise."""
    kind, name, container, image = WORKLOADS[role]
    repo = REFS[image].rsplit(":", 1)[0]
    owner_kind, owner_uid = ("ReplicaSet", owner or f"{role}-rs") if kind == "Deployment" else (kind, f"{role}-workload")
    pod_name = f"{role.replace('_', '-')}-{index}" if owner is None else f"{owner}-{index}"
    return {
        "kind": "Pod",
        "metadata": {"name": pod_name, "namespace": "ns", "uid": f"{pod_name}-uid",
                     "labels": {"app": name, "controller-revision-hash": "current"},
                     "ownerReferences": [{"kind": owner_kind, "uid": owner_uid, "controller": True}],
                     **({"deletionTimestamp": "2026-12-08T10:00:00Z"} if leaving else {})},
        "spec": {"containers": [{"name": container, "image": f"{repo}:tag"}]},
        "status": {"phase": "Running",
                   "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                   "containerStatuses": [{"name": container, "ready": ready, "imageID": f"{repo}@{digest or DIGESTS[image]}"}]},
    }


def replicaset(role: str, uid: str, revision: str) -> dict:
    return {"kind": "ReplicaSet", "metadata": {
        "name": uid, "namespace": "ns", "uid": uid, "annotations": {REVISION: revision},
        "ownerReferences": [{"kind": "Deployment", "uid": f"{role}-workload", "controller": True}]}}


def rollout(*roles: str, replicas: int = 1, **running: str | None) -> list[dict]:
    """A completed rollout of qdrant, the agent and roles, as the client lists it: every workload with
    replicas pods, Ready on the verified image. running[role] replaces the digest its pods report
    (None: the workload has no pod)."""
    items: list[dict] = []
    for role in ("qdrant", "agent", *roles):
        kind, name, container, image = WORKLOADS[role]
        spec = live_pod_spec(AGENT_IMAGE) if role == "agent" else {
            "containers": [{"name": container, "image": REFS[image].rsplit(":", 1)[0] + ":tag"}]}
        items.append({
            "kind": kind,
            "metadata": {"name": name, "namespace": "ns", "uid": f"{role}-workload", "generation": 3,
                         "annotations": {REVISION: "2"}},
            "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": name}}, "template": {"spec": spec}},
            "status": {"updateRevision": "current", "observedGeneration": 3, "replicas": replicas,
                       "updatedReplicas": replicas, "readyReplicas": replicas},
        })
        if kind == "Deployment":
            items.append(replicaset(role, f"{role}-rs", "2"))
        if role in running and running[role] is None:
            continue
        items += [pod(role, index, digest=running.get(role)) for index in range(replicas)]
    return items


def _agent(items: list[dict]) -> dict:
    return next(item for item in items if item["kind"] == "Deployment" and item["metadata"]["name"] == "rag-agent")


class Site:
    """A release workspace with the release loaded and deployed, as the stand-ins show it."""

    def __init__(self, root: Path) -> None:
        # The checkout, and beside it what the stand-ins keep: prove writes into neither.
        self.root = root
        self.state = root.with_name(root.name + "-state")
        self.tmp = self.state / "tmp"
        root.mkdir()
        self.tmp.mkdir(parents=True)
        make_bin_tree(root, ["common.sh", "prove.sh", "smoke.sh", "code_tree.py", "image_identity.sh",
                             "image_manifest.py", "check_pod_images.py", "check_agent_rollout.py", "preflight.sh",
                             "signin_check.py", "live_tools_check.py"], bytecode=False)
        copy_gap_tools(root)
        for name in ("kubectl", "oc"):
            write_stub(root / "bin" / name, STUB_KC)
        write_stub(root / "bin" / "skopeo", STUB_SKOPEO)
        write_stub(root / "bin" / "helm", STUB_HELM)
        keep_python_answers(root, STUB_KC + STUB_HELM + STUB_SKOPEO)
        _git(root, "init", "-q", "-b", "main")
        for rel, (mode, data) in TRACKED.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode)
        _git(root, "add", "--", *TRACKED)
        _git(root, "commit", "-q", "-m", "release")
        self.sha = _git(root, "rev-parse", "HEAD")
        self.refs = {role: ref.format(sha=self.sha) for role, ref in REFS.items()}
        self.pod_root = root / "pod"
        self.serve(SERVED)
        (root / "registry").mkdir()
        for role in REFS:
            self.push(role, _registry_manifest(role))
        write_signed_manifest(root / "dist", "\n".join([
            f"sha: {self.sha}", *(f"{role}_config_digest: {_digest(f'config-{role}')}" for role in REFS)]) + "\n")
        (self.state / "helm").mkdir()
        self.record(RECORDED.format(image=AGENT_IMAGE))
        self.listing(rollout())

    def record(self, manifest: str, revision: int = 4, status: str = "deployed") -> None:
        """What Helm holds for the release: its latest revision and that revision's manifest."""
        (self.state / "helm/manifest.yaml").write_text(manifest, encoding="utf-8")
        (self.state / "helm/metadata.json").write_text(json.dumps({
            "name": "mainframe-rag", "namespace": "ns", "revision": revision, "status": status}), encoding="utf-8")

    def serve(self, tree: dict[str, tuple[int, bytes] | None], pod: str | None = None) -> None:
        """What a pod holds under /; with pod, what that one pod holds."""
        base = self.pod_root if pod is None else self.pod_root.with_name(f"pod-{pod}")
        shutil.rmtree(base, ignore_errors=True)
        for rel, spec in tree.items():
            path = base / rel
            if spec is None:
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(spec[1])
            path.chmod(spec[0])

    def push(self, role: str, raw: bytes) -> None:
        (self.root / "registry" / (re.sub(r"[/:@]", "_", self.refs[role]) + ".raw")).write_bytes(raw)

    def listing(self, items: list[dict], after: bool = False) -> None:
        """The workload listing the client returns; with after, the one it returns after the smoke."""
        name = "pods.json.after" if after else "pods.json"
        (self.state / name).write_text(json.dumps({"items": items}), encoding="utf-8")

    def env(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": system_path(self.root / "bin"),
            "KC_LOG": str(self.state / "kc.log"), "SKOPEO_LOG": str(self.state / "skopeo.log"),
            "SKOPEO_REGISTRY": str(self.root / "registry"), "PODS_FILE": str(self.state / "pods.json"),
            "HELM_LOG": str(self.state / "helm.log"), "HELM_DIR": str(self.state / "helm"),
            "POD_ROOT": str(self.pod_root), "TMPDIR": str(self.tmp),
            "IMAGE_SHA": self.sha, "INTERNAL_REGISTRY": REGISTRY, "NAMESPACE": "ns", "STORAGE_CLASS": "standard",
            "OPENWEBUI_ENABLED": "false", "OTEL_EXPORTER_OTLP_ENDPOINT": "off", "QUERY": "IEA500I test",
            "SNEAKERNET_TRUSTED_PUB": str(release_anchor()),
            **extra,
        }

    def run(self, script: str = "prove.sh", **extra: str):
        for name in ("kc.log", "skopeo.log", "helm.log", "pods.json.read"):
            (self.state / name).unlink(missing_ok=True)
        return run_sh(self.root / "scripts" / "airgap" / script, self.env(**extra), self.root)

    def calls(self, name: str = "kc.log") -> list[str]:
        log = self.state / name
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


@contextlib.contextmanager
def _a_site(base: Path):
    yield Site(base / "workspace")


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path / "workspace")


def served_tree_hash(tree: dict[str, tuple[int, bytes] | None]) -> str:
    """The documented tree hash, computed here from the hand-written tree."""
    lines = []
    for path in sorted(tree):
        spec = tree[path]
        if spec is None:
            lines.append(f"{path}\tdir\t-\t-\n")
        else:
            lines.append(f"{path}\tfile\t{'x' if spec[0] & 0o100 else '-'}\t{hashlib.sha256(spec[1]).hexdigest()}\n")
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def _refused(result, check: str, *messages: str) -> None:
    assert result.returncode != 0, result.stdout
    for message in messages:
        assert message in result.stderr + result.stdout, result.stderr
    assert result.stderr.rstrip().splitlines()[-1] == f"NOT PROVED: stopped at {check}"
    assert "PROVED " not in result.stdout


def _tree(root: Path) -> dict[str, str]:
    """Every entry below root, git's own directory apart: files by content, the rest by kind."""
    seen = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        seen[rel] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() and not path.is_symlink() else "-"
    return seen


@contextlib.contextmanager
def _left_alone(site: Site):
    """No bytecode beside the programs a run starts, no file in the workspace, nothing left in TMPDIR."""
    (site.root / "bin/python3").unlink()  # every program is started here
    before, index = _tree(site.root), _git(site.root, "status", "--porcelain", "--ignored")
    assert not any("__pycache__" in rel for rel in before)
    yield
    assert _tree(site.root) == before
    assert _git(site.root, "status", "--porcelain", "--ignored") == index
    assert list(site.tmp.iterdir()) == []


def _execs(site: Site) -> list[str]:
    return [call for call in site.calls() if " exec " in call]


def test_a_deployed_release_is_proved_with_a_receipt_and_the_verdict_last(site: Site) -> None:
    """One run, with nothing optional switched on: what it says, what it reads, and that it writes nothing."""
    with _left_alone(site):
        result = site.run()
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    code = served_tree_hash(SERVED)
    identity = release_identity(site.root / "dist")
    receipt = out[out.index(f"receipt: commit {site.sha}"):]
    assert receipt[:9] == [
        f"receipt: commit {site.sha}",
        f"receipt: release identity {identity} (origin upstream)",
        *(f"receipt: image {role} {DIGESTS[role]}" for role in ("qdrant", "agent", "ingest")),
        "receipt: running workloads on those images, each Ready with all its pods: 2 roles",
        "receipt: agent pods 1 of 1 Ready, all of the current revision, the same pods before and after",
        f"receipt: code tree {code} ({SERVED_FILES} files, in each of 1 agent pods; ingest: image id only)",
        "receipt: agent pod template equals Helm revision 4 (1 containers, 5 variables, 2 mounts, 4 volumes)",
    ]
    assert re.fullmatch(r"receipt: seconds a=\d+ b=\d+ c=\d+ d=\d+ e=\d+ total=\d+", receipt[9])
    assert receipt[10:12] == [NOT_CHECKED, LEFT_TO_A_PERSON]
    # The verdict is the last line, and a successful run never says "not proved".
    assert receipt[12:] == [f"PROVED {site.sha} {identity} code={code}"]
    assert "not proved" not in result.stdout.lower() and result.stderr == ""
    # Hashes, counts and durations only: no registry address, namespace or query in what is copied out.
    copied = "\n".join(receipt)
    assert REGISTRY not in copied and "IEA500I" not in copied and " ns" not in copied
    assert "==> running images match the verified registry digests (2 roles)" in out
    assert "GATEWAY PROBE PASSED" in out and "Status:          ACCEPTANCE CRITERIA PASSED" in out
    # It only reads: the cluster, the registry and Helm's record.
    assert all(re.match(r"-n ns (get|exec) ", call) and " get secret" not in call for call in site.calls()), site.calls()
    assert [call.split(" ")[0] for call in site.calls("skopeo.log")] == ["inspect"] * 3
    assert site.calls("helm.log") == ["get metadata mainframe-rag --namespace ns -o json",
                                      "get manifest mainframe-rag --namespace ns --revision 4"]
    # Its own checks name the pod. Only the smoke, which runs unchanged, asks the Deployment for one.
    listing, probe, *smoke = _execs(site)
    assert listing == "-n ns exec -i pod/agent-0 -c agent -- python3 -I - list"
    assert probe == "-n ns exec pod/agent-0 -c agent -- python3 /app/scripts/probe_gateway.py --max-tokens 16"
    alone = site.run("smoke.sh")
    assert alone.returncode == 0 and alone.stdout in result.stdout, alone.stderr
    assert smoke == _execs(site) != []


def test_every_enabled_workload_is_bound_to_its_image(site: Site) -> None:
    """Every optional workload on, the z/OS systems and the goals from their file, three replicas, an evicted pod beside them, and a
    setting that the last deploy changed: what is compared is Helm's record of it."""
    from tests.test_systems_file import one_system_with_goals

    elsewhere = "http://elsewhere:6333"
    (site.root / "systems.yaml").write_text(one_system_with_goals(), encoding="utf-8")
    enabled = {role: keys for role, keys in ENABLED.items() if role != "zos_bridge"} | {"goals": {}, "decompiler": {"DECOMPILER_ENABLED": "true"}, "zos_bridge.test": {
        "ZOS_READ_ENABLED": "true", "ZOS_SYSTEMS_FILE": "systems.yaml", "ZOS_READ_AUDIT_SECRET": "zos-audit", "ZOS_READ_PIPE_SECRET": "zos-pipe"}}
    compared = 3 + len(enabled)  # Open WebUI is two: itself and its proxy, in one pod
    items = rollout(*enabled, replicas=3)
    proxy = {"name": "proxy", "image": REFS["openwebui_proxy"]}
    for item in items:
        if item["metadata"]["name"] == "rag-openwebui":
            item["spec"]["template"]["spec"]["containers"].append(proxy)
        elif item["kind"] == "Pod" and item["metadata"]["labels"]["app"] == "rag-openwebui":
            item["spec"]["containers"].append(proxy)
            item["status"]["containerStatuses"].append({"name": "proxy", "ready": True, "imageID":
                                                        f"{proxy['image'].rsplit(':', 1)[0]}@{DIGESTS['openwebui_proxy']}"})
    _agent(items)["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = elsewhere
    evicted = pod("agent", 3)
    evicted["status"] = {"phase": "Failed", "reason": "Evicted"}
    site.listing([*items, evicted])
    site.record(RECORDED.format(image=AGENT_IMAGE).replace("http://qdrant:6333", elsewhere), revision=5)
    settings = {key: value for keys in enabled.values() for key, value in keys.items()}
    result = site.run(GATEWAY_PROBE_MAX_TOKENS="64", **settings)
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    for line in (f"==> running images match the verified registry digests ({compared} roles)",
                 f"receipt: image openobserve {DIGESTS['openobserve']}",
                 f"receipt: image decompiler {DIGESTS['decompiler']}",
                 f"receipt: running workloads on those images, each Ready with all its pods: {compared} roles",
                 "receipt: agent pods 3 of 3 Ready, all of the current revision, the same pods before and after",
                 f"receipt: code tree {served_tree_hash(SERVED)} ({SERVED_FILES} files, in each of 3 agent pods; ingest: image id only)",
                 "receipt: Open WebUI reaches the identity provider and trusts its certificate",
                 "receipt: agent pod template equals Helm revision 5 (1 containers, 5 variables, 2 mounts, 4 volumes)"):
        assert line in out
    assert _execs(site)[:4] == [
        *(f"-n ns exec -i pod/agent-{index} -c agent -- python3 -I - list" for index in range(3)),
        "-n ns exec pod/agent-0 -c agent -- python3 /app/scripts/probe_gateway.py --max-tokens 64"]
    assert site.calls("helm.log")[-1] == "get manifest mainframe-rag --namespace ns --revision 5"
    _refused(site.run(SIGNIN_FAIL="1", **settings), "check f (sign-in)", "FAIL: the first step of a sign-in failed")


def _served_code_that_is_not_the_signed_commit_is_refused_while_the_digests_pass(site: Site) -> None:
    """The second of three replicas differs from the commit in every way that a pod can."""
    lost = ("app/scripts/more", "app/scripts/more/last.py")
    site.serve({**{path: spec for path, spec in SERVED.items() if path not in lost},
                "app/src/pkg/mod.py": (0o644, b"X = 2\n"),
                "app/scripts/run.sh": (0o644, b"#!/bin/sh\ntrue\n"),
                "app/src/pkg/extra.py": (0o644, b""),
                "app/src/pkg/__pycache__": None,
                "app/src/pkg/__pycache__/mod.cpython-314.pyc": (0o644, b"\x00"),
                # One directory up: the agent starts in /app, so these are imported before /app/src.
                "app/pkg": None, "app/pkg/__init__.py": (0o644, b""), "app/sitecustomize.py": (0o644, b""),
                # Names that would forge a line, or fill the screen.
                "app/0\nPROVED forged": (0o644, b""), "app/" + "1" * 200: (0o644, b"")}, pod="agent-1")
    linked = site.pod_root.with_name("pod-agent-1") / "app/src/pkg/__init__.py"
    linked.unlink()
    linked.symlink_to(site.pod_root / "app/src/pkg/__init__.py")
    site.listing(rollout(replicas=3))
    result = site.run()
    _refused(result, "check c (served code)",
             "FAIL: served code differs from the signed commit (changed 3, extra 8, missing 2 of 9 entries)",
             'FAIL: entries that differ (first 3 of each kind): '
             'changed "app/scripts/run.sh", "app/src/pkg/__init__.py", "app/src/pkg/mod.py"; '
             'extra "app/0\\nPROVED forged", "app/' + "1" * 155 + '..., "app/pkg"; '
             'missing "app/scripts/more", "app/scripts/more/last.py"')
    assert not any(line.startswith("PROVED") for line in (result.stdout + result.stderr).splitlines())
    assert "==> running images match the verified registry digests (2 roles)" in result.stdout
    assert [call.split(" ")[4] for call in _execs(site)] == ["pod/agent-0", "pod/agent-1"]


def _a_listing_that_could_not_be_read_whole_is_a_failure_not_a_skip(site: Site) -> None:
    _refused(site.run(LIST_MODE="cut"), "check c (served code)",
             "FAIL: the agent pod's code listing is incomplete or malformed; the served code was not compared")
    # A directory that the agent's user cannot read: a fixed line, no path and no traceback.
    (site.pod_root / "app/src/pkg").chmod(0)
    try:
        result = site.run()
    finally:
        (site.pod_root / "app/src/pkg").chmod(0o755)
    _refused(result, "check c (served code)", "FAIL: /app cannot be listed in the agent container",
             "FAIL: cannot list the served code in an agent pod (container agent); the served code was not compared")
    assert "Traceback" not in result.stderr and str(site.pod_root) not in result.stderr


def _nothing_read(site: Site) -> None:
    assert [site.calls(name) for name in ("kc.log", "skopeo.log", "helm.log")] == [[], [], []]


def test_without_a_packed_manifest_nothing_is_proved(site: Site) -> None:
    shutil.rmtree(site.root / "dist")
    result = site.run(**connected_checkout({}))
    _refused(result, "the inputs (before any check)",
             "FAIL: no packed MANIFEST: there is no signed release to prove the cluster against")
    _nothing_read(site)


def test_a_checkout_that_is_not_the_signed_release_is_refused_before_any_read(site: Site) -> None:
    (site.root / "src/pkg/mod.py").write_bytes(b"X = 3\n")
    _refused(site.run(), "the inputs (before any check)",
             "executing checkout has tracked changes against the packed MANIFEST sha")
    _nothing_read(site)


def test_retired_keys_are_refused_before_any_read(site: Site) -> None:
    """The console switch and the agent's Route (ADR-0018), from the operator file and from the shell, set to
    false: each is named with its fixed line, and no value is shown."""
    env_file = site.root.parent / "retired.env"
    env_file.write_text("UI_ENABLED=false\n", encoding="utf-8")
    result = site.run(AIRGAP_ENV=str(env_file), AGENT_ROUTE="false")
    _refused(result, "the inputs (before any check)", UI_ENABLED_RETIRED_LINE, "AGENT_ROUTE (retired in ")
    assert sorted(retired_keys_listed(result.stderr)) == ["AGENT_ROUTE", "UI_ENABLED"], result.stderr
    assert not re.search(r"(?<![A-Z_])(UI_ENABLED|AGENT_ROUTE)=false", result.stdout + result.stderr)
    _nothing_read(site)


def test_a_refusal_while_the_operator_file_is_read_still_ends_with_the_verdict(site: Site) -> None:
    _refused(site.run(AIRGAP_ENV=str(site.root / "no-such-airgap.env")), "the inputs (before any check)", "FAIL: ")
    _nothing_read(site)


def test_helm_is_required_before_any_read(site: Site) -> None:
    (site.root / "bin/helm").unlink()
    _refused(site.run(), "the inputs (before any check)", "FAIL: helm is required on the air-gap bastion")
    _nothing_read(site)


def _a_registry_tag_that_is_not_the_signed_image_stops_at_the_first_check(site: Site) -> None:
    site.push("agent", _registry_manifest("agent", _digest("another-config")))
    result = site.run()
    _refused(result, "check a (registry images)",
             f"registry image {site.refs['agent']} is not the packed image "
             "(config digest differs from the signed MANIFEST)")
    assert site.calls() == []


def _pods_that_do_not_run_the_verified_images_stop_at_the_second_check(site: Site) -> None:
    """A workload on another image, one without a pod and one that is not there, each on its own line."""
    site.listing(rollout("splunk_gateway", agent=_digest("another-manifest"), splunk_gateway=None))
    result = site.run(**ENABLED["splunk_gateway"], **ENABLED["gitlab_gateway"])
    _refused(result, "check b (running images)", "FAIL: pod agent-0 container agent runs sha256:",
             "FAIL: Deployment rag-splunk-gateway has 0 current pods, expected 1",
             "FAIL: missing or ambiguous Deployment rag-gitlab-gateway",
             "FAIL: running pods do not use the verified registry images")
    assert _execs(site) == []


def test_one_function_selects_every_role_for_deploy_and_prove() -> None:
    """The late roles come from select_release_images; deploy asks it, by role, before each wait. Only the decompiler's has an
    image of its own to be asked for, and it is not among those that the release waits for first."""
    snippet = ('set -eu\n. scripts/airgap/image_identity.sh\nselect_release_images\n'
               'for r in splunk_gateway gitlab_gateway zos_bridge decompiler; do release_runs "$r" && printf "%s " "$r"; done\n'
               'printf "|%s|%s|%s\\n" "$DEPLOY_IMAGES" "$RUNNING_IMAGES" "$LATE_IMAGES"\n')
    base = {"OTEL_BUNDLED": "0", "OTEL_COLLECTOR": "0", "OPENWEBUI_ENABLED": "false",
            "FEEDBACK_ENABLED": "false", "PATH": os.environ["PATH"]}
    switches = {"splunk_gateway": "SPLUNK_GATEWAY_ENABLED", "gitlab_gateway": "GITLAB_GATEWAY_ENABLED",
                "zos_bridge": "ZOS_READ_ENABLED", "decompiler": "DECOMPILER_ENABLED"}
    for chosen in ([], ["splunk_gateway"], ["gitlab_gateway"], ["zos_bridge"], list(switches)):
        env = {**base, **{key: "true" if role in chosen else "false" for role, key in switches.items()}}
        out = subprocess.run(["sh", "-c", snippet], cwd=REPO, env=env, capture_output=True, text=True, check=True).stdout
        late = "".join(f" {role}" for role in chosen)
        assert out == "".join(f"{role} " for role in chosen) + (
            f"|qdrant agent{' decompiler' * ('decompiler' in chosen)}|qdrant agent|{late}\n")
    deploy = (REPO / "scripts/airgap/deploy.sh").read_text(encoding="utf-8")
    prove = (REPO / "scripts/airgap/prove.sh").read_text(encoding="utf-8")
    for key in switches.values():
        assert f'"${key}" = "true"' not in deploy and key not in prove


def test_a_systems_file_makes_every_connector_a_role_and_the_dot_asks_for_any() -> None:
    snippet = ('set -eu\n. scripts/airgap/image_identity.sh\nzos_connectors() { printf "%s" "$CONNECTORS"; }\n'
               'select_release_images\n'
               'for r in zos_bridge zos_bridge. zos_bridge.testa; do release_runs "$r" && printf "%s " "$r"; done\n'
               'printf "|%s\\n" "$LATE_IMAGES"\n')
    base = {"OTEL_BUNDLED": "0", "OTEL_COLLECTOR": "0", "OPENWEBUI_ENABLED": "false", "FEEDBACK_ENABLED": "false",
            "SPLUNK_GATEWAY_ENABLED": "true", "GITLAB_GATEWAY_ENABLED": "false", "AIRGAP_SYSTEMS": "[...]",
            "DECOMPILER_ENABLED": "false", "PATH": os.environ["PATH"]}
    two = "rag-mcp-ftp-testa user-a token-a\nrag-mcp-ftp-prodb user-b token-b\n"
    for reads, connectors, expected in (
        ("true", two, "zos_bridge. zos_bridge.testa | splunk_gateway zos_bridge.testa zos_bridge.prodb\n"),
        ("true", "", "| splunk_gateway\n"),
        ("false", two, "| splunk_gateway\n"),
    ):
        env = {**base, "ZOS_READ_ENABLED": reads, "CONNECTORS": connectors}
        out = subprocess.run(["sh", "-c", snippet], cwd=REPO, env=env, capture_output=True, text=True, check=True).stdout
        assert out == expected


def _a_failed_gateway_probe_stops_before_the_smoke(site: Site) -> None:
    with _left_alone(site):
        result = site.run(PROBE_FAIL="1")
    _refused(result, "check d (gateway probe)", "GATEWAY PROBE FAILED")
    assert "ACCEPTANCE REPORT" not in result.stdout


def _a_smoke_that_did_not_search_is_not_proved(site: Site) -> None:
    result = site.run(SEARCH_EXIT="3")
    _refused(result, "check e (smoke)",
             "SKIP: nothing ingested yet",
             "FAIL: the smoke did not search (nothing ingested yet); a release that has not answered a search "
             "is not proved")


def _an_agent_pod_without_its_live_tools_is_not_proved(site: Site) -> None:
    """All is Ready and the images are right: one of three pods has not the tools of every source."""
    site.listing(rollout(replicas=3))
    asked = "-c agent -- python3 -"
    on = {"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "read_file", "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe"}
    result = site.run(NO_LIVE_TOOLS="agent-1", **on)
    _refused(result, "check g (live tools)", "nobody gets a live tool",
             "FAIL: the live tools that TOOL_RESEARCH_TOOLS lists are not proved to be offered")
    assert [call.split(" ")[4] for call in _execs(site) if call.endswith(asked)] == ["pod/agent-0", "pod/agent-1"]
    result = site.run(**on)
    line = "receipt: each agent pod offers the live tools that TOOL_RESEARCH_TOOLS lists"
    assert result.returncode == 0 and line in result.stdout.splitlines(), result.stderr
    assert [call.split(" ")[4] for call in _execs(site) if call.endswith(asked)] == ["pod/agent-0", "pod/agent-1", "pod/agent-2"]
    result = site.run(**{**on, "TOOL_RESEARCH_PIPE_SECRET": ""})  # nobody can ask for one, so none is missed
    assert result.returncode == 0 and line not in result.stdout and not any(call.endswith(asked) for call in _execs(site))


def _a_failed_smoke_keeps_its_own_message_and_exit_code(site: Site) -> None:
    alone = site.run("smoke.sh", HEALTH_EXIT="1")
    result = site.run(HEALTH_EXIT="1")
    _refused(result, "check e (smoke)", "FAIL: /healthz probe did not report ok")
    assert result.returncode == alone.returncode
    assert [line for line in result.stderr.splitlines() if line.startswith("FAIL")] == [
        line for line in alone.stderr.splitlines() if line.startswith("FAIL")]


def test_dry_run_prints_what_it_would_run_and_reads_nothing(site: Site) -> None:
    with _left_alone(site):
        result = site.run(AIRGAP_DRYRUN="1")
    assert result.returncode == 0, result.stderr
    out = result.stdout
    for role in ("qdrant", "agent", "ingest"):
        assert f"[dryrun] skopeo inspect --raw docker://{site.refs[role]}" in out
    listing = "[dryrun] kubectl -n ns get deployments,statefulsets,replicasets,pods -o json"
    assert f"{listing} (running images of: qdrant agent; the Ready pods of the agent's current revision)" in out
    assert ("[dryrun] kubectl -n ns exec -i pod/<each agent pod> -c agent -- python3 -I - list "
            "< scripts/airgap/code_tree.py") in out
    assert f"[dryrun] python3 -I scripts/airgap/code_tree.py compare . {site.sha}" in out
    assert "[dryrun] helm get metadata mainframe-rag --namespace ns -o json" in out
    assert "[dryrun] helm get manifest mainframe-rag --namespace ns --revision <the deployed revision>" in out
    assert ("[dryrun] kubectl -n ns exec pod/<first agent pod> -c agent -- python3 /app/scripts/probe_gateway.py "
            "--max-tokens 16") in out
    assert "check /healthz" in out
    assert f"{listing} (the same agent pods, still Ready)" in out
    assert out.rstrip().endswith("[dryrun] nothing was read from the registry or the cluster; nothing is proved")
    assert "PROVED " not in out
    _nothing_read(site)


# --- which pods answer: the agent's rollout (scripts/airgap/check_agent_rollout.py) -------------


@pytest.fixture
def ask(monkeypatch, capsys):
    """The program as prove.sh starts it, in this process: (exit code, stdout lines, stderr lines)."""
    def run(document: object, *args: str) -> tuple[int, list[str], list[str]]:
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(document)))
        code = check_agent_rollout.main(list(args))
        shown = capsys.readouterr()
        return code, shown.out.splitlines(), shown.err.splitlines()
    return run


def _previous_revision_ready_while_the_current_is_not() -> list[dict]:
    """The new pod restarts; the pod of the revision before it is Ready."""
    items = [item for item in rollout() if item["metadata"]["name"] != "agent-0"]
    _agent(items)["status"].update({"replicas": 2, "readyReplicas": 1, "unavailableReplicas": 1})
    return [*items, pod("agent", ready=False), replicaset("agent", "agent-old", "1"), pod("agent", owner="agent-old")]


def _a_pod_of_the_previous_revision(**state) -> list[dict]:
    return [*rollout(), replicaset("agent", "agent-old", "1"), pod("agent", owner="agent-old", **state)]


def _a_rollout_in_progress() -> list[dict]:
    """Two ReplicaSets: the new one has one of its two pods Ready, the old one still has a pod."""
    items = [item for item in rollout(replicas=2) if item["metadata"]["name"] != "agent-1"]
    _agent(items)["status"].update({"replicas": 3, "updatedReplicas": 2, "readyReplicas": 2})
    return [*items, pod("agent", 1, ready=False), replicaset("agent", "agent-old", "1"), pod("agent", owner="agent-old")]


def _a_template_change_the_controller_has_not_seen() -> list[dict]:
    """Every count is still equal: the Deployment was changed a moment ago."""
    items = rollout()
    _agent(items)["metadata"]["generation"] = 4
    return items


def _a_current_pod_that_is_not_ready() -> list[dict]:
    return [*(item for item in rollout(replicas=2) if item["metadata"]["name"] != "agent-1"), pod("agent", 1, ready=False)]


NOT_COMPLETE = ("FAIL: the agent rollout is not complete (desired {}, updated {}, ready {}, total {}, generation "
                "observed: {}); a release that is still rolling out is not proved")
PREVIOUS = [
    NOT_COMPLETE.format(1, 1, 1, 2, "yes"),
    "FAIL: 1 agent pod(s) do not belong to the current revision; an earlier revision may still answer",
    "FAIL: 1 of 1 agent pod(s) of the current revision are not Ready"]


# Each case is a distinct set of refusal lines (a rollout in progress gives the first case's lines).
@pytest.mark.parametrize(("state", "lines"), [
    (_previous_revision_ready_while_the_current_is_not, PREVIOUS),
    (lambda: _a_pod_of_the_previous_revision(leaving=True), [
        "FAIL: 1 agent pod(s) are being deleted; a pod of an earlier revision may still answer"]),
    (_a_pod_of_the_previous_revision, [
        "FAIL: 1 agent pod(s) do not belong to the current revision; an earlier revision may still answer"]),
    (_a_template_change_the_controller_has_not_seen, [NOT_COMPLETE.format(1, 1, 1, 1, "no")]),
    (_a_current_pod_that_is_not_ready, ["FAIL: 1 of 2 agent pod(s) of the current revision are not Ready"]),
    (lambda: rollout(agent=None), ["FAIL: the current revision has 0 agent pod(s), 1 desired"]),
], ids=["previous-ready-current-not", "terminating", "earlier-revision", "generation", "not-ready", "no-pod"])
def test_an_agent_rollout_that_is_not_complete_is_not_proved(ask, state, lines) -> None:
    """Deploy's own check passes the first five (it reads the pods of the current ReplicaSet that
    are Running): prove asks for more before it names the pods that answer."""
    assert ask({"items": state()}, "pods", "ns") == (1, [], lines)


def test_a_question_that_the_program_does_not_know_is_no_answer(ask) -> None:
    code, answer, said = ask({"items": rollout()}, "pod", "ns")
    assert (code, answer) == (2, []) and said[0].startswith("usage: ")


def _no_agent_pod_is_asked_while_the_rollout_is_not_complete(site: Site) -> None:
    site.listing(_previous_revision_ready_while_the_current_is_not())
    result = site.run()
    _refused(result, "check b (running images)")
    assert "==> running images match the verified registry digests (2 roles)" in result.stdout
    assert [line for line in result.stderr.splitlines() if line.startswith("FAIL")] == PREVIOUS
    assert _execs(site) == [] and site.calls("helm.log") == []


def _a_workload_held_at_zero_is_not_proved(site: Site) -> None:
    """It runs no image that could be compared. For the agent alone, its pod check refuses this as well."""
    items = rollout(qdrant=None)
    qdrant = next(item for item in items if item["kind"] == "StatefulSet")
    qdrant["spec"]["replicas"] = 0
    qdrant["status"] = {"updateRevision": "current", "observedGeneration": 3}
    site.listing(items)
    _refused(site.run(), "check b (running images)",
             f"FAIL: cannot establish current replicas of StatefulSet {qdrant['metadata']['name']}")


def _not_ready(items: list[dict], *names: str) -> list[dict]:
    """The pods of these workloads run on the signed image, and their own check says no."""
    for item in items:
        if item["metadata"]["name"] in names:
            item["status"].update({"readyReplicas": 0, "unavailableReplicas": 1})
    return items


def _a_part_that_runs_and_does_not_serve_is_not_proved(site: Site) -> None:
    """The images are right in both, at the first look and at the one after the smoke."""
    part = {"decompiler": {"DECOMPILER_ENABLED": "true"}, "feedback": ENABLED["feedback"]}
    settings = {key: value for keys in part.values() for key, value in keys.items()}
    said = "FAIL: a part that the settings switch on does not serve"
    site.listing(_not_ready(rollout(*part), "rag-decompiler", "rag-feedback"))
    result = site.run(**settings)
    _refused(result, "check b (running images)", "FAIL: Deployment rag-decompiler is not Ready (0 of 1 pods)",
             "FAIL: StatefulSet rag-feedback is not Ready (0 of 1 pods)", said)
    assert "==> running images match the verified registry digests (4 roles)" in result.stdout and _execs(site) == []
    site.listing(rollout(*part))
    site.listing(_not_ready(rollout(*part), "rag-decompiler"), after=True)
    _refused(site.run(**settings), "check e (smoke)", "FAIL: Deployment rag-decompiler is not Ready (0 of 1 pods)", said)


def test_the_runner_of_the_sites_own_tools_is_named_and_never_decides(site: Site) -> None:
    """ADR-0036: whatever became of it, the release is proved, and the receipt says that it is no part of the proof."""
    ready, no_part = "receipt: the runner of the site's own tools is Ready on the agent's image", "receipt: NOT PART OF THE PROOF: the runner of the site's own tools"
    unready = _not_ready(rollout("site_tools"), "rag-site-tools")
    for items, said in ((rollout("site_tools"), ready), (unready, no_part), (rollout("site_tools", site_tools="sha256:" + "0" * 64), no_part), (rollout(), no_part)):
        site.listing(items)
        result = site.run(SITE_TOOLS_ENABLED="true")
        assert result.returncode == 0, result.stderr
        assert next(line for line in result.stdout.splitlines() if "own tools" in line).startswith(said) and result.stdout.splitlines()[-1].startswith("PROVED")


def _scaled_to_zero(items: list[dict]) -> list[dict]:
    """An ingest holds the agent at 0: a complete rollout of no pod. The API omits the zero counts."""
    _agent(items)["spec"]["replicas"] = 0
    _agent(items)["status"] = {"observedGeneration": 3}
    return [item for item in items if item["metadata"]["name"] != "agent-0"]


@pytest.mark.parametrize("damage", [
    _scaled_to_zero,
    lambda items: [item for item in items if item["kind"] != "ReplicaSet"],
    lambda items: [item for item in items if item["metadata"]["name"] != "rag-agent"],
    lambda items: [{**item, "metadata": {**item["metadata"], "name": "agent 0; id"}} if item["kind"] == "Pod" else item
                   for item in items],
    lambda items: "not a list",
    lambda items: [{**item, "metadata": {**item["metadata"], "namespace": "elsewhere"}} for item in items],
], ids=["scaled-to-zero", "no-replicaset", "no-deployment", "pod-name", "not-a-listing", "another-namespace"])
def test_no_pod_is_named_when_the_current_revision_cannot_be_read(ask, damage) -> None:
    assert ask({"items": damage(rollout())}, "pods", "ns") == (
        2, [], ["FAIL: the agent Deployment cannot be read from the workload listing; its pods were not named"])


@in_turn(_a_site, "meanwhile", ["another-pod", "rollout"])
def test_agent_pods_that_changed_while_prove_ran_are_not_proved(site: Site, meanwhile: str) -> None:
    """The smoke asks the Deployment, so the client picks the pod: a pod that was not there at
    check b may have answered. The same name on another pod is another pod."""
    items = _a_rollout_in_progress()
    if meanwhile == "another-pod":
        items = rollout()
        items[-1]["metadata"]["uid"] = "another-uid"
    site.listing(items, after=True)
    _refused(site.run(), "check e (smoke)", {
        "another-pod": "FAIL: the agent pods changed while prove ran: the pods that answered may not be the pods that were "
                       "checked; run prove again",
        "rollout": NOT_COMPLETE.format(2, 2, 2, 3, "yes")}[meanwhile])


# --- the agent pod template against Helm's record ------------------------------------------------


def test_every_field_that_decides_what_a_container_starts_with_is_compared() -> None:
    """The served code is the signed commit's in every one of these; what starts it is not what was applied."""
    recorded = check_agent_rollout.recorded_pod_spec(RECORDED.format(image=AGENT_IMAGE))
    live = live_pod_spec(AGENT_IMAGE)
    assert check_agent_rollout.template_differences(recorded, live) == ([], (1, 5, 2, 4))
    agent = live["containers"][0]
    env = {variable["name"]: variable for variable in agent["env"]}
    env["QDRANT_URL"]["value"] = "http://elsewhere:6333"
    del env["EMBED_MODEL"]["value"]
    env["QDRANT_API_KEY"]["valueFrom"]["secretKeyRef"]["name"] = "other-keys"
    agent["env"].append({"name": "PYTHONPATH", "value": "/tmp/other"})
    agent.update(image=f"{REGISTRY}/rosetta-agent:other", command=["python3", "-m", "other"], args=["--reload"], workingDir="/tmp",
                 envFrom=[{"configMapRef": {"name": "extra"}}])
    del agent["volumeMounts"][1]["readOnly"]
    agent["volumeMounts"].append({"name": "patch", "mountPath": "/app/src/pkg/mod.py", "subPath": "mod.py"})
    live["volumes"].append({"name": "patch", "configMap": {"name": "patch", "defaultMode": 420}})
    live["volumes"][0] = {"name": "tmp", "hostPath": {"path": "/var/tmp", "type": ""}}
    live["volumes"][3]["secret"]["defaultMode"] = 511
    live["containers"].append({"name": "sidecar", "image": "reg.internal/other:1"})
    live["initContainers"] = [{"name": "prepare", "image": "reg.internal/other:1"}]
    assert check_agent_rollout.template_differences(recorded, live)[0] == [
        "initContainers[prepare]",
        *(f"containers[agent].{field}" for field in (
            "image", "command", "args", "workingDir", "env[EMBED_MODEL]", "env[PYTHONPATH]", "env[QDRANT_API_KEY]",
            "env[QDRANT_URL]", "envFrom", "volumeMounts[/app/src/pkg/mod.py]", "volumeMounts[/etc/gateway-ca]")),
        "containers[sidecar]",
        "spec.volumes[keys]", "spec.volumes[patch]", "spec.volumes[tmp]"]


def _a_live_pod_template_that_is_not_helms_record_is_not_proved(site: Site) -> None:
    """Each field is named by its path: a name from the cluster cannot forge a line, and no value is shown."""
    items = rollout()
    spec = _agent(items)["spec"]["template"]["spec"]
    spec["containers"][0]["env"][0]["value"] = "http://elsewhere:6333"
    spec["volumes"] += [{"name": "x\nPROVED forged", "emptyDir": {}}, {"name": "v" * 300, "emptyDir": {}}]
    site.listing(items)
    result = site.run()
    _refused(result, "check c (served code)",
             "FAIL: the agent pod template is not the one Helm recorded (3 field(s) differ; first 3: "
             "containers[agent].env[QDRANT_URL], spec.volumes[" + "v" * 160 + "...], spec.volumes[x\\nPROVED forged])")
    assert f"==> served code equals commit {site.sha}" in result.stdout
    assert not any("probe_gateway" in call for call in site.calls())
    assert "elsewhere" not in result.stderr
    assert not any(line.startswith("PROVED") for line in (result.stdout + result.stderr).splitlines())


@pytest.mark.parametrize("status", [
    "failed",           # a final status other than deployed
    "pending-upgrade",  # a status still in progress
    "superseded",       # an earlier revision's final status
])
def test_a_latest_helm_revision_that_is_not_deployed_is_not_proved(ask, status: str) -> None:
    assert ask({"revision": 4, "status": status}, "revision") == (1, [], [
        f"FAIL: Helm's latest revision of the release is not deployed (status {status}); the agent pod template was not compared"])


def _a_status_from_helms_record_cannot_forge_a_line_of_the_output(site: Site) -> None:
    site.record(RECORDED.format(image=AGENT_IMAGE), status="PROVED\nforged")
    result = site.run()
    _refused(result, "check c (served code)", "FAIL: Helm's latest revision of the release is not deployed (status unreadable); "
             "the agent pod template was not compared")
    assert site.calls("helm.log") == ["get metadata mainframe-rag --namespace ns -o json"]
    assert not any(line.startswith("PROVED") for line in (result.stdout + result.stderr).splitlines())


@in_turn(_a_site, "play", [
    _a_registry_tag_that_is_not_the_signed_image_stops_at_the_first_check,
    _pods_that_do_not_run_the_verified_images_stop_at_the_second_check, _a_workload_held_at_zero_is_not_proved,
    _a_part_that_runs_and_does_not_serve_is_not_proved,
    _no_agent_pod_is_asked_while_the_rollout_is_not_complete, _a_live_pod_template_that_is_not_helms_record_is_not_proved,
    _a_status_from_helms_record_cannot_forge_a_line_of_the_output,
])
def test_prove_stops_where_the_namespace_does_not_run_the_release(site, play):
    """In the registry, in the pods and in Helm's record: each fault in a namespace of its own."""
    play(site)


@in_turn(_a_site, "play", [
    _a_listing_that_could_not_be_read_whole_is_a_failure_not_a_skip,
    _served_code_that_is_not_the_signed_commit_is_refused_while_the_digests_pass, _a_failed_gateway_probe_stops_before_the_smoke,
    _a_smoke_that_did_not_search_is_not_proved, _a_failed_smoke_keeps_its_own_message_and_exit_code,
    _an_agent_pod_without_its_live_tools_is_not_proved,
])
def test_prove_stops_at_the_code_the_probe_or_the_smoke_that_fails(site, play):
    play(site)


@in_turn(_a_site, "missing", ["metadata.json", "manifest.yaml"])
def test_a_helm_record_that_cannot_be_read_is_a_failure_not_a_skip(site: Site, missing: str) -> None:
    (site.state / "helm" / missing).unlink()
    _refused(site.run(), "check c (served code)",
             "FAIL: cannot read Helm's record of release mainframe-rag; the agent pod template was not compared")


@pytest.mark.parametrize("record", ["kind: Service\nmetadata:\n  name: rag-agent\n", "not: [yaml", ""],
                         ids=["no-agent", "no-yaml", "no-module"])
def test_a_record_without_the_agent_deployment_is_not_compared(ask, tmp_path: Path, monkeypatch, record: str) -> None:
    (tmp_path / "recorded").write_text(record, encoding="utf-8")
    message = ("FAIL: the agent Deployment cannot be read from Helm's record or from the workload listing; "
               "the agent pod template was not compared")
    if not record:
        monkeypatch.setitem(sys.modules, "yaml", None)
        message = ("FAIL: python3 cannot import yaml (PyYAML), which reads Helm's recorded manifest; "
                   "the agent pod template was not compared")
    assert ask({"items": rollout()}, "template", "ns", str(tmp_path / "recorded")) == (2, [], [message])


# --- what the operator reads ---------------------------------------------------------------------


def test_the_checks_left_to_a_person_are_one_list_in_the_owner_document_and_in_the_receipt() -> None:
    lines = [line.strip() for line in (REPO / "docs/deploy.md").read_text(encoding="utf-8").splitlines()]
    start = next(index for index, line in enumerate(lines) if line.startswith("- Unexpected workloads: "))
    owner = lines[start:start + 6]
    assert [line.split(":")[0].removeprefix("- ").removeprefix("The ").removeprefix("A ").lower() for line in owner] == [
        name.removeprefix("the ").removeprefix("a ").lower()
        for name in LEFT_TO_A_PERSON.removeprefix("receipt: left to a person: ").split(", ")]
    # Each has its command, or says that it has none.
    assert all("`" in line or "(no command)" in line or "](eval.md#at-a-site)" in line for line in owner)
    prove = (REPO / "scripts/airgap/prove.sh").read_text(encoding="utf-8")
    assert f'echo "{LEFT_TO_A_PERSON}"' in prove and f'echo "{NOT_CHECKED}"' in prove


# --- how a run ends ------------------------------------------------------------------------------


@in_turn(_a_site, ("sent", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)], ids=["TERM", "INT"])
def test_an_interrupted_run_ends_with_the_verdict_and_leaves_no_temporary_file(site: Site, sent, code) -> None:
    """The signal reaches the script alone, and the probe passes after it: only the script itself can stop."""
    held = site.state / "probe-held"
    process = subprocess.Popen(["sh", str(site.root / "scripts/airgap/prove.sh")], cwd=site.root,
                               env=site.env(PROBE_HOLD=str(held)), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, start_new_session=True)
    try:
        deadline = time.monotonic() + 60
        while not held.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert held.exists(), process.communicate(timeout=5)
        assert list(site.tmp.iterdir()) != []
        process.send_signal(sent)
        held.unlink()
        _, stderr = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
    assert process.returncode == code
    assert stderr.rstrip().splitlines()[-1] == "NOT PROVED: stopped at check d (gateway probe)"
    assert list(site.tmp.iterdir()) == []


# --- the listing and its comparison (scripts/airgap/code_tree.py) -------------------------------


def _compare(site: Site, listing: bytes, commit: str | None = None, **env: str):
    return subprocess.run(
        [sys.executable, "-I", str(site.root / "scripts/airgap/code_tree.py"), "compare", str(site.root),
         commit or site.sha], input=listing, capture_output=True, check=False, env={**GIT_ENV, **env})


def _listing(site: Site, start: str = "app", path: str = "/app/src") -> bytes:
    """The real listing program over the pod stand-in, started as the container starts a process."""
    program = (REPO / "scripts/airgap/code_tree.py").read_bytes()
    return subprocess.run([sys.executable, "-I", "-", "list", str(site.pod_root)], input=program, capture_output=True,
                          check=True, cwd=site.pod_root / start, env={"PYTHONPATH": path}).stdout


def test_the_listing_is_the_whole_of_what_the_image_puts_first_on_the_import_path() -> None:
    """The agent starts as "python3 -m" in WORKDIR with the image's PYTHONPATH: those two
    directories come first on its import path. The listing root holds both, every code layer
    lands directly under it, and the comparison expects exactly them."""
    from scripts.gap import image_layers

    recipe = (REPO / "images/Containerfile.agent").read_text(encoding="utf-8")
    workdir = re.findall(r"(?m)^WORKDIR (\S+)$", recipe)
    pythonpath = re.findall(r"(?m)^ENV PYTHONPATH=(\S+)", recipe)
    assert re.search(r'(?m)^CMD \["python3", "-m", ', recipe)
    assert (workdir, pythonpath) == (["/app"], ["/app/src"])
    assert (workdir[0], pythonpath[0]) == code_tree.PROCESS
    root = "/" + code_tree.ROOT
    assert workdir[0] == root and pythonpath[0].startswith(root + "/")
    assert {spec.dest.rsplit("/", 1)[0] for spec in image_layers.LAYER_SPECS} == {code_tree.ROOT}


def test_the_listing_never_follows_a_link_out_of_the_tree(site: Site) -> None:
    outside = site.root / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("not listed\n", encoding="utf-8")
    (site.pod_root / "app/src/pkg/out").symlink_to(outside)
    lines = [json.loads(line) for line in _listing(site).splitlines()]
    assert lines[:2] == [["process", "/app", "/app/src"], ["app", "dir", "-", "-"]]
    assert ["app/src/pkg/out", "link", "-", "-"] in lines
    assert not any("secret" in str(line[0]) for line in lines)
    assert lines[-1] == ["end", len(lines) - 2]


def test_a_container_that_starts_elsewhere_or_with_another_import_path_is_refused(site: Site) -> None:
    """/app holds the signed code, but the process imports from somewhere else first."""
    for elsewhere in ({"start": "app/scripts"}, {"path": "/tmp/other:/app/src"}, {"path": ""}):
        result = _compare(site, _listing(site, **elsewhere))
        assert (result.returncode, result.stdout) == (1, b"")
        assert result.stderr.decode() == (
            "FAIL: the agent container's working directory or PYTHONPATH is not the image's (/app and /app/src): "
            "the code compared is not what it imports first\n")


def test_the_reference_is_read_from_this_checkout_whatever_git_variables_the_caller_has(site: Site, tmp_path: Path) -> None:
    """GIT_DIR and its relatives would point the read of the signed commit at another repository, and a replace
    ref makes every plain read of it return another tree. Git records one execute bit, the owner's."""
    (site.pod_root / "app/src/pkg/mod.py").chmod(0o654)
    (site.pod_root / "app/scripts/run.sh").chmod(0o744)
    (site.root / "src/pkg/mod.py").write_bytes(b"X = 2\n")
    _git(site.root, "commit", "-q", "-am", "other")
    _git(site.root, "replace", site.sha, "HEAD")
    assert _git(site.root, "show", f"{site.sha}:src/pkg/mod.py") == "X = 2"
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    elsewhere = {"GIT_DIR": str(other / ".git"), "GIT_OBJECT_DIRECTORY": str(other / ".git/objects"), "GIT_WORK_TREE": str(other)}
    result = _compare(site, _listing(site), **elsewhere)
    assert (result.returncode, result.stdout.decode()) == (0, f"{served_tree_hash(SERVED)} {SERVED_FILES}\n"), result.stderr


def test_a_commit_that_cannot_be_read_is_never_compared(site: Site) -> None:
    result = _compare(site, _listing(site), "0" * 40)
    assert result.returncode == 2 and result.stdout == b""
    assert result.stderr.decode() == (
        "FAIL: the signed commit's code tree cannot be read from this checkout's git objects; "
        "the served code was not compared\n")


LISTING = [b'["process", "/app", "/app/src"]', b'["app", "dir", "-", "-"]',
           b'["app/x.py", "file", "-", "' + b"a" * 64 + b'"]', b'["end", 2]']


@pytest.mark.parametrize("damage", [
    lambda lines: lines[:-1],                                    # no closing count
    lambda lines: [*lines[:-1], b'["end", 99]'],                 # a count that is not the entries
    lambda lines: [*lines, lines[0]],                            # the process line after the end
    lambda lines: [*lines, lines[1]],                            # an entry after the end
    lambda lines: [lines[0], lines[1], *lines[1:]],              # a path twice
    lambda lines: [lines[0], b"not json", *lines[1:]],
    lambda lines: [lines[0], b'["app/src/x.py", "file", "x", "abc"]', *lines[1:]],
    lambda lines: [lines[0], b'["app/src/x", "dir", "x", "-"]', *lines[1:]],
    lambda lines: [lines[0], b'["end", 0]'],                     # an empty tree
    lambda lines: lines[1:],                                     # no process line
    lambda lines: [lines[0], *lines],                            # the process line twice
    lambda lines: [b'["process", "/app"]', *lines[1:]],
    lambda lines: [],
], ids=["no-end", "wrong-count", "process-after-end", "after-end", "duplicate", "not-json", "bad-sha", "bad-dir",
        "empty", "no-process", "process-twice", "short-process", "nothing"])
def test_a_malformed_listing_is_never_compared(damage) -> None:
    assert code_tree.parse_listing(b"\n".join(LISTING))[0] == code_tree.PROCESS
    with pytest.raises(code_tree.Unreadable, match="listing is incomplete or malformed; the served code was not compared"):
        code_tree.parse_listing(b"\n".join(damage(LISTING)))


def test_a_listing_one_byte_over_the_limit_is_never_compared(monkeypatch) -> None:
    whole = b"\n".join(LISTING)
    monkeypatch.setattr(code_tree, "LISTING_LIMIT", len(whole))
    assert len(code_tree.parse_listing(whole)[1]) == 2
    with pytest.raises(code_tree.Unreadable):
        code_tree.parse_listing(whole + b"\n")
