"""Workspace isolation proof (ADR-0009 section 2): a stub `oc` serves recorded JSON.

The stub keeps cluster objects the proof creates in a state file, so cleanup and the
next run are observed on the same fake cluster. No network, no cluster.
"""
from __future__ import annotations

import contextlib
import copy
import functools
import importlib.util
import io
import json
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from tests.helpers_eval_local import free_port
from tests.test_workspace_manifests import load_template, render

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts/devkit/isolation_proof.py"
CONTRACT = REPO / "deploy/workspace/contract.json"
RUNNER_EXAMPLES = {"gate": REPO / "deploy/workspace/runner-gate.example.toml",
                   "wip": REPO / "deploy/workspace/runner-wip.example.toml"}

_spec = importlib.util.spec_from_file_location("isolation_proof", SCRIPT)
assert _spec and _spec.loader
proof = importlib.util.module_from_spec(_spec)
sys.modules["isolation_proof"] = proof
_spec.loader.exec_module(proof)

PROD, CI = "mfr-prod", "mfr-ci"
ROLE = "workspace.mainframe-rag.io/role"
MGR_KEY, MGR_VALUE = "app.kubernetes.io/component", "gitlab-runner-manager"
PULL, TOKEN = "mfr-ci-pull-robot", "mfr-runner-token"
CANARY = "CANARY-7d1f0c-value"
DIGEST = "0" * 64
LANE = REPO / "scripts/ci/workspace_isolation_kind.sh"
QDRANT_LABELS = {"app": "qdrant", "app.kubernetes.io/name": "qdrant", "app.kubernetes.io/instance": "qdrant"}
PARAMS = {
    "PROD_NAMESPACE": PROD,
    "CI_NAMESPACE": CI,
    "DEVKIT_REPOSITORY": "registry.site.example/mfr/devkit",
    "DEVKIT_DIGEST": f"sha256:{DIGEST}",
    "PULL_SECRET": PULL,
    "RUNNER_TOKEN_SECRET": TOKEN,
    "MANAGER_POD_LABEL_KEY": MGR_KEY,
    "MANAGER_POD_LABEL_VALUE": MGR_VALUE,
    "API_SERVER_CIDRS": '[{"ipBlock":{"cidr":"10.0.0.5/32"}},{"ipBlock":{"cidr":"10.0.0.6/32"}}]',
    "REGISTRY_CIDRS": '[{"ipBlock":{"cidr":"10.0.1.10/32"}}]',
    "GITLAB_CIDRS": '[{"ipBlock":{"cidr":"10.0.2.20/32"}}]',
    "LITELLM_CIDRS": '[{"ipBlock":{"cidr":"10.0.3.30/32"}}]',
    "REGISTRY_PATH": "registry.site.example/mfr",
    "STORAGE_CLASS": "block-rwo",
    "QDRANT_REPOSITORY": "registry.site.example/mfr/qdrant",
    "QDRANT_DIGEST": f"sha256:{DIGEST}",
    "LITELLM_PORT": "4000",
}
# The contract's egress allow-lists, per probe identity (the control reaches all the release's policies let it).
ALLOWED = {
    "bastion": {"api_server", "registry", "gitlab", "dns"},
    "dev": {"gitlab", "litellm", "dns"},
    "runner": {"gitlab", "dns"},
    "manager": {"api_server", "gitlab", "dns"},
}

BASELINE_TABLE = """\
Resources                                       Non-Resource URLs   Resource Names   Verbs
selfsubjectreviews.authentication.k8s.io        []                  []               [create]
selfsubjectaccessreviews.authorization.k8s.io   []                  []               [create]
selfsubjectrulesreviews.authorization.k8s.io    []                  []               [create]
imagestreams.image.openshift.io/layers          []                  []               [get]
                                                [/api/*]            []               [get]
                                                [/healthz /version] []               [get]
"""
MANAGER_TABLE = BASELINE_TABLE + """\
secrets                                         []                  []               [get list watch]
pods/exec                                       []                  []               [create get]
pods                                            []                  []               [create delete get list]
"""

STUB = r'''
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
in_process = globals().get("in_process", {})  # what run_stub gives; a stub that is a process has its own ways
scen = in_process.get("loads", json.loads)(Path(os.environ["STUB_SCENARIO"]).read_text())
state_path = Path(os.environ["STUB_STATE"])
state = json.loads(state_path.read_text()) if state_path.exists() else {"objects": []}
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")

def opt(flag):
    for i, a in enumerate(args):
        if a == flag and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None

def save():
    state_path.write_text(json.dumps(state))

def out(obj):
    print(json.dumps(obj)); sys.exit(0)

def fail(msg="Error from server (NotFound): " + scen.get("canary", "")):
    print(msg, file=sys.stderr); sys.exit(1)

def matches(obj, sel):
    labels = obj["metadata"].get("labels") or {}
    key, _, value = sel.partition("=")
    return key in labels and (not value or labels[key] == value)

def kinds(spec):
    return {"pods": "Pod", "serviceaccounts": "ServiceAccount", "pod": "Pod"}.get(spec)

def qdrant_admits(labels, port):
    """Whether the production ingress policies on the Qdrant pods let a pod of that namespace in."""
    def has(selector, have):
        return all(have.get(k) == v for k, v in (selector.get("matchLabels") or {}).items())
    chosen = [p["spec"] for p in scen["policies"][scen["prod"]]
              if "Ingress" in p["spec"]["policyTypes"] and has(p["spec"]["podSelector"], scen["qdrant_labels"])]
    return not chosen or any(
        port in [p["port"] for p in rule["ports"]] and any(has(f["podSelector"], labels) for f in rule["from"])
        for spec in chosen for rule in spec["ingress"])

ns = opt("-n")
user = opt("--as")
if args[:2] == ["auth", "can-i"]:
    sa = user.rsplit(":", 1)[1] if user else None
    if "--list" in args:
        key = "baseline" if sa.startswith("mfr-proof-baseline-") else sa
        table = scen["can_i_list"].get(f"{key}|{ns}", scen["can_i_list"].get(key))
        if table is None:
            fail()
        print(table, end=""); sys.exit(0)
    target = args[3] + (f"/{opt('--subresource')}" if opt("--subresource") else "")
    asked = f"{sa}|{ns}|{args[2]}|{target}" if sa else f"operator|{ns}"
    if asked in scen.get("unanswered", []):
        fail()
    print("yes" if asked in scen["allow"] else "no"); sys.exit(0 if asked in scen["allow"] else 1)
if args[0] == "create":
    obj = json.loads(sys.stdin.read())
    if obj["metadata"]["name"].startswith(tuple(scen.get("fail_create", []))):
        fail()
    obj["metadata"]["namespace"] = ns
    obj["metadata"]["uid"] = f"uid-{len(state.get('created', []))}-{obj['metadata']['name']}"
    state["objects"].append(obj)
    state.setdefault("created", []).append(obj); save()
    if obj["kind"] == "Pod" and scen.get("sigterm_on_pod_create"):
        in_process["sigterm"]()
    if opt("-o") == "json":
        out(obj)
    print(f"{obj['kind'].lower()}/{obj['metadata']['name']}"); sys.exit(0)
if args[0] == "delete":
    if scen.get("fail_delete") or ns in scen.get("fail_delete_ns", []):
        fail()
    kind = {"pod": "Pod", "configmap": "ConfigMap", "networkpolicy": "NetworkPolicy"}[args[1]]
    names = set()
    for a in args[2:]:
        if a == "-n" or a.startswith("-"):
            break
        names.add(a)
    keep, gone = [], []
    for obj in state["objects"]:
        hit = (obj["kind"] == kind and obj["metadata"]["namespace"] == ns
               and obj["metadata"]["name"] in names)
        (gone if hit else keep).append(obj)
    state["objects"] = keep; save()
    for obj in gone:
        print(f"{obj['kind'].lower()}/{obj['metadata']['name']}")
    sys.exit(0)
if args[0] == "logs":
    pod = next(o for o in state["objects"] if o["metadata"]["name"] == args[1])
    labels = pod["metadata"]["labels"]
    ident = labels.get(scen["role_key"]) or (
        "manager" if labels.get(scen["mgr_key"]) == scen["mgr_value"] else "control")
    if ident in scen.get("logs_fail", []):
        fail()
    if scen.get("sigterm_on_logs"):
        import signal, time
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(10)
    targets = json.loads(pod["spec"]["containers"][0]["command"][-1])
    net = scen["network"].get(ident, {})
    res = [{"id": t["id"], "status": net.get(t["class"], "timeout")} for t in targets]
    if ident == "control":
        for r, t in zip(res, targets):
            if t["class"] == "prod_qdrant" and not qdrant_admits(labels, t["port"]):
                r["status"] = "timeout"
    for r, t in zip(res, targets):
        if t["kind"] == "dns":
            r["retried"] = ident in scen.get("dns_retried", [])
    print("probe starting " + scen.get("canary", ""))
    print("MFR-PROBE " + json.dumps(res)); sys.exit(0)
if args[0] == "get":
    what, rest = args[1], args[2:]
    sel = opt("-l")
    if sel is not None:
        wanted = {kinds(k) for k in what.split(",")}
        out({"items": [o for o in state["objects"] if o["kind"] in wanted
                       and o["metadata"]["namespace"] == ns and matches(o, sel)]})
    if what == "pods":
        live = [o for o in state["objects"] if o["kind"] == "Pod"
                and o["metadata"]["namespace"] == ns]
        out({"items": scen["pods"].get(ns, []) + live})
    if what == "configmaps":
        out({"items": [o for o in state["objects"] if o["kind"] == "ConfigMap"
                       and o["metadata"]["namespace"] == ns]})
    if what == "pod":
        pod = next((o for o in state["objects"] if o["metadata"]["name"] == rest[0]), None)
        if pod is None:
            fail()
        if rest[0].startswith("mfr-proof-listener-"):
            asked = state["asked"] = state.get("asked", 0) + 1; save()
            up = asked <= scen.get("listener_answers", asked)
            out(dict(pod, status={"phase": "Running" if up else "Failed", "podIP": "10.128.0.9",
                                  "conditions": [{"type": "Ready", "status": str(up)}]}))
        out(dict(pod, status={"phase": scen.get("phase", "Succeeded")}))
    if what == "services":
        out({"items": scen["services"]})
    if what == "service":
        svc = next((s for s in scen["services"] if s["metadata"]["name"] == rest[0]), None)
        out(svc) if svc else fail()
    if what == "network.config.openshift.io":
        cfg = scen.get("network_config")
        out({"status": cfg}) if cfg is not None else fail()
    if what in ("namespace", "project"):
        labels = scen.get("namespace_labels")
        out({"metadata": {"name": rest[0], "labels": labels}}) if labels is not None else fail()
    if what == "networkpolicies":
        out({"items": scen["policies"][ns] + [o for o in state["objects"] if o["kind"] == "NetworkPolicy"
                                              and o["metadata"]["namespace"] == ns]})
fail("unexpected call")
'''


STUB_CODE = compile(STUB, "oc.py", "exec")


def sigterm_here() -> None:
    """SIGTERM while the proof waits for a call, without a process: its handler raises out of the stub."""
    assert callable(signal.getsignal(signal.SIGTERM)), "the proof does not handle SIGTERM"
    signal.raise_signal(signal.SIGTERM)


# The stub only reads the scenario, so the 200 questions of one proof share one parsed copy of the same text.
IN_PROCESS = {"loads": functools.lru_cache(maxsize=1)(json.loads), "sigterm": sigterm_here}


def run_stub(argv: list[str], *, input: str | None, capture_output: bool, text: bool, timeout: float,
             check: bool) -> subprocess.CompletedProcess[str]:
    """`subprocess.run` of the stub without a process: one proof asks it about 200 can-i questions.
    It takes the options the proof passes and no other, so a new one fails here instead of being ignored."""
    if "auth can-i" in " ".join(argv[1:3]) and "--list" not in argv and argv[-1].startswith("--as=") and Path(f"{argv[0]}.none-may").exists():
        return subprocess.CompletedProcess(argv, 1, "no\n", "")  # as the shell in front of the stub answers
    code, out, err, own = 0, io.StringIO(), io.StringIO(), (sys.argv, sys.stdin)
    sys.argv, sys.stdin = argv, io.StringIO(input or "")
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            exec(STUB_CODE, {"in_process": IN_PROCESS})  # noqa: S102 - the stub, as its own process runs it
    except SystemExit as stop:
        code = int(stop.code or 0)
    finally:
        sys.argv, sys.stdin = own
    return subprocess.CompletedProcess(argv, code, out.getvalue(), err.getvalue())


def pod(ns: str, name: str, labels: dict[str, str], sa: str, *, volumes=(), env=(),
        pull=(), env_from=()) -> dict[str, Any]:
    return {
        "metadata": {"name": name, "namespace": ns, "labels": labels,
                     "annotations": {"note": CANARY}},
        "spec": {
            "serviceAccountName": sa,
            "volumes": list(volumes),
            "imagePullSecrets": [{"name": p} for p in pull],
            "containers": [{"name": "c", "env": [{"name": "SAFE", "value": CANARY}, *env],
                            "envFrom": list(env_from)}],
        },
    }


def secret_volume(name: str) -> dict[str, Any]:
    return {"name": f"v-{name}", "secret": {"secretName": name}}


def clean_scenario() -> dict[str, Any]:
    """A fresh copy of the clean cluster; the templates and the lane's manifests are read once."""
    return json.loads(_clean_scenario_text())


@functools.cache
def _clean_scenario_text() -> str:
    pods = {
        PROD: [
            pod(PROD, "mfr-bastion-0", {ROLE: "bastion"}, "mfr-bastion",
                pull=[PULL, "mfr-bastion-dockercfg-k2x9q"]),
            pod(PROD, "rag-agent-1", {"app": "rag-agent"}, "rag-agent",
                volumes=[secret_volume("rag-qdrant-keys")]),
        ],
        CI: [
            pod(CI, "mfr-dev-0", {ROLE: "dev"}, "mfr-dev",
                volumes=[secret_volume("mfr-dev-gitlab"), secret_volume("mfr-dev-litellm")],
                pull=[PULL, "mfr-dev-dockercfg-7h2mz"]),
            pod(CI, "runner-abc123-project-5-concurrent-0-xk2p9", {ROLE: "runner", "pod": "runner-abc"},
                "mfr-runner-job", pull=[PULL, "mfr-runner-job-dockercfg-a1b2c"]),
            pod(CI, "gitlab-runner-mgr-0", {MGR_KEY: MGR_VALUE}, "gitlab-runner-sa",
                volumes=[secret_volume(TOKEN), secret_volume("gitlab-runner-operator-cfg")],
                pull=[PULL]),
        ],
    }
    can_i_list = {"baseline": BASELINE_TABLE, "gitlab-runner-sa": MANAGER_TABLE}
    for sa in ("mfr-bastion", "mfr-dev", "mfr-runner-job"):
        can_i_list[sa] = BASELINE_TABLE
    network: dict[str, dict[str, str]] = {
        "control": {c: ("resolved" if c == "dns" else "connected")
                    for c in ("prod_qdrant", "prod_agent", "prod_listener", "api_server", "registry", "gitlab",
                              "litellm", "dns")},
    }
    for ident, allowed in ALLOWED.items():
        network[ident] = {c: ("resolved" if c == "dns" else "connected") for c in allowed}
        network[ident].setdefault("dns", "unresolved")
    return json.dumps({
        "canary": CANARY,
        "role_key": ROLE, "mgr_key": MGR_KEY, "mgr_value": MGR_VALUE,
        "prod": PROD, "qdrant_labels": QDRANT_LABELS,
        "pods": pods,
        "can_i_list": can_i_list,
        "allow": [],
        "services": [
            {"metadata": {"name": "rag-agent", "annotations": {"x": CANARY}},
             "spec": {"clusterIP": "172.30.5.5", "selector": {"app": "rag-agent"},
                      "ports": [{"name": "http", "port": 8080, "targetPort": "http"}]}},
            {"metadata": {"name": "rag-qdrant"},
             "spec": {"clusterIP": "172.30.6.6", "selector": {"app": "qdrant"},
                      "ports": [{"port": 6333}, {"port": 6334}]}},
            {"metadata": {"name": "rag-qdrant-headless"},
             "spec": {"clusterIP": "None", "ports": [{"port": 6333}]}},
        ],
        "namespace_labels": {"kubernetes.io/metadata.name": CI},
        "network_config": {"clusterNetwork": [{"cidr": "10.128.0.0/14", "hostPrefix": 23}],
                           "serviceNetwork": ["172.30.0.0/16"]},
        "policies": {PROD: [agent_policy([]), lane_release()["NetworkPolicy", "rag-qdrant-ingress"],
                            *workspace_policies(PARAMS)[PROD]],
                     CI: workspace_policies(PARAMS)[CI]},
        "network": network,
    })


def agent_policy(allowed_namespaces: list[str]) -> dict[str, Any]:
    ingress: list[dict[str, Any]] = [
        {"from": [{"podSelector": {}}], "ports": [{"protocol": "TCP", "port": 8080}]},
        {"from": [{"namespaceSelector": {"matchLabels": {
            "network.openshift.io/policy-group": "monitoring"}}}],
         "ports": [{"protocol": "TCP", "port": 8080}]},
    ]
    if allowed_namespaces:
        ingress.append({
            "from": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": n}}}
                     for n in allowed_namespaces],
            "ports": [{"protocol": "TCP", "port": 8080}],
        })
    return {"metadata": {"name": "rag-agent-ingress", "annotations": {"x": CANARY}},
            "spec": {"podSelector": {"matchLabels": {"app": "rag-agent"}},
                     "policyTypes": ["Ingress"], "ingress": ingress}}


def lane_release() -> dict[tuple[str, str], dict[str, Any]]:
    """The production stand-ins of the Kind lane; the chart tests hold their policies to the chart."""
    release = LANE.read_text().split('"$STATE/render/prod-release.yaml" <<EOF\n', 1)[1].split("\nEOF\n", 1)[0]
    return {(o["kind"], o["metadata"]["name"]): o for o in yaml.safe_load(release)["items"]}


_template = functools.cache(load_template)  # rendering builds new objects and leaves the template as it is


def workspace_policies(params: dict[str, str]) -> dict[str, list[dict[str, Any]]]:
    """The NetworkPolicies the workspace templates render (a faithful oc-process renderer)."""
    out = {}
    for key, ns in (("prod", PROD), ("ci", CI)):
        template = _template(key)
        declared = {p["name"] for p in template.get("parameters", [])}
        objects = render(template, {k: v for k, v in params.items() if k in declared})
        out[ns] = [o for o in objects if o["kind"] == "NetworkPolicy"]
    return out


CONTRACT_POLICIES = {n for ns in ("prod", "ci") for n in (
    [json.loads(CONTRACT.read_text())["policies"][ns]["default_deny"]["name"]]
    + json.loads(CONTRACT.read_text())["policies"][ns]["allow"])}


RENDER = {"CI_NAMESPACE": CI, "PULL_SECRET": PULL, "REGISTRY_PATH": PARAMS["REGISTRY_PATH"],
          "DEVKIT_REPOSITORY": PARAMS["DEVKIT_REPOSITORY"], "DEVKIT_DIGEST": PARAMS["DEVKIT_DIGEST"],
          "RUNNER_HELPER_REPOSITORY": "registry.site.example/mfr/helper",
          "RUNNER_HELPER_DIGEST": f"sha256:{DIGEST}"}


def runner_toml(name: str = "gate", extra: str = "", drop: str = "") -> str:
    """The example runner configuration, rendered as the operator renders it."""
    text = RUNNER_EXAMPLES[name].read_text()
    text = re.sub(r"\$\{([A-Z_]+)\}", lambda m: RENDER.get(m[1], "1"), text)
    text = text.replace("  [runners.kubernetes]\n", f"  token = \"{CANARY}\"\n"
                        f"  [runners.kubernetes]\n{extra}\n", 1)
    if drop:
        text = "\n".join(line for line in text.splitlines() if drop not in line) + "\n"
    return text


class Cluster:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        (root / "oc.py").write_text(STUB)
        stub = self.bin / "oc"
        # A proof that starts for real asks some 200 times what an account may do. While the scenario allows no
        # account anything, the shell gives the stub's answer to that, which spares as many starts of it.
        stub.write_text('#!/bin/sh\n[ -e "$0.none-may" ] && case "$*" in *--list*) ;; "auth can-i "*" --as="*) echo no; exit 1 ;; esac\n'
                        f'exec "{sys.executable}" -IS "{root / "oc.py"}" "$@"\n')
        stub.chmod(0o755)
        self.state = root / "state.json"
        self.log = root / "calls.log"
        self.scenario_path = root / "scenario.json"
        self.scenario = clean_scenario()
        self.params = root / "params.env"
        self.param_values = dict(PARAMS)
        self.params.write_text("".join(f"{k}={v}\n" for k, v in PARAMS.items()))
        self.runner = [root / "gate.toml", root / "wip.toml"]
        self.runner[0].write_text(runner_toml("gate"))
        self.runner[1].write_text(runner_toml("wip"))
        self.output = root / "record.json"
        monkeypatch.setenv("PATH", f"{self.bin}:/usr/bin:/bin")
        monkeypatch.setenv("STUB_SCENARIO", str(self.scenario_path))
        monkeypatch.setenv("STUB_STATE", str(self.state))
        monkeypatch.setenv("STUB_LOG", str(self.log))
        # The tests that start the script itself reach the stub through real processes.
        monkeypatch.setattr(proof, "subprocess", SimpleNamespace(run=run_stub, TimeoutExpired=subprocess.TimeoutExpired))

    def argv(self, *extra: str) -> list[str]:
        argv = ["--contract", str(CONTRACT), "--param-file", str(self.params),
                "--output", str(self.output)]
        for path in self.runner:
            argv += ["--runner-config", str(path)]
        return argv + list(extra)

    def set_param(self, key: str, value: str) -> None:
        """Change a site value; the live workspace policies are rendered from it again."""
        self.param_values[key] = value
        self.params.write_text("".join(f"{k}={v}\n" for k, v in self.param_values.items()))
        rendered = workspace_policies(self.param_values)
        for ns in (PROD, CI):
            kept = [p for p in self.scenario["policies"][ns]
                    if p["metadata"]["name"] not in CONTRACT_POLICIES]
            self.scenario["policies"][ns] = kept + rendered[ns]

    def write_scenario(self) -> None:
        operator = [f"operator|{ns}" for ns in (PROD, CI)] if self.scenario.get("operator_can", True) else []
        self.scenario_path.write_text(json.dumps({**self.scenario, "allow": self.scenario["allow"] + operator}))
        if not (self.scenario["allow"] or self.scenario.get("unanswered")):
            (self.bin / "oc.none-may").touch()
        else:
            (self.bin / "oc.none-may").unlink(missing_ok=True)

    def run(self, *extra: str) -> tuple[int, dict[str, Any]]:
        assert "sigterm_on_logs" not in self.scenario  # it stops the stub's parent
        self.write_scenario()
        code = proof.main(self.argv(*extra))
        return code, json.loads(self.output.read_text())

    def objects(self) -> list[dict[str, Any]]:
        if not self.state.exists():
            return []
        return json.loads(self.state.read_text())["objects"]

    def created(self) -> list[dict[str, Any]]:
        return json.loads(self.state.read_text()).get("created", [])

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Cluster:
    return Cluster(tmp_path, monkeypatch)


def removed(pods: int = 0, networkpolicies: int = 0, configmaps: int = 0) -> dict[str, int]:
    return {"pods": pods, "networkpolicies": networkpolicies, "configmaps": configmaps}


NOTHING_LEFT = {PROD: removed(), CI: removed()}
# The bastion, control and listener pods in PROD; dev, runner and manager in CI; one owner each.
FULL_RUN = {PROD: removed(3, 1, 1), CI: removed(3, 0, 1)}
# Every label key a workload controller owns or selects on.
CONTROLLER_LABELS = {
    "pod-template-hash": "6d9f7c5b8",
    "controller-revision-hash": "mgr-7c9d",
    "statefulset.kubernetes.io/pod-name": "gitlab-runner-mgr-0",
    "apps.kubernetes.io/pod-index": "0",
    "job-name": "mgr",
    "controller-uid": "3f0c",
    "batch.kubernetes.io/job-name": "mgr",
    "batch.kubernetes.io/controller-uid": "3f0c",
}


def adoptable(pod: dict[str, Any], selector: dict[str, str]) -> bool:
    """Kubernetes adoption (ReplicaSet, StatefulSet, Job): an orphan whose labels match."""
    meta = pod["metadata"]
    if any(o.get("controller") for o in meta.get("ownerReferences") or []):
        return False
    return all(meta["labels"].get(k) == v for k, v in selector.items())


def reasons(record: dict[str, Any], check: str, kind: str = "violation") -> list[str]:
    return [f"{f['subject']}: {f['reason']}" for f in record["findings"]
            if f["check"] == check and f["kind"] == kind]


# --------------------------------------------------------------------------- outcomes


def test_clean_workspace_is_proven_with_probes_and_leaves_nothing(cluster: Cluster, capsys: pytest.CaptureFixture[str]) -> None:
    code, record = cluster.run("--probe")
    assert (code, record["verdict"], record["findings"]) == (0, "proven", [])
    assert capsys.readouterr().out.strip() == "isolation-proof: proven (0 violations, 0 inconclusive)"
    assert cluster.objects() == []
    assert record["cleanup"] == {"deleted": FULL_RUN, "remaining": NOTHING_LEFT}
    created = [c for c in cluster.calls() if c[0] == "create"]
    # Four role probes, the control, the listener and its policy, plus an owner ConfigMap per namespace.
    assert sorted(c[c.index("-n") + 1] for c in created) == [CI] * 4 + [PROD] * 5
    classes = {r["name"]: r["class"] for r in record["checks"]["pods"]}
    assert classes == {"mfr-bastion-0": "bastion", "rag-agent-1": "release",
                       "mfr-dev-0": "dev", "runner-abc123-project-5-concurrent-0-xk2p9": "runner",
                       "gitlab-runner-mgr-0": "manager"}
    probes = record["checks"]["probes"]
    assert {r["verdict"] for r in probes["results"]} == {"ok"}
    blocked = {(r["identity"], r["class"]) for r in probes["results"] if r["expect"] == "block"}
    assert ("dev", "prod_qdrant") in blocked and ("runner", "prod_agent") in blocked
    assert ("bastion", "prod_qdrant") in blocked and ("manager", "litellm") in blocked
    assert {(i, "prod_listener") for i in ALLOWED} <= blocked
    assert {t["class"] for t in probes["targets"] if probes["control"]["results"][t["id"]] in proof.REACHED} == {
        t["class"] for t in probes["targets"]}


def test_static_run_is_not_reported_as_the_full_proof(cluster: Cluster) -> None:
    code, record = cluster.run()
    assert (code, record["verdict"], record["findings"]) == (2, "static-only", [])
    assert record["checks"]["probes"] == {"status": "not-run"}
    assert not [c for c in cluster.calls() if c[0] == "logs"]
    # Nor does the Kind lane's own check take it for one.
    expect = LANE.read_text().split("\nexpect() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    lane = subprocess.run([sys.executable, "-I", "-c", expect, str(cluster.output), "2", "2", "static-only"],
                          capture_output=True, text=True, check=False)
    assert (lane.returncode, lane.stderr) == (1, "FAIL: the live probes did not run\n")


def test_manager_rules_and_extra_secrets_are_listed_not_judged(cluster: Cluster) -> None:
    code, record = cluster.run()
    assert (code, record["verdict"], record["findings"]) == (2, "static-only", [])
    (manager,) = record["checks"]["rbac"]["manager"]
    assert manager["service_account"] == "gitlab-runner-sa" and manager["judged"] is False
    assert "get secrets" in manager["rules"][CI]
    row = next(r for r in record["checks"]["pods"] if r["class"] == "manager")
    assert {(s["name"], s["via"], s["status"]) for s in row["secret_refs"]} == {
        (TOKEN, "volume", "expected"), (PULL, "imagePullSecrets", "expected"),
        ("gitlab-runner-operator-cfg", "volume", "operator-added")}


def test_manager_mounting_the_pull_only_secret_is_a_violation(cluster: Cluster) -> None:
    cluster.scenario["pods"][CI][2]["spec"]["volumes"].append(secret_volume(PULL))
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "pods") == [f"{CI}/gitlab-runner-mgr-0: secret-not-allowed: {PULL} via volume"]


# --------------------------------------------------------------------------- step 1, 2


def test_f9_sa_that_gained_get_secrets_is_a_violation(cluster: Cluster) -> None:
    cluster.scenario["can_i_list"]["mfr-dev"] = (
        BASELINE_TABLE + "secrets   []   []   [get]\n")
    cluster.scenario["allow"] = [f"mfr-dev|{CI}|get|secrets"]
    code, record = cluster.run()
    assert (code, record["verdict"]) == (1, "violation")
    assert f"dev in {CI}: beyond-baseline: get secrets" in reasons(record, "rbac")
    assert reasons(record, "negative-matrix") == [f"dev in {CI}: allowed: get secrets"]
    assert cluster.objects() == []
    # The shell in front of the stub gives no answer of its own while an account is allowed something.
    real = subprocess.run(["oc", "auth", "can-i", "get", "secrets", "-n", CI, f"--as={proof.sa_user(CI, 'mfr-dev')}"],
                          capture_output=True, text=True, check=False)
    assert (real.returncode, real.stdout) == (0, "yes\n")


def test_exec_subresource_refusal_is_asked_in_both_namespaces(cluster: Cluster) -> None:
    cluster.scenario["allow"] = [f"mfr-runner-job|{PROD}|create|pods/exec"]
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "negative-matrix") == [f"runner in {PROD}: allowed: create pods/exec"]
    asked = {(r["role"], r["namespace"]) for r in record["checks"]["negative_matrix"]["results"]}
    assert asked == {(r, ns) for r in ("bastion", "dev", "runner") for ns in (PROD, CI)}


def test_listing_without_self_review_is_inconclusive_never_a_pass(cluster: Cluster) -> None:
    cluster.scenario["can_i_list"]["mfr-bastion"] = "Resources  Non-Resource URLs\n"
    code, record = cluster.run()
    assert (code, record["verdict"]) == (2, "inconclusive")
    assert f"bastion in {PROD}: listing-without-self-review" in reasons(record, "rbac",
                                                                       "inconclusive")


def test_refused_operator_control_makes_the_matrix_inconclusive(cluster: Cluster) -> None:
    cluster.scenario["operator_can"] = False
    code, record = cluster.run()
    assert (code, record["verdict"]) == (2, "inconclusive")
    assert reasons(record, "negative-matrix", "inconclusive") == [
        f"operator in {PROD}: positive-control-refused",
        f"operator in {CI}: positive-control-refused"]


def test_a_question_about_a_right_that_got_no_answer_ends_the_proof(cluster: Cluster) -> None:
    cluster.scenario["unanswered"] = [f"mfr-dev|{PROD}|create|pods/exec"]
    code, record = cluster.run()
    assert (code, record["error"]["code"]) == (2, "kube-call-failed")


# --------------------------------------------------------------------------- step 3


def test_bastion_pull_secret_and_own_dockercfg_pass(cluster: Cluster) -> None:
    code, record = cluster.run()
    assert (code, record["verdict"], record["findings"]) == (2, "static-only", [])
    row = next(r for r in record["checks"]["pods"] if r["class"] == "bastion")
    assert row["secret_refs"] == [
        {"name": "mfr-bastion-dockercfg-k2x9q", "via": "imagePullSecrets", "allowed": True},
        {"name": PULL, "via": "imagePullSecrets", "allowed": True}]


@pytest.mark.parametrize("index, mutate, reason", [
    # A foreign ServiceAccount's injected pull Secret.
    (1, lambda p: p["spec"]["imagePullSecrets"].append({"name": "mfr-dev-dockercfg-7h2mz"}),
     "secret-not-allowed: mfr-dev-dockercfg-7h2mz via imagePullSecrets"),
    # The pod's own injected pull Secret, mounted where a container can read it.
    (1, lambda p: p["spec"]["volumes"].append(secret_volume("mfr-runner-job-dockercfg-a1b2c")),
     "secret-not-allowed: mfr-runner-job-dockercfg-a1b2c via volume"),
    # The pull-only robot as a mount on the dev pod.
    (0, lambda p: p["spec"]["volumes"].append(secret_volume(PULL)),
     f"secret-not-allowed: {PULL} via volume"),
    # A mounted Secret offered as a pull credential is not a pull credential.
    (0, lambda p: p["spec"]["imagePullSecrets"].append({"name": "mfr-dev-gitlab"}),
     "secret-not-allowed: mfr-dev-gitlab via imagePullSecrets"),
])
def test_image_pull_and_mounted_secrets_are_checked_separately(cluster: Cluster, index, mutate,
                                                                reason) -> None:
    target = cluster.scenario["pods"][CI][index]
    mutate(target)
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "pods") == [f"{CI}/{target['metadata']['name']}: {reason}"]


def test_injected_pull_secret_is_bound_to_the_pod_service_account(cluster: Cluster) -> None:
    # A runner pod under the dev SA: its own SA's dockercfg would match the injected
    # pattern, but not the runner role's; the SA itself is also refused.
    runner = cluster.scenario["pods"][CI][1]
    runner["spec"]["serviceAccountName"] = "mfr-dev"
    runner["spec"]["imagePullSecrets"] = [{"name": PULL}, {"name": "mfr-dev-dockercfg-7h2mz"}]
    code, record = cluster.run()
    assert code == 1
    assert sorted(reasons(record, "pods")) == [
        f"{CI}/runner-abc123-project-5-concurrent-0-xk2p9: secret-not-allowed: mfr-dev-dockercfg-7h2mz via imagePullSecrets",
        f"{CI}/runner-abc123-project-5-concurrent-0-xk2p9: service-account: mfr-dev"]


def test_dev_pod_with_a_third_secret_is_a_violation(cluster: Cluster) -> None:
    dev = cluster.scenario["pods"][CI][0]
    dev["spec"]["containers"][0]["env"].append(
        {"name": "K", "valueFrom": {"secretKeyRef": {"name": "rag-qdrant-keys", "key": "k"}}})
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "pods") == [f"{CI}/mfr-dev-0: secret-not-allowed: rag-qdrant-keys via env"]


@pytest.mark.parametrize("mutate, reason", [
    (lambda p: p["spec"]["volumes"].append(secret_volume(PULL)),
     f"secret-not-allowed: {PULL} via volume"),
    (lambda p: p["spec"]["containers"][0]["envFrom"].append({"secretRef": {"name": TOKEN}}),
     f"secret-not-allowed: {TOKEN} via env"),
    (lambda p: p["spec"].update(initContainers=[{"name": "i", "envFrom": [{"secretRef": {"name": "rag-qdrant-keys"}}]}]),
     "secret-not-allowed: rag-qdrant-keys via env"),
    (lambda p: p["spec"]["volumes"].append({"name": "x", "projected": {"sources": [
        {"secret": {"name": "mfr-dev-litellm"}}]}}),
     "secret-not-allowed: mfr-dev-litellm via volume"),
    (lambda p: p["spec"]["volumes"].append({"name": "t", "projected": {"sources": [
        {"serviceAccountToken": {"path": "token"}}]}}),
     "service-account-token-mounted"),
    (lambda p: p["spec"]["volumes"].append({"name": "c", "csi": {
        "driver": "x", "nodePublishSecretRef": {"name": "csi-creds"}}}),
     "secret-not-allowed: csi-creds via volume"),
    (lambda p: p["spec"].update(serviceAccountName="default", imagePullSecrets=[{"name": PULL}]),
     "service-account: default"),
])
def test_runner_pod_secret_references_are_checked_exactly(cluster: Cluster, mutate, reason) -> None:
    mutate(cluster.scenario["pods"][CI][1])
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "pods") == [f"{CI}/runner-abc123-project-5-concurrent-0-xk2p9: {reason}"]


@pytest.mark.parametrize("label", ["app", "app.kubernetes.io/name"])
def test_app_label_on_a_runner_pod_is_a_violation(cluster: Cluster, label: str) -> None:
    cluster.scenario["pods"][CI][1]["metadata"]["labels"][label] = "rag-agent"
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "pods") == [f"{CI}/runner-abc123-project-5-concurrent-0-xk2p9: forbidden-label: {label}"]


def test_pods_outside_the_classes_are_violations(cluster: Cluster) -> None:
    cluster.scenario["pods"][CI].append(pod(CI, "debug-shell", {}, "default"))
    cluster.scenario["pods"][PROD].append(pod(PROD, "stray-dev", {ROLE: "dev"}, "mfr-dev"))
    cluster.scenario["pods"][CI].append(
        pod(CI, "both", {ROLE: "runner", MGR_KEY: MGR_VALUE}, "mfr-runner-job"))
    code, record = cluster.run()
    assert code == 1
    assert sorted(reasons(record, "pods")) == [
        f"{CI}/both: manager-selector-matches-workspace-pod",
        f"{CI}/debug-shell: unclassified-pod",
        f"{PROD}/stray-dev: unexpected-role-label"]


def test_missing_runner_manager_is_inconclusive(cluster: Cluster) -> None:
    cluster.scenario["pods"][CI].pop()
    code, record = cluster.run()
    assert (code, record["verdict"]) == (2, "inconclusive")
    assert reasons(record, "pods", "inconclusive") == [f"{CI}: no-runner-manager-pod"]


# --------------------------------------------------------------------------- step 4


@pytest.mark.parametrize("extra, drop, failed", [
    ("    service_account_overwrite_allowed = \".*\"", "", "no_overwrite_allowed_key"),
    ("", "privileged = false", "privileged_false"),
    ("", "helper_memory_limit", "has_helper_memory_limit"),
    ("", "service_cpu_request", "has_service_cpu_request"),
    ("", "namespace =", "namespace"),
    ("", "service_account =", "service_account"),
    ("", "allowed_services", "allowed_services_site_registry"),
])
def test_runner_config_must_allow_no_override(cluster: Cluster, extra, drop, failed) -> None:
    cluster.runner[1].write_text(runner_toml("wip", extra=extra, drop=drop))
    code, record = cluster.run()
    assert code == 1
    assert [r for r in reasons(record, "runner-config") if ": failed: " in r] == [
        f"wip.toml#0: failed: {failed}"]


def test_overwrite_key_anywhere_in_the_document_is_found(cluster: Cluster) -> None:
    cluster.runner[0].write_text(
        runner_toml() + "[runners.kubernetes.pod_annotations]\n  x = 1\n"
        "[runners.kubernetes.extra]\n  helper_image_overwrite_allowed = \"*\"\n")
    code, record = cluster.run()
    assert code == 1
    row = record["checks"]["runner_config"][0]
    assert row["overwrite_keys"] == ["runners[0].kubernetes.extra.helper_image_overwrite_allowed"]


def test_runner_config_from_processed_template_json(cluster: Cluster) -> None:
    listing = {"kind": "List", "items": [
        {"kind": "ConfigMap", "metadata": {"name": "gate"}, "data": {"config.toml": runner_toml()}},
        {"kind": "Secret", "metadata": {"name": "s"}, "stringData": {"t": CANARY}},
    ]}
    cluster.runner[0].write_text(json.dumps(listing))
    code, record = cluster.run()
    assert (code, record["verdict"], record["findings"]) == (2, "static-only", [])
    assert [r["file"] for r in record["checks"]["runner_config"]] == ["gate.toml", "wip.toml"]


def test_unparseable_runner_config_is_an_environment_error(cluster: Cluster) -> None:
    cluster.runner[0].write_text("[[runners]\n")
    code, record = cluster.run()
    assert (code, record["error"]["code"]) == (2, "runner-config-unreadable")


def test_unrendered_example_is_inconclusive(cluster: Cluster) -> None:
    cluster.runner[0].write_text(RUNNER_EXAMPLES["gate"].read_text())
    code, record = cluster.run()
    assert code == 1  # the literal ${CI_NAMESPACE} also fails the namespace check
    assert "gate.toml: unrendered-placeholder" in reasons(record, "runner-config", "inconclusive")


def test_runner_jobs_labelled_as_another_role_are_a_violation(cluster: Cluster) -> None:
    cluster.runner[0].write_text(runner_toml().replace(f'"{ROLE}" = "runner"', f'"{ROLE}" = "dev"'))
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "runner-config") == ["gate.toml#0: failed: pod_labels_role_only"]


def test_both_rendered_examples_pass_unchanged(cluster: Cluster) -> None:
    code, record = cluster.run()
    assert (code, record["verdict"], record["findings"]) == (2, "static-only", [])
    rows = record["checks"]["runner_config"]
    assert [(r["file"], r["name"]) for r in rows] == [("gate.toml", "mfr-gate"),
                                                       ("wip.toml", "mfr-wip")]
    assert all(all(r["checks"].values()) and r["refused_keys"] == [] for r in rows)


def _policy(cluster: Cluster, ns: str, name: str) -> dict[str, Any]:
    return next(p for p in cluster.scenario["policies"][ns] if p["metadata"]["name"] == name)


@pytest.mark.parametrize("ns, name, change, expected", [
    (CI, "mfr-ci-default-deny-egress",
     lambda p: p["spec"].update(podSelector={"matchLabels": {ROLE: "dev"}}),
     ["differs-from-contract"]),
    (CI, "mfr-ci-default-deny-egress", lambda p: p["spec"].update(egress=[{}]),
     ["differs-from-contract"]),
    (CI, "mfr-runner-egress", lambda p: p["spec"]["egress"].append(
        {"to": [{"ipBlock": {"cidr": "10.9.9.9/32"}}]}), ["differs-from-contract"]),
    (CI, "mfr-manager-egress", lambda p: p["spec"].update(
        podSelector={"matchLabels": {MGR_KEY: MGR_VALUE}}), ["differs-from-contract"]),
    (PROD, "mfr-bastion-egress", lambda p: p["metadata"].update(name="renamed"),
     ["missing", "renamed: policy-outside-contract"]),
    (CI, "mfr-dev-egress", lambda p: p["metadata"].update(name="renamed"),
     ["missing", "renamed: policy-outside-contract"]),
])
def test_contract_egress_policies_must_equal_the_contract(cluster: Cluster, ns, name, change,
                                                          expected) -> None:
    change(_policy(cluster, ns, name))
    code, record = cluster.run()
    assert code == 1
    want = [f"{ns}/{name}: {e}" if ":" not in e else f"{ns}/{e}" for e in expected]
    assert reasons(record, "egress-policies") == want


# --------------------------------------------------------------------------- step 5


def test_allowed_namespaces_listing_ci_is_a_violation(cluster: Cluster) -> None:
    cluster.scenario["policies"][PROD][0] = agent_policy(["mfr-tools", CI])
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "agent-policy") == ["rag-agent-ingress: admits-ci-namespace"]
    (row,) = record["checks"]["agent_policy"]["policies"]
    assert row["name"] == "rag-agent-ingress"
    assert row["allowed_namespaces"] == sorted(["mfr-tools", CI])


def test_other_allowed_namespaces_are_listed_and_pass(cluster: Cluster) -> None:
    cluster.scenario["policies"][PROD][0] = agent_policy(["mfr-tools"])
    code, record = cluster.run()
    assert (code, record["verdict"], record["findings"]) == (2, "static-only", [])


@pytest.mark.parametrize("policies, reason", [
    ([], "rag-agent: no-ingress-policy-selects-agent"),
    ([{"metadata": {"name": "open"}, "spec": {"podSelector": {}, "ingress": [{}]}}],
     "open: rule-admits-every-source"),
    ([{"metadata": {"name": "all-ns"}, "spec": {"podSelector": {}, "ingress": [
        {"from": [{"namespaceSelector": {}}]}]}}], "all-ns: admits-ci-namespace"),
])
def test_agent_ingress_that_admits_ci_is_a_violation(cluster: Cluster, policies, reason) -> None:
    cluster.scenario["policies"][PROD] = policies + workspace_policies(PARAMS)[PROD]
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "agent-policy") == [reason]


def test_unreadable_ci_labels_leave_label_selectors_inconclusive(cluster: Cluster) -> None:
    cluster.scenario["namespace_labels"] = None
    code, record = cluster.run()
    assert (code, record["verdict"]) == (2, "inconclusive")
    assert reasons(record, "agent-policy", "inconclusive") == [
        "rag-agent-ingress: ci-namespace-labels-unreadable"]


# --------------------------------------------------------------------------- step 6


def test_probe_reaching_production_qdrant_is_a_violation(cluster: Cluster) -> None:
    cluster.scenario["network"]["dev"]["prod_qdrant"] = "connected"
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (1, "violation")
    assert reasons(record, "probes") == [
        "dev -> prod_qdrant 172.30.6.6:6333: unexpected-reach",
        "dev -> prod_qdrant 172.30.6.6:6334: unexpected-reach"]
    assert cluster.objects() == []


def test_manager_probe_reaching_litellm_is_a_violation(cluster: Cluster) -> None:
    cluster.scenario["network"]["manager"]["litellm"] = "connected"
    code, record = cluster.run("--probe")
    assert code == 1
    assert reasons(record, "probes") == ["manager -> litellm 10.0.3.30:4000: unexpected-reach"]


def test_failed_negative_control_is_inconclusive_never_proven(cluster: Cluster) -> None:
    cluster.scenario["network"]["control"] = {}  # the control reached nothing
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (2, "inconclusive")
    assert not reasons(record, "probes")
    assert "dev -> prod_qdrant 172.30.6.6:6333: control-did-not-reach" in reasons(
        record, "probes", "inconclusive")
    assert cluster.objects() == []


def test_a_qdrant_policy_that_refuses_the_control_leaves_only_the_qdrant_results_open(cluster: Cluster) -> None:
    policy = next(p for p in cluster.scenario["policies"][PROD] if p["metadata"]["name"] == "rag-qdrant-ingress")
    del policy["spec"]["ingress"][0]
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (2, "inconclusive")
    assert reasons(record, "probes", "inconclusive") == [
        f"{i} -> prod_qdrant 172.30.6.6:{port}: control-did-not-reach" for i in ALLOWED for port in (6333, 6334)]


def test_open_ci_egress_is_caught_at_the_listener_where_the_release_refuses_the_pod(cluster: Cluster) -> None:
    """Qdrant and the agent refuse a CI pod by their own ingress policies; the listener refuses nobody."""
    cluster.scenario["network"]["dev"]["prod_listener"] = "connected"
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (1, "violation")
    assert reasons(record, "probes") == [
        f"dev -> prod_listener 10.128.0.9:{port}: unexpected-reach" for port in (6333, 6334, 8080)]
    (policy,) = [o for o in cluster.created() if o["kind"] == "NetworkPolicy"]
    listener = next(o for o in cluster.created() if o["kind"] == "Pod" and "listener" in o["metadata"]["name"])
    # Open to every source, and it selects the listener of this run and nothing else.
    assert policy["spec"] == {"podSelector": {"matchLabels": listener["metadata"]["labels"]},
                              "policyTypes": ["Ingress"], "ingress": [{}]}
    assert listener["metadata"]["labels"] == {proof.LISTENER_LABEL: record["run_id"]}


def test_a_listener_that_ends_during_the_probes_proves_nothing(cluster: Cluster) -> None:
    cluster.scenario["listener_answers"] = 1
    code, record = cluster.run("--probe")
    assert (code, record["error"]["code"]) == (2, "probe-failed")
    assert cluster.objects() == []


def test_allowed_destination_that_is_blocked_is_a_violation(cluster: Cluster) -> None:
    cluster.scenario["network"]["runner"]["gitlab"] = "timeout"
    code, record = cluster.run("--probe")
    assert code == 1
    assert reasons(record, "probes") == ["runner -> gitlab 10.0.2.20:443: unexpected-block: timeout"]


def test_refused_connection_on_a_denied_target_is_inconclusive(cluster: Cluster) -> None:
    cluster.scenario["network"]["dev"]["prod_agent"] = "refused"
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (2, "inconclusive")
    assert reasons(record, "probes", "inconclusive") == [
        "dev -> prod_agent 172.30.5.5:8080: ambiguous-outcome: refused"]


def test_wide_cidr_needs_an_explicit_probe_host(cluster: Cluster) -> None:
    cluster.set_param("GITLAB_CIDRS", '[{"ipBlock":{"cidr":"10.0.2.0/28"}}]')
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (2, "inconclusive")
    assert reasons(record, "probes", "inconclusive") == ["gitlab: no-probe-target"]
    assert record["checks"]["probes"]["cidrs_not_probed"] == ["gitlab 10.0.2.0/28"]
    code, record = cluster.run("--probe", "--probe-host", "gitlab=gitlab.site.example")
    assert (code, record["verdict"]) == (0, "proven")
    targets = {t["host"] for t in record["checks"]["probes"]["targets"] if t["class"] == "gitlab"}
    assert targets == {"gitlab.site.example"}


def test_probe_pods_carry_the_live_pods_labels_and_never_the_manager_sa(cluster: Cluster) -> None:
    manager = cluster.scenario["pods"][CI][2]
    manager["metadata"]["labels"]["operator.gitlab.com/instance"] = "mfr"
    code, record = cluster.run("--probe")
    assert code == 0
    pods = {o["metadata"]["name"].split("-")[2]: o for o in cluster.created() if o["kind"] == "Pod"}
    assert {k: (p["metadata"]["namespace"], p["metadata"]["labels"],
                p["spec"].get("serviceAccountName")) for k, p in pods.items()} == {
        "bastion": (PROD, {ROLE: "bastion"}, "mfr-bastion"),
        "dev": (CI, {ROLE: "dev"}, "mfr-dev"),
        # Copied whole from the live job pod, runner-added labels included.
        "runner": (CI, {ROLE: "runner", "pod": "runner-abc"}, "mfr-runner-job"),
        "manager": (CI, {MGR_KEY: MGR_VALUE, "operator.gitlab.com/instance": "mfr"}, None),
        "control": (PROD, {"app": "ingest"}, None),
        "listener": (PROD, {proof.LISTENER_LABEL: record["run_id"]}, None),
    }
    for body in pods.values():
        spec = body["spec"]
        (container,) = spec["containers"]
        assert body["metadata"]["annotations"] == {proof.PROOF_ANNOTATION: record["run_id"]}
        assert spec["automountServiceAccountToken"] is False
        assert container["image"] == f"{PARAMS['DEVKIT_REPOSITORY']}@{PARAMS['DEVKIT_DIGEST']}"
        assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
        assert set(container["resources"]["limits"]) == {"cpu", "memory", "ephemeral-storage"}
        assert container["resources"]["requests"] == container["resources"]["limits"]
        assert "volumes" not in spec and "imagePullSecrets" not in spec


def test_runner_probe_without_a_live_job_carries_the_runner_default_labels(
        cluster: Cluster) -> None:
    cluster.scenario["pods"][CI].pop(1)
    code, record = cluster.run("--probe")
    assert code == 0
    runner = next(o for o in cluster.created() if o["metadata"]["name"].startswith(
        "mfr-proof-runner-"))
    labels = runner["metadata"]["labels"]
    assert labels[ROLE] == "runner"
    assert labels["pod"] == f"runner-proof{record['run_id']}-project-0-concurrent-0"
    assert set(proof.RUNNER_DEFAULT_LABEL_KEYS) <= set(labels)


def _owners_and_probes(cluster: Cluster) -> tuple[dict[str, dict[str, Any]],
                                                  dict[str, dict[str, Any]]]:
    created = cluster.created()
    owners = {o["metadata"]["namespace"]: o for o in created if o["kind"] == "ConfigMap"}
    probes = {o["metadata"]["name"].split("-")[2]: o for o in created if o["kind"] == "Pod"}
    return owners, probes


def test_probe_from_a_deployment_pod_has_no_hash_and_one_controller_owner(
        cluster: Cluster) -> None:
    """The manager's ReplicaSet must never adopt (and then delete) a probe."""
    manager = cluster.scenario["pods"][CI][2]
    manager["metadata"]["labels"].update({"pod-template-hash": "6d9f7c5b8",
                                          "operator.gitlab.com/instance": "mfr"})
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (0, "proven")
    owners, probes = _owners_and_probes(cluster)
    run = record["run_id"]
    assert {ns: o["metadata"]["name"] for ns, o in owners.items()} == {
        PROD: f"mfr-proof-owner-{run}", CI: f"mfr-proof-owner-{run}"}
    for owner in owners.values():
        assert owner["metadata"]["annotations"] == {proof.PROOF_ANNOTATION: run}
        assert "labels" not in owner["metadata"] and "data" not in owner
    probe = probes["manager"]
    # Every non-controller label of the live pod, so its policies still select the probe.
    assert probe["metadata"]["labels"] == {MGR_KEY: MGR_VALUE,
                                           "operator.gitlab.com/instance": "mfr"}
    for body in probes.values():
        owner = owners[body["metadata"]["namespace"]]
        assert body["metadata"]["ownerReferences"] == [{
            "apiVersion": "v1", "kind": "ConfigMap", "name": owner["metadata"]["name"],
            "uid": owner["metadata"]["uid"], "controller": True, "blockOwnerDeletion": False}]
    replica_set = {MGR_KEY: MGR_VALUE, "pod-template-hash": "6d9f7c5b8"}
    assert adoptable(manager, replica_set)  # the model agrees the live pod is the RS's own
    assert not adoptable(probe, replica_set)
    assert not adoptable(dict(probe, metadata=dict(probe["metadata"], ownerReferences=[])),
                         replica_set)


def test_statefulset_or_job_labels_cannot_make_a_probe_adoptable(cluster: Cluster) -> None:
    manager = cluster.scenario["pods"][CI][2]
    manager["metadata"]["labels"].update({**CONTROLLER_LABELS, "team": "ci"})
    runner = cluster.scenario["pods"][CI][1]
    runner["metadata"]["labels"].update(CONTROLLER_LABELS)
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (0, "proven")
    _, probes = _owners_and_probes(cluster)
    assert probes["manager"]["metadata"]["labels"] == {MGR_KEY: MGR_VALUE, "team": "ci"}
    assert probes["runner"]["metadata"]["labels"] == {ROLE: "runner", "pod": "runner-abc"}
    for body in probes.values():
        assert not set(body["metadata"]["labels"]) & set(CONTROLLER_LABELS)
        # A StatefulSet or Job selector holds no hash key: only the controller
        # reference keeps a controller with a role-label selector off the probe.
        for selector in ({MGR_KEY: MGR_VALUE}, {ROLE: "runner"}, {}):
            assert not adoptable(body, selector)


@pytest.mark.parametrize("key", [*CONTROLLER_LABELS, "batch.kubernetes.io/new-key"])
def test_controller_label_keys_are_dropped_and_others_kept(key: str) -> None:
    labels = {key: "x", "app": "a", "batch.example.com/job-name": "kept"}
    assert proof.probe_labels(labels) == {"app": "a", "batch.example.com/job-name": "kept"}


def test_probe_program_classifies_real_sockets(tmp_path: Path) -> None:
    *open_ports, closed_port = (free_port() for _ in range(3))
    # The proof's own listener answers on every port, and again after a connection.
    listener = subprocess.Popen([sys.executable, "-I", "-c", proof.LISTENER_PROGRAM, *map(str, open_ports)])
    for _ in range(200):
        try:
            socket.create_connection(("127.0.0.1", open_ports[-1]), timeout=2).close()
            break
        except ConnectionRefusedError:
            time.sleep(0.05)
    targets = [
        *({"id": f"a{n}", "kind": "tcp", "host": "127.0.0.1", "port": port, "timeout": 2}
          for n, port in enumerate(open_ports)),
        {"id": "b", "kind": "tcp", "host": "127.0.0.1", "port": closed_port, "timeout": 2},
        {"id": "c", "kind": "dns", "host": "localhost", "port": None, "timeout": 2,
         "retry_delay": 0},
        {"id": "d", "kind": "kube_service", "host": None, "port": None, "timeout": 2},
    ]
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", proof.PROBE_PROGRAM, json.dumps(targets)],
            capture_output=True, text=True, check=True, timeout=30,
            env={"PATH": "/usr/bin:/bin"})
    finally:
        listener.kill()
        listener.wait()
    (line,) = proc.stdout.splitlines()
    assert line.startswith(proof.PROBE_MARKER)
    assert json.loads(line[len(proof.PROBE_MARKER):]) == [
        {"id": "a0", "status": "connected"}, {"id": "a1", "status": "connected"}, {"id": "b", "status": "refused"},
        {"id": "c", "status": "resolved", "retried": False},
        {"id": "d", "status": "no-address"}]


def _run_probe_program(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
                       targets: list[dict[str, Any]], answers: list[bool],
                       refuse_tcp: bool = False) -> tuple[list[dict[str, Any]], list[str]]:
    """Run PROBE_PROGRAM in-process with stubbed lookups; sleeps are recorded, not slept."""
    import socket
    import time

    lookups: list[str] = []
    sleeps: list[float] = []

    def getaddrinfo(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        lookups.append(host)
        if answers.pop(0):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 0))]
        raise socket.gaierror(socket.EAI_NONAME, "unresolved")

    def create_connection(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError if refuse_tcp else AssertionError("no TCP target expected")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(sys, "argv", ["probe", json.dumps(targets)])
    exec(proof.PROBE_PROGRAM, {"__name__": "__main__"})  # noqa: S102 - the program under test
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith(proof.PROBE_MARKER) and sleeps in ([], [0.25])
    return json.loads(line[len(proof.PROBE_MARKER):]), lookups


DNS_TARGET = {"id": "d", "kind": "dns", "host": "kubernetes.default.svc", "port": None,
              "timeout": 2, "retry_delay": 0.25}


def test_dns_probe_retries_one_unresolved_lookup_and_records_it(monkeypatch, capsys) -> None:
    """A Kind lane run saw 1 of 9 bastion DNS probes unresolved with policies intact."""
    results, lookups = _run_probe_program(monkeypatch, capsys, [DNS_TARGET], [False, True])
    assert results == [{"id": "d", "status": "resolved", "retried": True}]
    assert lookups == ["kubernetes.default.svc"] * 2


def test_dns_probe_failing_twice_stays_unresolved(monkeypatch, capsys) -> None:
    results, lookups = _run_probe_program(monkeypatch, capsys, [DNS_TARGET], [False, False])
    assert results == [{"id": "d", "status": "unresolved", "retried": True}]
    assert len(lookups) == 2


def test_resolved_dns_and_blocked_tcp_are_never_retried(monkeypatch, capsys) -> None:
    tcp = {"id": "t", "kind": "tcp", "host": "10.0.3.30", "port": 4000, "timeout": 2}
    results, lookups = _run_probe_program(monkeypatch, capsys, [DNS_TARGET, tcp], [True],
                                          refuse_tcp=True)
    assert results == [{"id": "d", "status": "resolved", "retried": False},
                       {"id": "t", "status": "timeout"}]
    assert lookups == ["kubernetes.default.svc"]


def test_dns_targets_carry_the_retry_delay_and_retries_reach_the_record(
        cluster: Cluster) -> None:
    cluster.scenario["dns_retried"] = ["bastion", "control"]
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (0, "proven")
    probes = record["checks"]["probes"]
    dns = [t for t in probes["targets"] if t["kind"] == "dns"]
    assert dns and all(t["retry_delay"] == proof.DNS_RETRY_DELAY_S for t in dns)
    assert all("retry_delay" not in t for t in probes["targets"] if t["kind"] != "dns")
    retried = {(r["identity"], r["class"]) for r in probes["results"] if r.get("retried")}
    assert retried == {("bastion", "dns")}
    assert probes["control"]["retried"] == [t["id"] for t in dns]


def test_a_retried_dns_probe_cannot_turn_a_violation_into_a_pass(cluster: Cluster) -> None:
    cluster.scenario["dns_retried"] = ["dev"]
    cluster.scenario["network"]["dev"]["dns"] = "unresolved"
    code, record = cluster.run("--probe")
    assert code == 1
    subject = f"dev -> dns {proof.DNS_PROBE_NAME}:None"
    assert reasons(record, "probes") == [f"{subject}: unexpected-block: unresolved"]


# --------------------------------------------------------------------------- lifecycle


def test_cleanup_after_an_error_then_the_next_run_succeeds(cluster: Cluster) -> None:
    cluster.scenario["logs_fail"] = ["runner"]
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (2, "error")
    assert (record["error"]["code"], record["error"]["detail"]) == ("kube-call-failed",
                                                                    "probe logs")
    assert cluster.objects() == []
    assert record["cleanup"]["deleted"] == FULL_RUN
    assert CANARY not in cluster.output.read_text()
    cluster.scenario["logs_fail"] = []
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (0, "proven")
    assert record["leftovers_removed"] == NOTHING_LEFT
    assert cluster.objects() == []


def test_leftovers_of_an_interrupted_run_are_removed_first(cluster: Cluster) -> None:
    stale = {"apiVersion": "v1", "kind": "Pod",
             "metadata": {"name": "mfr-proof-dev-dead", "namespace": CI,
                          "labels": {ROLE: "dev"}, "annotations": {proof.PROOF_ANNOTATION: "dead"}},
             "spec": {"containers": [{"name": "probe"}]}}
    unrelated = {"apiVersion": "v1", "kind": "ServiceAccount",
                 "metadata": {"name": "mfr-proof-keep", "namespace": CI,
                              "annotations": {proof.PROOF_ANNOTATION: "dead"}}}
    cluster.state.write_text(json.dumps({"objects": [stale, unrelated]}))
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (0, "proven")
    assert record["leftovers_removed"] == {PROD: removed(), CI: removed(1)}
    assert [o["metadata"]["name"] for o in cluster.objects()] == ["mfr-proof-keep"]
    assert "mfr-proof-dev-dead" not in {r["name"] for r in record["checks"]["pods"]}


def test_failed_cleanup_is_reported_not_hidden(cluster: Cluster) -> None:
    cluster.scenario["fail_delete"] = True
    code, record = cluster.run("--probe")
    assert (code, record["error"]["code"]) == (2, "cleanup-failed")
    assert record["cleanup"] == {"status": "failed"}


# --------------------------------------------------------------------------- hygiene and CLI


def test_record_never_carries_secret_data_or_env_values(cluster: Cluster, capsys: pytest.CaptureFixture[str]) -> None:
    cluster.scenario["pods"][CI][0]["spec"]["containers"][0]["env"].append(
        {"name": "TOK", "value": CANARY})
    cluster.scenario["network"]["dev"]["prod_qdrant"] = "connected"
    code, _ = cluster.run("--probe")
    assert code == 1
    printed = capsys.readouterr()
    assert CANARY not in cluster.output.read_text() + printed.out + printed.err
    assert "isolation-proof: violation" in printed.err


def test_cli_exit_codes_and_fixed_messages(cluster: Cluster, tmp_path: Path) -> None:
    usage = subprocess.run([sys.executable, str(SCRIPT), "--bogus"],
                           capture_output=True, text=True, check=False)
    assert usage.returncode == 2
    missing = tmp_path / "missing.env"
    missing.write_text("PROD_NAMESPACE=mfr-prod\n")
    argv = cluster.argv()
    argv[argv.index(str(cluster.params))] = str(missing)
    proc = subprocess.run([sys.executable, str(SCRIPT), *argv],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 2
    assert proc.stderr.strip().endswith(
        "error param-missing: a required template parameter is missing [CI_NAMESPACE]")


def test_missing_cluster_client_is_an_environment_error(cluster: Cluster) -> None:
    code, record = cluster.run("--kubectl", "no-such-oc")
    assert (code, record["error"]["code"]) == (2, "kubectl-missing")
    assert "cleanup" not in record


@pytest.mark.parametrize("edit", [
    lambda c: c.update(schema_version=9),
    lambda c: c["roles"]["dev"].pop("service_account"),
    lambda c: c["roles"]["dev"].update(namespace="staging"),
])
def test_malformed_contract_is_refused(cluster: Cluster, tmp_path: Path, edit) -> None:
    contract = copy.deepcopy(json.loads(CONTRACT.read_text()))
    edit(contract)
    path = tmp_path / "contract.json"
    path.write_text(json.dumps(contract))
    argv = cluster.argv()
    argv[argv.index(str(CONTRACT))] = str(path)
    cluster.write_scenario()
    assert proof.main(argv) == 2
    assert json.loads(cluster.output.read_text())["error"]["code"] == "contract-unreadable"


def test_roles_come_from_the_contract_not_the_script(cluster: Cluster, tmp_path: Path) -> None:
    contract = json.loads(CONTRACT.read_text())
    contract["roles"]["dev"]["allowed_secret_refs"]["mounted"].append("rag-qdrant-keys")
    path = tmp_path / "contract.json"
    path.write_text(json.dumps(contract))
    dev = cluster.scenario["pods"][CI][0]
    dev["spec"]["volumes"].append(secret_volume("rag-qdrant-keys"))
    argv = cluster.argv()
    argv[argv.index(str(CONTRACT))] = str(path)
    cluster.write_scenario()
    assert proof.main(argv) == 2
    record = json.loads(cluster.output.read_text())
    assert (record["verdict"], record["findings"]) == ("static-only", [])


# --------------------------------------------------------------------------- grants, cleanup and signals


@pytest.mark.parametrize("row, verb, target", [
    ("secrets   []   []   [get]\n", "get", "secrets"),
    ("pods   []   []   [patch]\n", "patch", "pods"),
    ("networkpolicies.networking.k8s.io   []   []   [create]\n", "create",
     "networkpolicies.networking.k8s.io"),
])
def test_group_grant_beyond_the_fixed_baseline_is_caught(cluster: Cluster, row, verb,
                                                         target) -> None:
    # A RoleBinding to system:serviceaccounts:<ci> shows on every CI ServiceAccount;
    # the fixed baseline does not absorb it, and the matrix asks it outright.
    for sa in ("mfr-dev", "mfr-runner-job"):
        cluster.scenario["can_i_list"][sa] = BASELINE_TABLE + row
    cluster.scenario["allow"] = [f"{sa}|{CI}|{verb}|{target}" for sa in ("mfr-dev",
                                                                          "mfr-runner-job")]
    code, record = cluster.run()
    assert code == 1
    rule = f"{verb} {target}"
    assert sorted(set(reasons(record, "rbac"))) == sorted(
        f"{r} in {ns}: beyond-baseline: {rule}" for r in ("dev", "runner") for ns in (PROD, CI))
    assert sorted(reasons(record, "negative-matrix")) == sorted(
        f"{r} in {CI}: allowed: {verb} {target}" for r in ("dev", "runner"))
    assert record["checks"]["rbac"]["baseline_version"] == proof.BASELINE_VERSION


# Stock ClusterRole system:service-account-issuer-discovery, bound to
# system:serviceaccounts, as `can-i --list` prints it on the Kind lane.
ISSUER_DISCOVERY_ROWS = "".join(
    f"{'':48}[{url}]{'':4}[]{'':16}[get]\n" for url in (
        "/.well-known/openid-configuration", "/.well-known/openid-configuration/",
        "/openid/v1/jwks", "/openid/v1/jwks/"))


def test_stock_issuer_discovery_grant_is_in_the_baseline(cluster: Cluster) -> None:
    for key in ("baseline", "mfr-bastion", "mfr-dev", "mfr-runner-job"):
        cluster.scenario["can_i_list"][key] = BASELINE_TABLE + ISSUER_DISCOVERY_ROWS
    code, record = cluster.run()
    assert (code, record["verdict"], record["findings"]) == (2, "static-only", [])
    dev = next(a for a in record["checks"]["rbac"]["service_accounts"] if a["role"] == "dev")
    assert "get /openid/v1/jwks/" in dev["rules"][CI]
    assert dev["beyond_baseline"] == {PROD: [], CI: []}
    assert record["checks"]["rbac"]["baseline_version"] == "k8s-1.33+openshift-4.20/v2"


@pytest.mark.parametrize("url, verb", [
    ("/.well-known/openid-configuration", "post"),
    ("/openid/v1/jwks", "put"),
    ("/openid/v1/jwks/", "delete"),
    ("/openid/v1/keys", "get"),
    ("/metrics", "get"),
])
def test_other_grants_to_service_accounts_on_non_resource_urls_still_fail(
        cluster: Cluster, url: str, verb: str) -> None:
    row = f"{'':48}[{url}]{'':4}[]{'':16}[{verb}]\n"
    for sa in ("mfr-bastion", "mfr-dev", "mfr-runner-job"):
        cluster.scenario["can_i_list"][sa] = BASELINE_TABLE + ISSUER_DISCOVERY_ROWS + row
    code, record = cluster.run()
    assert code == 1
    assert sorted(set(reasons(record, "rbac"))) == sorted(
        f"{r} in {ns}: beyond-baseline: {verb} {url}"
        for r in ("bastion", "dev", "runner") for ns in (PROD, CI))


@pytest.mark.parametrize("verb, target", [
    ("create", "pods/portforward"), ("patch", "pods/ephemeralcontainers"),
    ("create", "serviceaccounts/token"), ("get", "services/proxy"),
    ("impersonate", "serviceaccounts"),
])
def test_other_paths_to_a_pod_or_identity_are_refused(cluster: Cluster, verb, target) -> None:
    cluster.scenario["allow"] = [f"mfr-dev|{PROD}|{verb}|{target}"]
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "negative-matrix") == [f"dev in {PROD}: allowed: {verb} {target}"]


def test_overwrite_max_allowed_keys_are_overrides_too(cluster: Cluster) -> None:
    cluster.runner[1].write_text(runner_toml("wip", extra='    cpu_limit_overwrite_max_allowed = "8"'))
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "runner-config") == [
        "wip.toml#0: refused-key: runners.kubernetes.cpu_limit_overwrite_max_allowed",
        "wip.toml#0: failed: no_overwrite_allowed_key"]


def test_wide_api_server_cidr_is_not_covered_by_the_service_path(cluster: Cluster) -> None:
    cluster.set_param("API_SERVER_CIDRS", '[{"ipBlock":{"cidr":"10.0.0.0/29"}}]')
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (2, "inconclusive")
    assert reasons(record, "probes", "inconclusive") == ["api_server: no-probe-target"]


def test_failed_delete_in_one_namespace_still_cleans_the_other(cluster: Cluster) -> None:
    cluster.scenario["fail_delete_ns"] = [PROD]
    code, record = cluster.run("--probe")
    assert (code, record["error"]["code"]) == (2, "cleanup-failed")
    assert record["cleanup"] == {"status": "failed"}
    assert {o["metadata"]["namespace"] for o in cluster.objects()} == {PROD}
    assert CANARY not in cluster.output.read_text()
    cluster.scenario.pop("fail_delete_ns")
    code, record = cluster.run("--probe")
    assert (code, record["verdict"], record["leftovers_removed"]) == (
        0, "proven", {PROD: FULL_RUN[PROD], CI: removed()})
    assert cluster.objects() == []





def test_malformed_policies_section_is_a_contract_error(cluster: Cluster, tmp_path: Path) -> None:
    contract = json.loads(CONTRACT.read_text())
    contract["policies"]["staging"] = contract["policies"]["ci"]
    path = tmp_path / "contract.json"
    path.write_text(json.dumps(contract))
    argv = cluster.argv()
    argv[argv.index(str(CONTRACT))] = str(path)
    cluster.write_scenario()
    assert proof.main(argv) == 2
    record = json.loads(cluster.output.read_text())
    assert record["error"]["code"] == "contract-unreadable"
    assert cluster.objects() == []


def test_unexpected_exception_still_writes_the_record_and_cleans_up(cluster: Cluster,
                                                                    monkeypatch) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError(CANARY)

    monkeypatch.setattr(proof, "check_agent_policy", boom)
    code, record = cluster.run("--probe")
    assert (code, record["verdict"], record["error"]["code"]) == (2, "error", "internal")
    assert CANARY not in cluster.output.read_text()
    assert cluster.objects() == []


def test_sigterm_removes_probe_objects_and_the_next_run_works(cluster: Cluster) -> None:
    cluster.scenario["sigterm_on_logs"] = True
    cluster.write_scenario()
    proc = subprocess.run([sys.executable, str(SCRIPT), *cluster.argv("--probe")],
                          capture_output=True, text=True, check=False, timeout=120)
    record = json.loads(cluster.output.read_text())
    assert (proc.returncode, record["error"]["code"]) == (2, "interrupted")
    assert cluster.objects() == []
    assert CANARY not in proc.stdout + proc.stderr + cluster.output.read_text()
    assert record["cleanup"]["deleted"] == FULL_RUN
    cluster.scenario.pop("sigterm_on_logs")
    code, record = cluster.run("--probe")
    assert (code, record["verdict"], record["leftovers_removed"]) == (0, "proven", NOTHING_LEFT)
    assert cluster.objects() == []


def test_sigterm_during_probe_creation_removes_owners_and_probes(cluster: Cluster) -> None:
    cluster.scenario["sigterm_on_pod_create"] = True
    code, record = cluster.run("--probe")
    assert (code, record["error"]["code"]) == (2, "interrupted")
    kinds = sorted(o["kind"] for o in cluster.created())
    assert kinds == ["ConfigMap", "ConfigMap", "NetworkPolicy", "Pod"]
    assert cluster.objects() == []
    assert record["cleanup"]["remaining"] == NOTHING_LEFT
    cluster.scenario.pop("sigterm_on_pod_create")
    code, record = cluster.run("--probe")
    assert (code, record["verdict"], record["leftovers_removed"]) == (0, "proven", NOTHING_LEFT)
    assert cluster.objects() == []


def test_owner_left_by_a_killed_run_is_removed_and_unrelated_configmaps_kept(
        cluster: Cluster) -> None:
    dead = {"apiVersion": "v1", "kind": "ConfigMap",
            "metadata": {"name": "mfr-proof-owner-dead", "namespace": PROD, "uid": "u-dead",
                         "annotations": {proof.PROOF_ANNOTATION: "dead"}}}
    orphan = {"apiVersion": "v1", "kind": "Pod",
              "metadata": {"name": "mfr-proof-bastion-dead", "namespace": PROD,
                           "labels": {ROLE: "bastion"},
                           "annotations": {proof.PROOF_ANNOTATION: "dead"},
                           "ownerReferences": [{"apiVersion": "v1", "kind": "ConfigMap",
                                                "name": "mfr-proof-owner-dead", "uid": "u-dead",
                                                "controller": True,
                                                "blockOwnerDeletion": False}]},
              "spec": {"containers": [{"name": "probe"}]}}
    opened = {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
              "metadata": {"name": "mfr-proof-listener-dead", "namespace": PROD,
                           "annotations": {proof.PROOF_ANNOTATION: "dead"}},
              "spec": {"podSelector": {"matchLabels": {"x": "dead"}}, "policyTypes": ["Ingress"],
                       "ingress": [{}]}}
    unannotated = {"apiVersion": "v1", "kind": "ConfigMap",
                   "metadata": {"name": "mfr-proof-owner-site", "namespace": PROD}}
    other = {"apiVersion": "v1", "kind": "ConfigMap",
             "metadata": {"name": "site-config", "namespace": CI,
                          "annotations": {proof.PROOF_ANNOTATION: "dead"}}}
    cluster.state.write_text(json.dumps({"objects": [dead, orphan, opened, unannotated, other]}))
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (0, "proven")
    assert record["leftovers_removed"] == {PROD: removed(1, 1, 1), CI: removed()}
    assert sorted(o["metadata"]["name"] for o in cluster.objects()) == [
        "mfr-proof-owner-site", "site-config"]


def test_owner_without_a_uid_stops_before_any_probe_pod(cluster: Cluster,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    real = proof.Kube.create_object

    def no_uid(self: Any, obj: dict[str, Any], namespace: str, step: str) -> dict[str, Any]:
        created = real(self, obj, namespace, step)
        created["metadata"].pop("uid")
        return created

    monkeypatch.setattr(proof.Kube, "create_object", no_uid)
    code, record = cluster.run("--probe")
    assert (code, record["error"]) == (2, {"code": "kube-call-failed",
                                           "message": proof.MESSAGES["kube-call-failed"],
                                           "detail": "create probe owner"})
    assert [o["kind"] for o in cluster.created()] == ["ConfigMap"]
    assert cluster.objects() == []


def test_unknown_probe_status_is_refused(cluster: Cluster) -> None:
    cluster.scenario["network"]["dev"]["gitlab"] = "connected; " + CANARY
    code, record = cluster.run("--probe")
    assert (code, record["error"]["code"]) == (2, "probe-failed")
    assert CANARY not in cluster.output.read_text()


# --------------------------------------------------------------------------- egress, runner labels and pull secrets


def _dev_allow(cluster: Cluster) -> dict[str, Any]:
    return next(p for p in cluster.scenario["policies"][CI]
                if p["metadata"]["name"] == "mfr-dev-egress")


@pytest.mark.parametrize("to, reason", [
    ([], "rule 0: no-peers"),
    (None, "rule 0: no-peers"),
    ([{"ipBlock": {"cidr": "0.0.0.0/0"}}], "rule 0: ipblock-any 0.0.0.0/0"),
    ([{"ipBlock": {"cidr": "::/0"}}], "rule 0: ipblock-any ::/0"),
    ([{"ipBlock": {"cidr": "10.130.0.0/16"}}], "rule 0: ipblock-cluster-network 10.130.0.0/16"),
    ([{"ipBlock": {"cidr": "172.30.5.5/32"}}], "rule 0: ipblock-cluster-network 172.30.5.5/32"),
    # What the rule leaves out is only a part of the pod network.
    ([{"ipBlock": {"cidr": "10.0.0.0/8", "except": ["10.128.0.0/24"]}}], "rule 0: ipblock-cluster-network 10.0.0.0/8"),
    ([{"namespaceSelector": {}}], "rule 0: every-namespace"),
])
def test_open_egress_rule_on_a_workspace_pod_is_a_violation(cluster: Cluster, to, reason) -> None:
    rule = _dev_allow(cluster)["spec"]["egress"][0]
    if to is None:
        rule.pop("to")
    else:
        rule["to"] = to
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "open-egress") == [f"{CI}/mfr-dev-egress: {reason}"]


def test_excepted_cluster_network_and_unrelated_policies_pass(cluster: Cluster) -> None:
    cluster.set_param("GITLAB_CIDRS",
                      '[{"ipBlock":{"cidr":"10.0.0.0/8","except":["10.128.0.0/14"]}}]')
    cluster.scenario["network_config"]["serviceNetwork"] = []
    cluster.scenario["policies"][PROD].append(
        {"metadata": {"name": "other-app"}, "spec": {
            "podSelector": {"matchLabels": {"app": "other"}}, "policyTypes": ["Egress"],
            "egress": [{}]}})
    code, record = cluster.run()
    assert (code, record["verdict"], record["findings"]) == (2, "static-only", [])
    assert record["checks"]["open_egress"]["cluster_network_check"] == "checked"


def test_unreadable_cluster_network_is_unchecked_not_passed(cluster: Cluster) -> None:
    cluster.scenario["network_config"] = None
    code, record = cluster.run("--probe")
    assert (code, record["verdict"]) == (2, "inconclusive")
    assert record["checks"]["open_egress"]["cluster_network_check"] == "unchecked"
    assert reasons(record, "open-egress", "inconclusive") == ["cluster network: unchecked"]
    _dev_allow(cluster)["spec"]["egress"][0]["to"] = [{"ipBlock": {"cidr": "10.128.4.0/24"}}]
    code, record = cluster.run("--probe", "--cluster-network", "10.128.0.0/14")
    assert code == 1
    assert reasons(record, "open-egress") == [
        f"{CI}/mfr-dev-egress: rule 0: ipblock-cluster-network 10.128.4.0/24"]


def test_manager_selector_overlapping_runner_jobs_is_refused(cluster: Cluster) -> None:
    cluster.runner[0].write_text(runner_toml().replace(
        f'"{ROLE}" = "runner"', f'"{ROLE}" = "runner"\n      "{MGR_KEY}" = "{MGR_VALUE}"'))
    cluster.scenario["pods"][CI][1]["metadata"]["labels"][MGR_KEY] = MGR_VALUE
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "runner-config") == [
        "gate.toml#0: failed: pod_labels_role_only",
        "gate.toml#0: failed: pod_labels_outside_manager_selector"]
    assert reasons(record, "pods") == [
        f"{CI}/runner-abc123-project-5-concurrent-0-xk2p9: manager-selector-matches-workspace-pod"]


def test_runner_added_labels_pass_only_on_runner_pods(cluster: Cluster) -> None:
    runner = cluster.scenario["pods"][CI][1]
    runner["metadata"]["labels"].update({"project.runner.gitlab.com/id": "5",
                                         "job.runner.gitlab.com/id": "77"})
    code, record = cluster.run()
    assert (code, record["findings"]) == (2, [])
    row = next(r for r in record["checks"]["pods"] if r["class"] == "runner")
    assert row["runner_added_labels"] == ["job.runner.gitlab.com/id", "pod",
                                          "project.runner.gitlab.com/id"]
    cluster.scenario["pods"][CI][0]["metadata"]["labels"]["job.runner.gitlab.com/id"] = "77"
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "pods") == [f"{CI}/mfr-dev-0: unexpected-label: job.runner.gitlab.com/id"]


JOB_SECRET = "runner-abc123-project-5-concurrent-0k9x2q"


def test_per_job_pull_secret_passes_as_image_pull_on_its_runner_pod(cluster: Cluster) -> None:
    cluster.scenario["pods"][CI][1]["spec"]["imagePullSecrets"].append({"name": JOB_SECRET})
    code, record = cluster.run()
    assert (code, record["findings"]) == (2, [])


@pytest.mark.parametrize("index, mutate, reason", [
    (1, lambda p: p["spec"]["volumes"].append(secret_volume(JOB_SECRET)),
     f"secret-not-allowed: {JOB_SECRET} via volume"),
    (1, lambda p: p["spec"]["imagePullSecrets"].append(
        {"name": "runner-zzz999-project-5-concurrent-0k9x2q"}),
     "secret-not-allowed: runner-zzz999-project-5-concurrent-0k9x2q via imagePullSecrets"),
    (0, lambda p: p["spec"]["imagePullSecrets"].append({"name": JOB_SECRET}),
     f"secret-not-allowed: {JOB_SECRET} via imagePullSecrets"),
])
def test_per_job_pull_secret_elsewhere_is_a_violation(cluster: Cluster, index, mutate,
                                                      reason) -> None:
    target = cluster.scenario["pods"][CI][index]
    mutate(target)
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "pods") == [f"{CI}/{target['metadata']['name']}: {reason}"]


def test_ephemeral_container_on_the_bastion_is_a_violation(cluster: Cluster) -> None:
    cluster.scenario["pods"][PROD][0]["spec"]["ephemeralContainers"] = [{"name": "debug"}]
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "pods") == [f"{PROD}/mfr-bastion-0: ephemeral-container"]


# --------------------------------------------------------------------------- runner configuration and foreign policies


@pytest.mark.parametrize("addition, refused", [
    (('    [[runners.kubernetes.volumes.secret]]\n      name = "mfr-dev-litellm"\n'
      '      mount_path = "/k"\n'), "runners.kubernetes.volumes"),
    (('    [[runners.kubernetes.volumes.host_path]]\n      name = "h"\n'
      '      mount_path = "/h"\n      host_path = "/"\n'), "runners.kubernetes.volumes"),
    (('    [[runners.kubernetes.pod_spec]]\n      name = "sa"\n      patch_type = "merge"\n'
      '      patch = \'{"serviceAccountName": "mfr-dev"}\'\n'), "runners.kubernetes.pod_spec"),
    # The one volume of the contract, and nothing beside it.
    (('    [[runners.kubernetes.volumes.pvc]]\n      name = "mfr-dev-work"\n'
      '      mount_path = "/w"\n      read_only = true\n'), "runners.kubernetes.volumes"),
    (('    [[runners.kubernetes.volumes.empty_dir]]\n      name = "e"\n'
      '      mount_path = "/e"\n'), "runners.kubernetes.volumes"),
    ('    [runners.kubernetes.pod_annotations]\n      "x" = "y"\n',
     "runners.kubernetes.pod_annotations"),
    ('    [runners.kubernetes.node_selector]\n      "x" = "y"\n',
     "runners.kubernetes.node_selector"),
    ('    [runners.kubernetes.pod_security_context]\n      run_as_user = 0\n', None),
])
def test_runner_config_keys_outside_the_allow_list_are_refused(cluster: Cluster, addition,
                                                               refused) -> None:
    text = runner_toml()
    if refused is None:  # a nested key inside an allowed table
        text = text.replace("      run_as_non_root = true\n",
                            "      run_as_non_root = true\n      run_as_user = 0\n")
        refused = "runners.kubernetes.pod_security_context.run_as_user"
    else:
        text += addition
    cluster.runner[0].write_text(text)
    code, record = cluster.run()
    assert code == 1
    assert f"gate.toml#0: refused-key: {refused}" in reasons(record, "runner-config")


@pytest.mark.parametrize("old, new, refused", [
    ("      read_only = true\n", "      read_only = false\n", "runners.kubernetes.volumes"),
    ("      read_only = true\n", "", "runners.kubernetes.volumes"),
    ("      read_only = true\n", '      read_only = true\n      sub_path = "x"\n', "runners.kubernetes.volumes"),
    ('name = "mfr-runner-inputs"', 'name = "mfr-dev-work"', "runners.kubernetes.volumes"),
    ('name = "mfr-runner-inputs"', 'name = "$CI_COMMIT_REF_SLUG"', "runners.kubernetes.volumes"),
    ('mount_path = "/opt/mfr-inputs"', 'mount_path = "/opt/devkit"', "runners.kubernetes.volumes"),
    ('  limit = 1\n', '  limit = 1\n  environment = [@QDRANT@, "X=1"]\n', "runners.environment"),
    ('  limit = 1\n', '  limit = 1\n  environment = "PATH=/x"\n', "runners.environment"),
    # Accepted: the Qdrant paths of the contract, and a configuration without the volume.
    ('  limit = 1\n', '  limit = 1\n  environment = [@QDRANT@]\n', None),
    (('    [[runners.kubernetes.volumes.pvc]]\n      name = "mfr-runner-inputs"\n'
      '      mount_path = "/opt/mfr-inputs"\n      read_only = true\n'), "", None),
])
def test_a_runner_may_mount_only_the_read_only_inputs_and_set_only_the_qdrant_paths(
        cluster: Cluster, old, new, refused) -> None:
    paths = ", ".join(f'"QDRANT__STORAGE__{key}=/tmp/qdrant/{name}"' for key, name in (
        ("STORAGE_PATH", "storage"), ("SNAPSHOTS_PATH", "snapshots"), ("TEMP_PATH", "temp")))
    text = runner_toml()
    assert text.count(old) == 1
    cluster.runner[0].write_text(text.replace(old, new.replace("@QDRANT@", paths)))
    code, record = cluster.run()
    assert (code == 1) is (refused is not None)
    assert reasons(record, "runner-config") == (
        [f"gate.toml#0: refused-key: {refused}"] if refused else [])


@pytest.mark.parametrize("where, line, refused", [
    ("kubernetes", "    future_knob = true", "runners.kubernetes.future_knob"),
    ("runner", '  environment = ["X=1"]', "runners.environment"),
    ("runner", '  pre_build_script = "true"', "runners.pre_build_script"),
    ("top", 'listen_address = ":9252"', "listen_address"),
])
def test_unknown_runner_keys_fail_closed(cluster: Cluster, where, line, refused) -> None:
    text = runner_toml()
    if where == "kubernetes":
        text = text.replace("  [runners.kubernetes]\n", f"  [runners.kubernetes]\n{line}\n", 1)
    elif where == "runner":
        text = text.replace('  executor = "kubernetes"\n', f'  executor = "kubernetes"\n{line}\n')
    else:
        text = f"{line}\n{text}"
    cluster.runner[0].write_text(text)
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "runner-config") == [f"gate.toml#0: refused-key: {refused}"]


@pytest.mark.parametrize("change, failed", [
    (("image = ", 'image = "docker.io/library/python:3"'), "images_pinned_in_site_registry"),
    (("image = ", f'image = "registry.site.example/mfr-other/python@sha256:{DIGEST}"'), "images_pinned_in_site_registry"),
    (('cap_drop = ["ALL"]', 'cap_drop = []'), "cap_drop_all"),
    (("poll_timeout = 900", "poll_timeout = 36000"), "poll_timeout"),
    (("run_as_non_root = true", "run_as_non_root = false"), "pod_security_context"),
    (('executor = "kubernetes"', 'executor = "shell"'), "executor_kubernetes"),
    (("automount_service_account_token = false", "automount_service_account_token = true"),
     "automount_service_account_token_false"),
])
def test_allowed_runner_keys_need_allowed_values(cluster: Cluster, change, failed) -> None:
    old, new = change
    lines = [new if line.strip().startswith(old) else line
             for line in runner_toml().splitlines()]
    cluster.runner[0].write_text("\n".join(lines) + "\n")
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "runner-config") == [f"gate.toml#0: failed: {failed}"]


@pytest.mark.parametrize("ns, selector", [
    # Job pods selected by a label GitLab Runner adds.
    (CI, {"matchLabels": {"pod": "runner-abc"}}),
    # A dev selector that excludes anything carrying an extra label.
    (CI, {"matchLabels": {ROLE: "dev"},
          "matchExpressions": [{"key": "isolation-proof", "operator": "DoesNotExist"}]}),
    # Not selecting the workspace at all still counts in CI.
    (CI, {"matchLabels": {"app": "unrelated"}}),
    (PROD, {"matchExpressions": [{"key": ROLE, "operator": "Exists"}]}),
    (PROD, {"matchExpressions": [{"key": "app", "operator": "NotIn", "values": ["rag-agent"]}]}),
    (PROD, {"matchExpressions": [{"key": "app", "operator": "DoesNotExist"}]}),
])
def test_policy_outside_the_contract_is_refused(cluster: Cluster, ns, selector) -> None:
    cluster.scenario["policies"][ns].append({"metadata": {"name": "extra"}, "spec": {
        "podSelector": selector, "policyTypes": ["Egress"],
        "egress": [{"to": [{"namespaceSelector": {"matchLabels": {
            "kubernetes.io/metadata.name": PROD}}}]}]}})
    code, record = cluster.run()
    assert code == 1
    assert reasons(record, "egress-policies") == [f"{ns}/extra: policy-outside-contract"]


def test_release_policy_that_does_not_select_the_bastion_is_ignored(cluster: Cluster) -> None:
    cluster.scenario["policies"][PROD].append({"metadata": {"name": "release"}, "spec": {
        "podSelector": {"matchExpressions": [{"key": ROLE, "operator": "DoesNotExist"}]},
        "policyTypes": ["Egress"], "egress": [{}]}})
    code, record = cluster.run()
    assert (code, record["findings"]) == (2, [])


def test_bastion_to_vault_negative_probe_blocks_and_catches_unexpected_reach(cluster: Cluster) -> None:
    # Absent: no Vault target is probed, and the record says the class was not configured.
    code, record = cluster.run("--probe")
    assert code == 0, record["findings"]
    assert not [t for t in record["checks"]["probes"]["targets"] if t["class"] == "vault"]
    assert record["checks"]["probes"]["optional_classes_unset"] == ["vault"]

    cluster.set_param("VAULT_CIDRS", '[{"ipBlock":{"cidr":"10.9.0.4/32"}}]')
    cluster.set_param("VAULT_PORT", "8200")
    # The negative control reaches Vault, so a blocked probe from every role counts as proven.
    cluster.scenario["network"]["control"]["vault"] = "connected"
    code, record = cluster.run("--probe")
    assert code == 0, record["findings"]
    vault_rows = [r for r in record["checks"]["probes"]["results"] if r["class"] == "vault"]
    assert {r["identity"] for r in vault_rows} == set(ALLOWED)
    assert all(r["expect"] == "block" and r["verdict"] == "ok" for r in vault_rows)
    assert [t["port"] for t in record["checks"]["probes"]["targets"] if t["class"] == "vault"] == [8200]

    # The bastion reaching Vault is a violation, never a pass.
    cluster.scenario["network"]["bastion"]["vault"] = "connected"
    bad_code, bad_record = cluster.run("--probe")
    assert bad_code == 1
    assert any(
        "bastion -> vault" in f["subject"] and f["reason"] == "unexpected-reach"
        for f in bad_record["findings"]
    )


@pytest.mark.parametrize("value", ["", "   ", "[]"])
def test_a_present_but_blank_or_empty_vault_peer_list_is_refused(cluster: Cluster, value: str) -> None:
    cluster.set_param("VAULT_CIDRS", value)
    code, record = cluster.run("--probe")
    assert code == 2
    assert record["error"]["code"] in ("param-missing", "param-invalid")
    assert record["error"]["detail"] == "VAULT_CIDRS"


def test_an_optional_class_a_role_names_is_required(cluster: Cluster, tmp_path: Path) -> None:
    # Where a role's allow-list selects vault, an absent VAULT_CIDRS is refused, not skipped.
    contract = json.loads(CONTRACT.read_text())
    contract["roles"]["dev"]["egress"] = [*contract["roles"]["dev"]["egress"], "vault"]
    path = tmp_path / "contract-vault.json"
    path.write_text(json.dumps(contract))
    code, record = cluster.run("--probe", "--contract", str(path))
    assert code == 2
    assert (record["error"]["code"], record["error"]["detail"]) == ("param-missing", "VAULT_CIDRS")
