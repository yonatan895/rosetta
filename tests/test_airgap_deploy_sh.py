"""scripts/airgap/deploy.sh fail-close and operator-knob tests.

Runs deploy.sh with AIRGAP_DRYRUN=1 against a stubbed bin dir and a copied
tree — no cluster, no helm, no network. PULL_SECRET fails closed: values.yaml's
placeholder pull-secret name must never reach a cluster.
"""

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qsl, urlsplit

import pytest
import yaml

from tests.helpers_airgap import (
    GAP_MANIFEST_LINES,
    REPO,
    FakeQdrant,
    assert_no_placeholders,
    assert_pull_secret_wired,
    b64,
    connected_checkout,
    copy_chart,
    copy_gap_tools,
    gap_release_anchor,
    gap_release_key,
    install_rendering_helm,
    installed_workspace,
    make_bin_tree,
    operator_lane_tool_env,
    release_anchor,
    release_identity,
    release_key,
    rendered_container,
    rendered_env,
    run_sh,
    set_openwebui_pin,
    sha256_bytes,
    system_path,
    write_client_stub,
    write_git_identity_stub,
    write_signed_manifest,
    write_stub,
)

IMAGE_SHA = "a" * 40  # full-sha shaped; deploy.sh only rejects "" / "HEAD"


def test_packaging_pr_gate_checks_vendored_qdrant_chart():
    """Pins workflow dispatch only (pinned-Helm renders prove chart validity); a printed
    dry-run upgrade is neither check."""
    import yaml

    workflow = yaml.safe_load((REPO / ".github/workflows/e2e.yml").read_text())
    job = workflow["jobs"]["airgap-dryrun"]
    assert job["if"] == "contains(fromJSON(needs.select.outputs.lanes), 'packaging')"
    commands = [
        shlex.split(line)
        for step in job["steps"]
        if not step.get("if") and not step.get("continue-on-error")
        for line in step.get("run", "").splitlines()
        if line.strip().startswith("sh scripts/tools/run-task.sh artifacts:")
    ]
    for task in ("artifacts:helm-lint", "artifacts:helm-render"):
        output = [">", "$RUNNER_TEMP/qdrant-rendered.yaml"] if task == "artifacts:helm-render" else []
        assert any(
            argv[:3] == ["sh", "scripts/tools/run-task.sh", task]
            and argv[3:] == output
            for argv in commands
        ), f"packaging PR job must execute {task} without masking failure"


STUB_BIN = """#!/bin/sh
# Not logged: the selector of this read spells the verb that the tests look for as a change.
case "$*" in *'status in (pending-install,'*) printf '%s' "${{HELM_PENDING:-}}"; exit 0 ;; esac
printf '%s\\n' "$@" >> "$HELM_LOG"
# After the release is applied, the client call that names CLIENT_HANGS answers a minute late.
if [ -n "${{CLIENT_HANGS:-}}" ] && grep -qx upgrade "$HELM_LOG"; then
  case "$*" in *"$CLIENT_HANGS"*) sleep 60 ;; esac
fi
case "$*" in
  'config current-context')
    # The kube context the deploy's KC would use: KUBECONFIG's, else the
    # login's. Records the KUBECONFIG it saw.
    printf 'KUBECONFIG=%s\\n' "${{KUBECONFIG:-}}" >> "${{FAKE_KUBECONFIG_LOG:-/dev/null}}"
    if [ -n "${{KUBECONFIG:-}}" ]; then cat "$KUBECONFIG"
    elif [ -n "${{FAKE_KUBE_CTX:-}}" ]; then printf '%s\\n' "$FAKE_KUBE_CTX"
    else exit 1; fi ;;
  *'get statefulset/qdrant '*)
    [ "${{STS_FAIL:-}}" != 1 ] || {{ echo 'dial tcp 10.0.0.1:6443: i/o timeout' >&2; exit 1; }}
    [ -z "${{FAKE_QDRANT_URL:-}}" ] || echo statefulset.apps/qdrant ;;
  *'get secret qdrant-apikey --ignore-not-found '*)
    [ "${{QDRANT_KEYS:-}}" != unreadable ] || {{ echo 'Error from server (Forbidden): secrets' >&2; exit 1; }}
    [ -z "${{QDRANT_KEYS:-}}" ] || printf '%s' "$QDRANT_KEYS" ;;
  *'exec -i deploy/rag-agent -- python3 -c '*)
    [ -n "${{FAKE_QDRANT_URL:-}}" ] && [ "${{EXEC_FAIL:-}}" != 1 ] || {{ echo 'error: container not found' >&2; exit 1; }}
    while [ "$1" != "--" ]; do shift; done; shift
    exec env QDRANT_URL="$FAKE_QDRANT_URL" QDRANT_API_KEY="$FAKE_READ_KEY" "$@" ;;
  *' -- python3 -I /app/scripts/load_dashboard.py '*)
    # The release's own loader, run for real against the test's OpenObserve.
    [ -n "${{OO_LOADER:-}}" ] || {{ cat >/dev/null; echo 'OpenObserve dashboard: stub'; exit 0; }}
    exec python3 -I "$OO_LOADER" --url "$OO_URL" --auth-stdin ;;
  *'get deployment rag-agent '*)
    [ -z "${{LIVE_AGENT_FILE:-}}" ] || cat "$LIVE_AGENT_FILE" ;;
  *'exec -i deploy/rag-agent -c agent -- python3 -I - '*)
    # The served-window check runs for real, in an agent pod that exists: a running release's,
    # or this one's after the upgrade.
    [ -n "${{LIVE_AGENT_FILE:-}}" ] || grep -qx upgrade "$HELM_LOG" || exit 1
    while [ "$1" != "--" ]; do shift; done; shift
    exec env LLM_BASE_URL="$POD_LLM_BASE_URL" LLM_API_KEY=pod-key "$@" ;;
  *'get statefulset '*'-o json'*)
    [ "${{LIVE_STS_FAIL:-}}" != 1 ] || exit 1
    # Answers only the StatefulSet's real name, like a cluster would.
    case "$*" in *"get statefulset ${{LIVE_STS_NAME:-none}} "*) [ -z "${{LIVE_STS_FILE:-}}" ] || cat "$LIVE_STS_FILE" ;; esac ;;
  *'get job ingest '*) printf '%s' "${{INGEST_JOB:-}}" ;;
  *'get secret -l owner=helm,name='*)
    [ -z "${{HELM_RELEASE_SECRET:-}}" ] || echo "secret/sh.helm.release.v1.$HELM_RELEASE_SECRET.v1" ;;
  *'rollout status '*)
    # The agent rollout runs out of its time once for each line of AGENT_STALLS.
    case "$*" in *' deploy/rag-agent '*)
      if [ -s "${{AGENT_STALLS:-/dev/null}}" ]; then sed -i 1d "$AGENT_STALLS"; exit 1; fi ;; esac
    [ "${{ROLLOUT_FAIL:-}}" != 1 ] || exit 1
    case "$*" in *"${{ROLLOUT_FAIL_TARGET:-@none@}}"*) exit 1 ;; esac ;;
  'api-resources -o name')
    [ "${{DISCOVERY_FAIL:-}}" != 1 ] || exit 1
    printf '%s\\n' routes.route.openshift.io servicemonitors.monitoring.coreos.com ;;
  *'get secret rag-agent-oauth-cookie '*)
    [ "${{COOKIE_READ_FAIL:-}}" != 1 ] || {{ echo 'Error from server (Forbidden): secrets is forbidden' >&2; exit 1; }}
    [ "${{COOKIE_PRESENT:-}}" != 1 ] || echo secret/rag-agent-oauth-cookie ;;
  *'get deployment.apps/rag-agent '*)
    printf '%s' "${{LIVE_AGENT_SECRETS:-}}" ;;
  *'get deployment/rag-agent '*updatedReplicas*)
    printf '%s' "${{AGENT_REPLICAS:-}}" ;;
  *'get pods -l app=rag-agent '*deletionGracePeriodSeconds*)
    # The agent's pods: each read shows the next line of LEAVING, then the new pod alone.
    echo ' rag-agent-new'
    if [ -s "${{LEAVING:-/dev/null}}" ]; then sed -n 1p "$LEAVING"; sed -i 1d "$LEAVING"; fi ;;
  *'get pods '*'secret.secretName'*)
    printf '%s' "${{LIVE_POD_SECRETS:-}}" ;;
  *'get service/rag-agent '*)
    printf '%s' "${{LIVE_SERVING_CERT:-}}" ;;
  *'get secret rag-agent-tls '*)
    [ "${{TLS_READ_FAIL:-}}" != 1 ] || exit 1
    printf '%s' "${{TLS_SECRET:-}}" ;;
  *'delete secret rag-agent-tls'*)
    [ "${{TLS_DELETE_FAIL:-}}" != 1 ] || exit 1 ;;
  *'delete route.route.openshift.io/rag-agent'*)
    [ "${{DELETE_FAIL:-}}" != 1 ] || exit 1 ;;
  *'get routes.route.openshift.io '*)
    [ "${{ROUTES_READ_FAIL:-}}" != 1 ] || exit 1
    if [ -n "${{ROUTES_FILE:-}}" ]; then cat "$ROUTES_FILE";
    else printf '%s\\n' '{{"apiVersion":"v1","kind":"List","items":[]}}'; fi ;;
  *'exec -i deploy/rag-openwebui '*'provision_prompts.py'*)
    tee "${{OWUI_PROMPTS_EXEC_STDIN:-/dev/null}}" >/dev/null
    [ "${{OWUI_PROMPTS_EXEC_FAIL:-}}" != 1 ] || {{ echo 'FAIL: shared prompt provisioning refused: x' >&2; exit 1; }}
    echo 'shared prompts converged: 0 managed' ;;
  *'get route.route.openshift.io/rag-openwebui '*'-o json'*)
    [ "${{OWUI_ROUTE_LIVE_FILE:-}}" != "" ] || exit 1
    cat "$OWUI_ROUTE_LIVE_FILE" ;;
  *'delete route.route.openshift.io/rag-openwebui'*)
    [ "${{DELETE_FAIL:-}}" != 1 ] || exit 1 ;;
  *'admin-api-key'*)
    printf '%s' "${{OWUI_ADMIN_KEY_B64:-}}" ;;
  *'get secret rag-group-statement '*)
    # The signed group statement's Secret: presence, the current key, or every stored value.
    [ "${{STATEMENT_ABSENT:-}}" != 1 ] || {{ echo 'Error from server (NotFound): secrets "rag-group-statement" not found' >&2; exit 1; }}
    case "$*" in
      *'range .data'*) printf '%s\\n' "${{FAKE_STATEMENT_B64:-}}" "${{FAKE_STATEMENT_PREVIOUS_B64:-}}" ;;
      *'go-template='*) echo present ;;
      *) printf '%s' "${{FAKE_STATEMENT_B64:-}}" ;;
    esac ;;
  *'get secret splunk-gw '*'range .data'*)
    printf '%s\\n' "${{SPLUNK_BEARER_B64:-}}" ;;
  *'get secret gitlab-gw '*'range .data'*)
    printf '%s\\n' "${{SPLUNK_BEARER_B64:-}}" "${{FAKE_GITLAB_TOKEN_B64:-}}" ;;
  *'get secret '*"jsonpath={{.data['agent-secret']}}"*)
    printf '%s' "${{FAKE_AGENT_SECRET_B64:-}}" ;;
  *'get secret '*"jsonpath={{.data['gitlab-token']}}"*)
    printf '%s' "${{FAKE_GITLAB_TOKEN_B64:-}}" ;;
  *'get secret '*"jsonpath={{.data['bearer-secret']}}"*)
    printf '%s' "${{SPLUNK_BEARER_B64:-}}" ;;
  *'get secret '*"jsonpath={{.data['bridge-token']}}"*)
    printf '%s' "${{FAKE_BRIDGE_TOKEN_B64:-}}" ;;
  *'get secret tools-pipe '*"jsonpath={{.data['pipe-secret']}}"*)
    printf '%s' "${{FAKE_ENTRY_SECRET_B64:-}}" ;;
  *'get secret '*"jsonpath={{.data['pipe-secret']}}"*)
    printf '%s' "${{FAKE_PIPE_SECRET_B64:-}}" ;;
  *'get pods -l app=rag-openwebui '*'deletionGracePeriodSeconds'*)
    printf '%s\\n' "${{OWUI_OLD_POD_S:-}}" ;;
  *'exec deploy/rag-openwebui '*)
    # The mount check: runs the deploy's own hash code against a stand-in
    # mount. The first $OWUI_MOUNT_STALE reads see $OWUI_MOUNT_STALE_DIR (the old
    # release's files), later ones the repository files, like a kubelet catching up.
    n=$(cat "$OWUI_MOUNT_READS" 2>/dev/null || echo 0); n=$((n + 1))
    [ -z "${{OWUI_MOUNT_READS:-}}" ] || echo "$n" > "$OWUI_MOUNT_READS"
    [ "${{OWUI_MOUNT_EXEC_FAIL:-}}" != 1 ] || {{ echo 'Error from server (Forbidden): pods "rag-openwebui-0" is forbidden: User "site-user" cannot create resource "pods/exec" in API group "" in the namespace "ns"' >&2; exit 1; }}
    dir="$PWD/charts/rosetta/files/openwebui"
    [ "$n" -gt "${{OWUI_MOUNT_STALE:-0}}" ] || dir="$OWUI_MOUNT_STALE_DIR"
    while [ "$1" != "--" ]; do shift; done; shift
    [ "$1 $2 $3" = "python3 -I -c" ] || {{ echo "unexpected mount check: $*" >&2; exit 1; }}
    exec python3 -I -c "$4" "$dir" ;;
  *'exec -i deploy/rag-openwebui '*)
    tee "${{OWUI_EXEC_STDIN:-/dev/null}}" >/dev/null
    [ "${{OWUI_EXEC_FAIL:-}}" != 1 ] || {{ echo 'FAIL: docs Pipe provisioning refused: x' >&2; exit 1; }}
    echo 'docs Pipe installed: Function mainframe_rag_docs active' ;;
  *'get configmap openshift-service-ca.crt'*)
    printf '%s\\n' "${{SERVICE_CA:-}}" ;;
  *'get '*'servicemonitor.monitoring.coreos.com/rag-agent '*)
    case "${{SM_READ:-}}" in
      forbidden) echo 'Error from server (Forbidden): servicemonitors.monitoring.coreos.com "rag-agent" is forbidden: User "site-user" cannot get resource' >&2; exit 1 ;;
      fail) echo 'dial tcp 10.0.0.1:6443: i/o timeout' >&2; exit 1 ;;
    esac
    [ "${{DISABLED_READ_FAIL:-}}" != 1 ] || exit 1
    [ -z "${{SM_FILE:-}}" ] || cat "$SM_FILE" ;;
  *'get deployment.apps/jaeger '*|*'get serviceaccount/rag-agent '*)
    [ "${{DISABLED_READ_FAIL:-}}" != 1 ] || exit 1
    if [ -n "${{DISABLED_FILE:-}}" ]; then cat "$DISABLED_FILE";
    else :; fi ;;
  *'get -f '*'-o json'*)
    [ "${{ACTIVE_READ_FAIL:-}}" != 1 ] || exit 1
    if [ -n "${{OWNERSHIP_FILE:-}}" ]; then cat "$OWNERSHIP_FILE";
    else :; fi ;;

  *'get applications.argoproj.io/rosetta '*)
    [ "${{ARGO_FORBIDDEN:-}}" != 1 ] || exit 1
    [ -z "${{ARGO_ANSWER:-}}" ] || exec python3 "$ARGO_ANSWER" ;;
  *'get deployments,statefulsets,replicasets,pods -o json'*)
    [ -z "${{PODS_FILE:-}}" ] || cat "$PODS_FILE" ;;
  *'get secret openobserve-credentials '*'jsonpath='*)
    [ "${{OO_SECRET_ABSENT:-}}" != 1 ] || {{ echo 'Error from server (NotFound): secret "openobserve-credentials" not found' >&2; exit 1; }}
    case "$*" in *root-user-email*) printf 'dGVzdC11c2Vy' ;; *) printf '%s' "${{OO_PASSWORD_B64:-VGVzdC1wYXNzMQ==}}" ;; esac ;;
  *'get secret '*'go-template='*)
    if [ -n "${{MISSING_KEY:-}}" ]; then
      case "$*" in *"$MISSING_KEY"*) exit 0 ;; esac
    fi
    echo present ;;

esac
exit 0
"""


# Registry stub: `skopeo inspect --raw docker://REF` serves
# $SKOPEO_REGISTRY/<REF with / : @ replaced by _>.raw, else "manifest unknown".
STUB_SKOPEO = r"""#!/bin/sh
printf 'skopeo %s\n' "$*" >> "$HELM_LOG"
[ "$1" = inspect ] || exit 0
for a in "$@"; do case "$a" in docker://*) ref="${a#docker://}" ;; esac; done
f="$SKOPEO_REGISTRY/$(printf '%s' "$ref" | tr '/:@' '___').raw"
[ -f "$f" ] || { echo "manifest unknown" >&2; exit 1; }
cat "$f"
"""


@pytest.fixture
def tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "deploy.sh", "dashboard.sh", "map_values.py"])
    copy_chart(tmp_path)
    for values in ("qdrant-openshift.values.yaml", "qdrant-operator-secret.values.yaml"):
        shutil.copy(REPO / "charts" / values, tmp_path / "charts")
    shutil.copy(REPO / "images.txt", tmp_path / "images.txt")
    helm_log = tmp_path / "helm-args.log"
    for name in ("helm", "kubectl", "oc"):
        write_client_stub(tmp_path / "bin" / name, STUB_BIN.format())
    install_rendering_helm(tmp_path)
    write_stub(tmp_path / "bin" / "skopeo", STUB_SKOPEO)
    return tmp_path, helm_log


def _run(tree, *extra_env, script="deploy.sh"):
    tmp_path, _ = tree
    env = {
        "PATH": system_path(tmp_path / 'bin'),
        "HELM_LOG": str(tmp_path / "helm-args.log"),
        "IMAGE_SHA": IMAGE_SHA,
        "INTERNAL_REGISTRY": "reg.internal",
        "NAMESPACE": "ns",
        "STORAGE_CLASS": "standard",
        "EMBED_MODEL": "embed",
        "DENSE_DIM": "64",
        "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "OPENWEBUI_ENABLED": "false",  # default-on (ADR-0008): fixtures opt out explicitly
        "SKOPEO_REGISTRY": str(tmp_path / "registry"),
        "PODS_FILE": str(tmp_path / "pods.json"),
        # The release trust anchor of write_signed_manifest's key.
        "SNEAKERNET_TRUSTED_PUB": str(release_anchor()),
    }
    for k, v in extra_env:
        env[k] = v
    connected_checkout(env, {k for k, _ in extra_env})
    return run_sh(tmp_path / "scripts" / "airgap" / script, env, tmp_path)


def _helm_log(tree):
    # A refusal before any client call leaves no log at all.
    return tree[1].read_text() if tree[1].exists() else ""


def test_pull_secret_wired_agent_render_keeps_mapping(tree):
    # The wired item must reuse the pod-spec indent: a fixed 2-space insert
    # breaks out of the mapping and kubectl rejects agent-rendered.yaml.
    r = _run(tree, ("PULL_SECRET", "ghcr-pull"))
    assert r.returncode == 0, r.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert_pull_secret_wired(rendered, "ghcr-pull")
    log = _helm_log(tree)
    assert "imagePullSecrets[0].name=ghcr-pull" in log
    assert "imagePullSecrets=null" not in log


@pytest.mark.parametrize("source", [
    "environment",  # an explicit environment value beats the file
    "task",         # a Task variable beats the file through the Task bridge
])
def test_model_budget_operator_precedence_reaches_rendered_pod(tree, source):
    """Through real common.sh, mapper and Helm plus the Task bridge: unexported file values
    lose to explicit env/Task settings, and the winner reaches the final Deployment."""
    root, log = tree
    selected = {
        "LLM_MAX_MODEL_LEN": "16384", "LLM_RESERVED_OUTPUT_TOKENS": "2048",
        "LLM_THINKING_RESERVE_TOKENS_SIMPLE": "512",
        "LLM_THINKING_RESERVE_TOKENS_COMPLEX": "2048",
        "LLM_REASONING_EFFORT_SIMPLE": "low", "LLM_REASONING_EFFORT_COMPLEX": "medium",
        "LLM_STREAM": "true",
        "RERANK_ENABLED": "false",
    }
    alternate = {
        "LLM_MAX_MODEL_LEN": "8192", "LLM_RESERVED_OUTPUT_TOKENS": "1024",
        "LLM_THINKING_RESERVE_TOKENS_SIMPLE": "0",
        "LLM_THINKING_RESERVE_TOKENS_COMPLEX": "1000",
        "LLM_REASONING_EFFORT_SIMPLE": "medium", "LLM_REASONING_EFFORT_COMPLEX": "high",
        "LLM_STREAM": "false",
        "RERANK_ENABLED": "true",
    }
    file_values = {
        "INTERNAL_REGISTRY": "reg.internal", "NAMESPACE": "ns",
        "STORAGE_CLASS": "standard", "IMAGE_SHA": IMAGE_SHA,
        "EMBED_MODEL": "embed", "DENSE_DIM": "64", "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "OPENWEBUI_ENABLED": "false",  # default-on (ADR-0008): fixtures opt out explicitly
        **alternate,
    }
    env_file = root / "airgap.env"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in file_values.items()))
    if source == "task":
        shutil.copyfile(REPO / "Taskfile.yml", root / "Taskfile.yml")
        shutil.copytree(REPO / "taskfiles", root / "taskfiles")
        tools = root / "scripts/tools"
        tools.mkdir()
        for name in ("run-task.sh", "task-pin.txt"):
            shutil.copyfile(REPO / "scripts/tools" / name, tools / name)
        task_bin = root / ".tools/bin"
        task_bin.mkdir(parents=True)
        (task_bin / "task").symlink_to(REPO / ".tools/bin/task")
        result = subprocess.run(
            ["sh", str(tools / "run-task.sh"), "airgap:deploy",
             *[f"{key}={value}" for key, value in selected.items()]],
            capture_output=True, text=True, check=False, cwd=root,
            env={"PATH": system_path(root / 'bin'), "HELM_LOG": str(log),
                 "AIRGAP_ENV": str(env_file), "AIRGAP_DRYRUN": "1", **alternate},
        )
    else:
        result = _run(tree, ("AIRGAP_ENV", str(env_file)), *selected.items())
    assert result.returncode == 0, result.stderr
    pod = rendered_env((root / "dist/agent-rendered.yaml").read_text(), "agent")
    assert {name: pod.get(name) for name in selected} == selected


@contextlib.contextmanager
def _models_endpoint(card):
    """A gateway whose /v1/models lists model-b with `card`'s fields (a list: one entry for each; a
    string: a redirect there)."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("authorization")))
            moved = isinstance(card, str)
            body = b"" if moved else json.dumps({"object": "list", "data": [
                {"id": "model-a", "max_model_len": 512},
                *({"id": "model-b", **fields} for fields in (card if isinstance(card, list) else [card]))]}).encode()
            self.send_response(302 if moved else 200)
            if moved:
                self.send_header("location", card)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", seen
    finally:
        server.shutdown()
        server.server_close()


MODEL_B = ("models: {b: {label: Small, model: model-b, window: 262144, evidence: {hits: 12},"
           " request: {extra_body: {top_k: 20, user: free-text}}}}\n")


def _models_run(tree, card, *extra, running=True, models=MODEL_B, live_models=()):
    """A live deploy of a models file with model b (window 262144) over a running release of model a;
    with models None the operator file names model b and no window."""
    root, _ = tree
    if models:
        (root / "models.yaml").write_text(models)
    live = root / "live-agent.json"
    live.write_text(json.dumps({"spec": {"template": {"spec": {"containers": [{"name": "agent", "env": [
        {"name": "LLM_API_KEY", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}},
        {"name": "NAMESPACE_ONLY", "value": "not-a-model-setting"},
        *({"name": name, "value": value} for name, value in {
            "LLM_MODEL_ID": "a", "LLM_MODEL_REASONING": "model-a", "LLM_MAX_MODEL_LEN": "1048576",
            "LLM_REASONING_EFFORT_SIMPLE": "medium", "LLM_REASONING_EFFORT_COMPLEX": "medium",
            "LLM_ANSWER_OUTPUT_CEILING": "65536",
            **({"LLM_MODELS": json.dumps({"keys": [], "models": live_models})} if live_models else {}),
        }.items())]}]}}}}))
    with _models_endpoint(card) as (url, seen):
        named = ("LLM_MODELS_FILE", "models.yaml") if models else ("LLM_MODEL_REASONING", "model-b")
        done = _run(tree, named, ("LLM_BASE_URL", url), ("POD_LLM_BASE_URL", url),
                    *([("LIVE_AGENT_FILE", str(live))] if running else []), *extra)
    return done, seen


@pytest.mark.parametrize(("preset", "source", "given"), [
    ("", "", {}),
    # The values that a preset gives the model count, and are not passed off as the file's.
    ("recommended", ", and from preset recommended what it leaves out",
     {"RETRIEVE_MAX_CHUNKS_PER_DOC": "10", "ANSWER_SELECT_CANDIDATES": "80", "ANSWER_NEAR_TOKENS": "6000"}),
], ids=["no preset", "preset"])
def test_a_deploy_shows_what_a_models_file_changes_and_leaves_nothing_of_the_former(tree, preset, source, given):
    done, seen = _models_run(tree, {"max_model_len": 262144}, ("SETTINGS_PRESET", preset))
    assert done.returncode == 0, done.stderr
    assert ("==> Preset recommended: 5 keys, none overridden\n" in done.stdout) is bool(preset)
    digest = hashlib.sha256((tree[0] / "models.yaml").read_bytes()).hexdigest()
    start = done.stdout.index("==> Model settings of this release\n")
    shown = done.stdout[start:].split("\n==> ")[0].splitlines()
    assert shown[1:] == [
        f"From models.yaml (sha256 {digest}){source}; a model setting not listed keeps its default",
        "Model b: Small",
        "    LLM_MODEL_REASONING = model-b",
        "    LLM_MAX_MODEL_LEN = 262144",
        "    LLM_REASONING_EFFORT_SIMPLE = medium",
        "    LLM_REASONING_EFFORT_COMPLEX = medium",
        "    LLM_EXTRA_BODY = fields top_k, user",
        "    ANSWER_HIT_LIMIT = 12",
        *(f"    {key} = {value}" for key, value in given.items()),
        "    Against the running release:",
        "    LLM_MODEL_ID: a -> b",
        "    LLM_MODEL_REASONING: model-a -> model-b",
        "    LLM_MAX_MODEL_LEN: 1048576 -> 262144",
        "    LLM_ANSWER_OUTPUT_CEILING: 65536 -> (default)",
        "    LLM_EXTRA_BODY: (default) -> fields top_k, user",
        "    ANSWER_HIT_LIMIT: (default) -> 12",
        *(f"    {key}: (default) -> {value}" for key, value in given.items()),
        "    Levels that name no model, which a answered, are answered by b; a request that names a is refused",
        "    Served window: verified, 262144 tokens (configured 262144)",
    ]
    assert seen == [("/v1/models", "Bearer pod-key")]  # settled before the change: not asked again
    pod = rendered_env((tree[0] / "dist/agent-rendered.yaml").read_text(), "agent")
    assert (pod["LLM_MODEL_ID"], pod["LLM_MODEL_REASONING"]) == ("b", "model-b")
    assert "LLM_ANSWER_OUTPUT_CEILING" not in pod


def test_a_deploy_of_several_models_shows_each_ones_changes_and_checks_each_window(tree):
    """Of the running a (default), b and c, the file makes b the default, keeps a, drops c and adds d;
    e comes first in it and is disabled."""
    done, seen = _models_run(
        tree, {"max_model_len": 262144},
        models="models:\n  e: {model: model-e, window: 1024, label: E, enabled: false}\n"
               "  b: {model: model-b, window: 262144, description: For long questions}\n  a: {model: model-a, window: 20000}\n"
               "  d: {model: model-d, window: 20000}\nlevels: {high: {model: d, effort: standard, plan_steps: 4}}\n",
        live_models=[{"id": "b", "label": "B", "settings": {"LLM_MODEL_REASONING": "model-b", "LLM_MAX_MODEL_LEN": "8192"}},
                     {"id": "c", "label": "C", "settings": {"LLM_MODEL_REASONING": "model-c", "LLM_MAX_MODEL_LEN": "8192"}}])
    shown = done.stdout[done.stdout.index("==> Model settings of this release\n"):].splitlines()
    assert [line for line in shown if line.startswith("Model ")] == [
        "Model b: b (the default)", "Model a: a", "Model d: d",
        "Model e: E (enabled: false; its settings are checked and it is not served; the default is b instead)"]
    assert "    For long questions" in shown
    # What each answer level means, and the served model that none of them uses.
    assert [line for line in shown if line.startswith("Level ")] == [
        "Level low: b, effort quick, at most 2 planning steps",
        "Level medium: b, effort standard, the site's number of planning steps",
        "Level high: d, effort standard, at most 4 planning steps"]
    [notice] = [line for line in shown if "no answer level" in line]
    assert notice.startswith("    Notice: no answer level uses a, so nobody can reach it from the model picker.")
    # Nobody can choose e: its window without room is said, and stops nothing.
    [warning] = [line for line in shown if "WARNING" in line]
    assert warning.startswith("    WARNING: models.e is disabled and would be refused if it were enabled: "
                              "LLM_MAX_MODEL_LEN is 1024, and the reserves leave no room in it for a question")
    assert "models.e" not in done.stderr
    assert shown[shown.index("    Against the running release:") + 1:][:6] == [
        "    LLM_MODEL_ID: a -> b",
        "    LLM_MAX_MODEL_LEN: 8192 -> 262144",
        "    a: LLM_MAX_MODEL_LEN: 1048576 -> 20000",
        "    a: LLM_ANSWER_OUTPUT_CEILING: 65536 -> (default)",
        "    d: a new model",
        "    c: no longer served",
    ]
    assert "    Levels that name no model, which a answered, are answered by b" in shown
    # One list for all three; the one too large window is refused by its model's name.
    assert done.returncode == 1 and "models.a: LLM_MAX_MODEL_LEN is 20000, above the 512 tokens" in done.stderr
    assert "models.b" not in done.stderr and "models.d" not in done.stderr
    assert len(seen) == 1 and _mutations_before_refusal(tree) == []


def test_a_deploy_names_each_models_live_tools_and_how_they_are_qualified(monkeypatch):
    from scripts.airgap import models_report

    settings = {"LLM_MODEL_REASONING": "m", "LLM_MAX_MODEL_LEN": "4096"}
    models = [{"id": name, "label": name, "settings": {**settings, **own}} for name, own in (
        ("a", {}), ("b", {"LLM_TOOLS": "manuals_search"}), ("c", {"LLM_TOOLS": "none"}))]
    monkeypatch.setenv("AIRGAP_MODELS", json.dumps({"file": "models.yaml", "digest": "0", "models": models}))
    pod = {"LLM_MODEL_ID": "a", **settings, "LLM_MODELS": json.dumps({"models": models[1:]}),
           "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "dataset_read,manuals_search"}
    lines = [line for line in models_report.settings_lines(pod, None) if "qualify_tools.sh" in line]
    assert [line.split("qualify_tools.sh ")[1].split(". ")[0] for line in lines] == [
        "--model-id a --tools dataset_read,manuals_search", "--model-id b --tools manuals_search"]
    assert not [line for line in models_report.settings_lines({**pod, "TOOL_RESEARCH_ENABLED": "false"}, None)
                if "qualify_tools.sh" in line]


@pytest.mark.parametrize(("card", "models", "says"), [
    ({"max_model_len": 262143}, MODEL_B, "LLM_MAX_MODEL_LEN is 262144, above the 262143 tokens"),
    ([{"max_model_len": 262144}, {"max_model_len": 2048}], MODEL_B, "LLM_MAX_MODEL_LEN is 262144, above the 2048 tokens"),
    # Without a models file, the key unset: its default is what the agent runs with.
    ({"max_model_len": 262143}, None,
     ("LLM_MAX_MODEL_LEN is 262144, above the 262143 tokens the endpoint serves for this model: the longest prompts "
      "would be refused. Set it to 262143 or less in the operator file")),
])
def test_a_window_above_the_served_one_is_refused_before_any_change(tree, card, models, says):
    done, _ = _models_run(tree, card, models=models)
    assert done.returncode == 1 and says in done.stderr
    assert _mutations_before_refusal(tree) == []


@pytest.mark.parametrize(("card", "extra", "says"), [
    ({}, (), "the endpoint reports no window"),
    ({"max_model_len": None, "max_input_tokens": 300000}, (), "the endpoint reports only an input limit of 300000 tokens"),
    # A gateway's figures for a public model of the same name; the output figure caps one answer.
    ({"max_input_tokens": 131072, "max_output_tokens": 8192}, (),
     ("the endpoint reports only an input limit of 131072 tokens, below the configured window: a gateway can take "
      "that number from its table of public models, so look at the model server")),
    ({"id": "model-c"}, (), "the endpoint does not list the model for this key"),
    ("http://127.0.0.1:9/elsewhere", (), "the endpoint did not answer the model list"),
    ({"max_model_len": 512}, (("POD_LLM_BASE_URL", "http://127.0.0.1:9/v1"),), "the running agent uses another endpoint"),
])
def test_an_unsettled_window_is_reported_as_not_verified(tree, card, extra, says):
    done, _ = _models_run(tree, card, *extra)
    assert done.returncode == 0, done.stderr
    # Before the change and again from the new pod; never a pass.
    assert done.stdout.count(f"Served window: NOT verified, {says} (configured 262144)") == 2
    assert "Served window: verified" not in done.stdout


def test_without_a_models_file_a_window_the_endpoint_does_not_state_is_a_notice(tree):
    done, _ = _models_run(tree, {}, models=None)
    assert done.returncode == 0, done.stderr
    assert done.stdout.count("Served window: NOT verified, the endpoint reports no window (configured 262144)") == 2
    assert "Model settings of this release" not in done.stdout


def test_an_endpoint_that_only_drips_is_given_up_after_one_time_limit():
    """The limit is on the whole question: each read of this answer comes well inside it."""
    script = (REPO / "scripts/airgap/served_window.py").read_text().replace("TIMEOUT_S = 10 ", "TIMEOUT_S = 1 ")
    assert "TIMEOUT_S = 1 " in script
    with socket.create_server(("127.0.0.1", 0)) as server:
        def drip():
            connection, _ = server.accept()
            with connection, contextlib.suppress(OSError):
                connection.sendall(b"HTTP/1.1 200 OK\r\ncontent-length: 1000\r\n\r\n")
                for _ in range(100):
                    connection.sendall(b" ")
                    time.sleep(0.1)

        threading.Thread(target=drip, daemon=True).start()
        url = f"http://127.0.0.1:{server.getsockname()[1]}/v1"
        done = subprocess.run([sys.executable, "-I", "-", hashlib.sha256(url.encode()).hexdigest(), "model-b", "4096"],
                              input=script, env={"LLM_BASE_URL": url}, capture_output=True, text=True, timeout=5,
                              check=False)
    assert (done.returncode, done.stdout) == (0, "unknown no-answer\n"), done.stderr


def test_a_first_install_checks_the_window_from_its_own_pod(tree):
    done, seen = _models_run(tree, {"max_model_len": 4096}, running=False)
    assert "Against the running release: none is running" in done.stdout
    assert "Served window: NOT verified, the check could not run in the agent pod" in done.stdout
    assert done.returncode == 1 and "above the 4096 tokens the endpoint serves" in done.stderr
    assert len(seen) == 1


@pytest.mark.parametrize("source", [
    "file",  # the sourced-file path; env-beats-file is one mechanism, kept in the budget test
])
def test_model_request_arguments_operator_precedence_reaches_rendered_pod(tree, source):
    """The operator's JSON (single-quoted in the sourced file) reaches the Deployment as the
    same object."""
    root, _log = tree
    selected = {
        "LLM_EXTRA_BODY": '{"top_k": 20, "stop": ["a b", "c\\"d"], "chat_template_kwargs": {"enable_thinking": false}}',
        "LLM_EFFORT_TRANSPORT": "chat_template", "LLM_TOKEN_COUNT_SOURCE": "completion_usage",
    }
    file_values = {
        "INTERNAL_REGISTRY": "reg.internal", "NAMESPACE": "ns",
        "STORAGE_CLASS": "standard", "IMAGE_SHA": IMAGE_SHA,
        "EMBED_MODEL": "embed", "DENSE_DIM": "64", "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1", "OPENWEBUI_ENABLED": "false",
        **selected,
    }
    env_file = root / "airgap.env"
    env_file.write_text("".join(f"{key}='{value}'\n" for key, value in file_values.items()))
    result = _run(tree, ("AIRGAP_ENV", str(env_file)))
    assert result.returncode == 0, result.stderr
    pod = rendered_env((root / "dist/agent-rendered.yaml").read_text(), "agent")
    assert json.loads(pod["LLM_EXTRA_BODY"]) == json.loads(selected["LLM_EXTRA_BODY"])
    assert pod["LLM_EFFORT_TRANSPORT"] == "chat_template"
    assert pod["LLM_TOKEN_COUNT_SOURCE"] == "completion_usage"


def test_unset_token_count_source_adds_no_pod_variable(tree):
    """Unset renders no variable, so the shipped default applies."""
    root, _log = tree
    result = _run(tree)
    assert result.returncode == 0, result.stderr
    pod = rendered_env((root / "dist/agent-rendered.yaml").read_text(), "agent")
    assert "LLM_TOKEN_COUNT_SOURCE" not in pod


def test_refused_token_count_source_stops_the_deploy_before_helm(tree):
    result = _run(tree, ("LLM_TOKEN_COUNT_SOURCE", "unsupported-private-value"))
    assert result.returncode != 0
    assert "LLM_TOKEN_COUNT_SOURCE must be tokenize, completion_usage, auto or estimate" in result.stderr
    assert "unsupported-private-value" not in result.stderr + result.stdout


def test_refused_model_request_arguments_stop_the_deploy_before_helm(tree):
    root, _log = tree
    result = _run(tree, ("LLM_EXTRA_BODY", '{"max_tokens": 999999, "note": "unsupported-private-value"}'))
    assert result.returncode != 0
    assert "LLM_EXTRA_BODY must not set max_tokens" in result.stderr
    assert "unsupported-private-value" not in result.stderr + result.stdout
    assert not (root / "dist/agent-rendered.yaml").exists()


# Chat follow-up, retrieval, image-reserve, switch and agent-limit inputs.
_CHAT_FOLLOWUP_SELECTED = {"CHAT_MAX_PRIOR_TURN_CHARS": "4000", "CHAT_MAX_TURNS": "12",
                           "CHAT_FOLLOWUP_ANCHOR_ENABLED": "true",
                           "ANSWER_HIT_LIMIT": "16", "RETRIEVE_MAX_CHUNKS_PER_DOC": "5",
                           "LLM_IMAGE_TOKEN_RESERVE": "8192",
                           "ANSWER_SELECT_ENABLED": "false", "ANSWER_EXPAND_ENABLED": "false",
                           "CHAT_IMAGE_MAX_BYTES": "2097152", "CHAT_IMAGE_MAX_COUNT": "2",
                           "CHAT_IMAGE_MAX_PIXELS": "1048576"}


def test_unset_chat_followup_inputs_add_no_pod_variable(tree):
    """Unset renders none of the variables, so the defaults apply."""
    root, _log = tree
    result = _run(tree)
    assert result.returncode == 0, result.stderr
    pod = rendered_env((root / "dist/agent-rendered.yaml").read_text(), "agent")
    assert not set(_CHAT_FOLLOWUP_SELECTED) & set(pod)


def test_unset_coding_mode_adds_no_pod_variable(tree):
    root, _log = tree
    result = _run(tree)
    assert result.returncode == 0, result.stderr
    pod = rendered_env((root / "dist/agent-rendered.yaml").read_text(), "agent")
    assert "ANSWER_CODING_MODE_ENABLED" not in pod
    assert "ANSWER_SPL_MODE_ENABLED" not in pod


def test_unset_chat_images_adds_no_pod_variable(tree):
    root, _log = tree
    result = _run(tree)
    assert result.returncode == 0, result.stderr
    pod = rendered_env((root / "dist/agent-rendered.yaml").read_text(), "agent")
    assert "CHAT_IMAGES_ENABLED" not in pod


def test_pull_secret_bad_name_fails_closed(tree):
    r = _run(tree, ("PULL_SECRET", "a&b"))
    assert r.returncode != 0
    assert "PULL_SECRET must be a DNS-subdomain name" in r.stderr


# ------------------------------------------------------- Qdrant least privilege

def _stub_with_qdrant_key(tree, key_line):
    """Mutate the real chart's QDRANT_API_KEY data key."""
    tmp_path, _ = tree
    stub = (tmp_path / "charts/rosetta/templates/_agent-env.tpl").read_text()
    assert "key: read-only-api-key" in stub
    (tmp_path / "charts/rosetta/templates/_agent-env.tpl").write_text(
        stub.replace("key: read-only-api-key", key_line)
    )


def _qdrant_block(rendered):
    lines = rendered.splitlines()
    start = next(i for i, l in enumerate(lines) if "- name: QDRANT_API_KEY" in l)
    return "\n".join(lines[start : start + 5])


def test_agent_qdrant_write_key_fails_closed(tree):
    """A render wiring the full-access key must stop the deploy before apply."""
    _stub_with_qdrant_key(tree, "key: api-key")
    r = _run(tree)
    assert r.returncode != 0
    assert "read-only-api-key" in r.stderr


ROLE_REFS = {
    "qdrant": "reg.internal/qdrant/qdrant:v1.19.2-unprivileged",
    "agent": f"reg.internal/rosetta-agent:{IMAGE_SHA}",
    "openobserve": "reg.internal/openobserve/openobserve:v1.2.0",
    "otelcol": "reg.internal/otel/opentelemetry-collector-contrib:0.160.0",
}
ROLE_REPOS = {
    "qdrant": "reg.internal/qdrant/qdrant",
    "agent": "reg.internal/rosetta-agent",
    "openobserve": "reg.internal/openobserve/openobserve",
    "otelcol": "reg.internal/otel/opentelemetry-collector-contrib",
}


def _digest_of(raw: bytes) -> str:
    return "sha256:" + sha256_bytes(raw)


def _config_of(role: str) -> str:
    return _digest_of(f"config-{role}".encode())


def _image_manifest(role: str, config: str | None = None, **extra) -> bytes:
    body = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
        "config": {"digest": config or _config_of(role), "size": 7},
        "layers": [{"digest": _digest_of(f"layer-{role}-gz".encode()), "size": 9}],
        **extra,
    }
    return json.dumps(body, separators=(",", ":")).encode() + b"\n"


def _put_registry(tree, role: str, raw: bytes | None) -> str:
    """Stub registry content for a role's tag; None removes the tag."""
    reg = tree[0] / "registry"
    reg.mkdir(exist_ok=True)
    f = reg / (ROLE_REFS[role].replace("/", "_").replace(":", "_").replace("@", "_") + ".raw")
    if raw is None:
        f.unlink(missing_ok=True)
        return ""
    f.write_bytes(raw)
    return _digest_of(raw)


def _load_all(tree) -> dict[str, str]:
    """What a successful airgap:load leaves in the registry: role -> manifest digest."""
    return {role: _put_registry(tree, role, _image_manifest(role)) for role in ROLE_REFS}


def _write_pods(tree, digests: dict[str, str], namespace: str = "ns", **override) -> None:
    items = []
    for role, repo in ROLE_REPOS.items():
        kind = "StatefulSet" if role == "qdrant" else "Deployment"
        name = "rag-agent" if role == "agent" else role
        replicas = 3 if role == "qdrant" else 1
        uid = f"{role}-workload"
        spec = {"containers": [{"name": role, "image": f"{repo}:tag"}]}
        items.append({
            "kind": kind, "metadata": {"name": name, "namespace": namespace, "uid": uid,
                "annotations": {"deployment.kubernetes.io/revision": "2"}},
            "spec": {"replicas": replicas, "selector": {"matchLabels": {"app": name}},
                     "template": {"spec": spec}}, "status": {"updateRevision": "qdrant-current"},
        })
        owner_kind = kind
        if kind == "Deployment":
            owner_kind, uid = "ReplicaSet", f"{role}-rs"
            items.append({"kind": "ReplicaSet", "metadata": {
                "name": uid, "namespace": namespace, "uid": uid,
                "annotations": {"deployment.kubernetes.io/revision": "2"},
                "ownerReferences": [{"kind": kind, "uid": f"{role}-workload", "controller": True}],
            }})
        if role in override and override[role] is None:
            continue
        digest = override.get(role, digests[role])
        for n in range(replicas):
            items.append({
                "kind": "Pod", "metadata": {"name": f"{role}-{n}", "namespace": namespace,
                    "labels": {"app": name, "controller-revision-hash": "qdrant-current"},
                    "ownerReferences": [{"kind": owner_kind, "uid": uid, "controller": True}]},
                "spec": spec,
                "status": {"phase": "Running", "containerStatuses": [
                    {"name": role, "imageID": f"{repo}@{digest}"}]},
            })
    (tree[0] / "pods.json").write_text(json.dumps({"items": items}))


def _manifest(tree, chart_sha=None, sha=IMAGE_SHA, config_digests=True, origin="upstream", key=None):
    dist = tree[0] / "dist"
    dist.mkdir(exist_ok=True)
    write_git_identity_stub(tree[0], sha)  # a claimed release needs a resolvable checkout
    lines = [f"sha: {sha}"]
    if chart_sha is not None:
        lines.append(f"chart_sha256: {chart_sha}")
    if config_digests:
        lines += [f"{role}_config_digest: {_config_of(role)}" for role in ROLE_REFS]
    write_signed_manifest(dist, "\n".join(lines) + "\n", origin=origin, key=key)


def _chart(tree):
    return next((tree[0] / "charts").glob("qdrant-*.tgz"))


@pytest.mark.parametrize(("setup", "messages"), [
    ("two-charts", ("exactly one vendored Qdrant chart is required", "found 2")),
    ("chart-sha", ("does not match the packed MANIFEST chart_sha256",)),
    ("no-chart-sha", ("has no chart_sha256",)),
], ids=["two-charts", "chart-sha-mismatch", "no-chart-sha"])
def test_chart_identity_refuses_before_any_command(tree, setup, messages):
    if setup == "two-charts":
        shutil.copy(_chart(tree), tree[0] / "charts" / "qdrant-9.9.9.tgz")
    elif setup == "chart-sha":
        _manifest(tree, "0" * 64)
    else:
        _manifest(tree)
    result = _run(tree)
    assert result.returncode != 0
    for message in messages:
        assert message in result.stderr
    assert "upgrade" not in _helm_log(tree)


def test_chart_identity_failure_then_fix_passes_on_next_run(tree):
    extra = tree[0] / "charts" / "qdrant-9.9.9.tgz"
    shutil.copy(_chart(tree), extra)
    assert _run(tree).returncode != 0
    extra.unlink()
    _manifest(tree, "0" * 64)
    assert _run(tree).returncode != 0
    _manifest(tree, sha256_bytes(_chart(tree).read_bytes()))
    _write_pods(tree, _load_all(tree))
    result = _run(tree)
    assert result.returncode == 0, result.stderr
    assert "verified against packed MANIFEST" in result.stdout
    assert str(_chart(tree).relative_to(tree[0])) in _helm_log(tree)
    assert "upgrade" in _helm_log(tree)


@pytest.mark.parametrize(("packed", "message"), [
    (lambda right: right + " x", "does not match the packed MANIFEST chart_sha256"),
    (lambda right: right + "\nchart_sha256: " + right, "has no chart_sha256"),
], ids=["checksum-then-a-word", "named-twice"])
def test_chart_identity_is_the_whole_value_of_a_fact_named_once(tree, packed, message):
    """The packed chart checksum is read through the release reader: more text after the checksum
    is part of the value, and a key named twice is no fact. The chart as packed deploys next."""
    right = sha256_bytes(_chart(tree).read_bytes())
    _manifest(tree, packed(right))
    refused = _run(tree)
    assert refused.returncode != 0 and message in refused.stderr
    assert "upgrade" not in _helm_log(tree)
    _manifest(tree, right)
    _write_pods(tree, _load_all(tree))
    result = _run(tree)
    assert result.returncode == 0, result.stderr
    assert "verified against packed MANIFEST" in result.stdout


def test_dry_run_with_manifest_is_noticed_not_verified(tree):
    _manifest(tree, "0" * 64)
    result = _run(tree, ("AIRGAP_DRYRUN", "1"))
    assert result.returncode == 0, result.stderr
    assert "not release-verified" in result.stdout


def test_missing_production_values_fails_before_mutation(tree):
    (tree[0] / "charts" / "qdrant-openshift.values.yaml").unlink()
    result = _run(tree, ("AIRGAP_DRYRUN", "0"))
    assert result.returncode != 0
    assert "required Qdrant values file is missing or unreadable" in result.stderr
    assert not tree[1].exists(), "no Helm or cluster command may run without base values"


@pytest.mark.parametrize("extra_env,exit_code,messages", [
    pytest.param({'QDRANT_EXTRA_VALUES': '/nonexistent/vals.yaml', 'CI_REHEARSAL': '1'}, 1, ('QDRANT_EXTRA_VALUES file not found',),
                 id='missing_extra_values_file_fails_closed'),
    pytest.param({'EMBED_MODEL_REVISION': '  '}, None, ('EMBED_MODEL_REVISION must be a non-blank',),
                 id='whitespace_embed_revision_fails_before_render'),
    pytest.param({'OTEL_EXPORTER_OTLP_ENDPOINT': 'jaeger:4318'}, None, ('must be http(s) or off',),
                 id='tracing_bad_endpoint_fails_closed'),
    pytest.param({'GATEWAY_API_KEY_SECRET': 'Bad_Name!'}, None, ('GATEWAY_API_KEY_SECRET must be a DNS-subdomain name',),
                 id='gateway_secret_bad_name_fails_closed'),
])
def test_invalid_configuration_fails_closed(tree, extra_env, exit_code, messages):
    result = _run(tree, *extra_env.items())
    assert result.returncode != 0 if exit_code is None else result.returncode == exit_code, result.stderr
    for message in messages:
        assert message in result.stderr


def test_rehearsal_knobs_reach_helm(tree):
    vals = tree[0] / "vals.yaml"
    vals.write_text("resources: {}\n")
    r = _run(tree, ('QDRANT_EXTRA_VALUES', str(vals)), ('CI_REHEARSAL', '1'))
    assert r.returncode == 0, r.stderr
    args = _helm_log(tree).splitlines()
    assert str(vals) in args
    assert args[args.index(str(vals)) - 1] == "-f"
    assert args.index("charts/qdrant-openshift.values.yaml") < args.index(str(vals))


@pytest.mark.parametrize("name,value", [
    ("STORAGE_CLASS", "gp3-csi,containerSecurityContext.readOnlyRootFilesystem=false"),
    ("STORAGE_CLASS", "GP3"),
    ("STORAGE_CLASS", "gp3 csi"),
    ("STORAGE_CLASS", "-gp3"),
    ("SNAPSHOT_STORAGE_CLASS", "snap,image.repository=evil.example/q"),
    ("QDRANT_IMAGE", "docker.io/qdrant/qdrant:v1.19.2,image.repository=evil.example/q"),
    ("QDRANT_IMAGE", "docker.io/qdrant/qdrant:v1{a}"),
    ("INTERNAL_REGISTRY", "reg.internal,image.tag=latest"),
    ("INTERNAL_REGISTRY", "reg internal"),
    ("QDRANT_RELEASE", "Qdrant,x=1"),
], ids=lambda v: v[:24] if isinstance(v, str) else v)
def test_operator_strings_cannot_inject_helm_values(tree, name, value):
    """Each operator value is exactly one validated Helm value. The Qdrant tag is derived from
    QDRANT_IMAGE, and its refusal names QDRANT_IMAGE."""
    r = _run(tree, (name, value))
    assert r.returncode != 0, r.stdout
    assert f"{name} must be" in r.stderr
    assert "upgrade" not in _helm_log(tree)
    assert "template" not in _helm_log(tree)


def test_valid_operator_strings_reach_helm_as_literal_strings(tree):
    r = _run(tree, ("STORAGE_CLASS", "gp3-csi"), ("SNAPSHOT_STORAGE_CLASS", "snap.class-1"),
             ("QDRANT_DATA_SIZE", "1.5Gi"), ("QDRANT_SNAPSHOT_SIZE", "1.5Gi"),
             ("INTERNAL_REGISTRY", "reg.internal:5000/team"))
    assert r.returncode == 0, r.stderr
    args = _helm_log(tree).splitlines()
    upgrade = args[args.index("upgrade"):]
    for assignment in ("image.repository=reg.internal:5000/team/qdrant/qdrant", "image.tag=v1.19.2",
                       "persistence.storageClassName=gp3-csi",
                       "snapshotPersistence.storageClassName=snap.class-1",
                       "persistence.size=1.5Gi", "snapshotPersistence.size=1.5Gi"):
        assert upgrade[upgrade.index(assignment) - 1] == "--set-string", assignment
    assert "--set" not in [a for a in upgrade if a.startswith(("image.", "persistence.", "snapshotPersistence."))]


# --- CI-rehearsal values never reach the release path -----------------------

def _values(tree, text):
    path = tree[0] / "extra-values.yaml"
    path.write_text(text)
    return str(path)


# The release path is a verified signed release with neither opt-out nor
# CI_REHEARSAL in the process environment.
_RELEASE_PATH = (("AIRGAP_UNVERIFIED_CHECKOUT", ""), ("CI_REHEARSAL", ""))


def test_extra_values_are_refused_without_ci_rehearsal(tree):
    _release(tree)
    r = _run(tree, ("QDRANT_EXTRA_VALUES", _values(tree, "resources: {}\n")), *_RELEASE_PATH)
    assert r.returncode != 0
    assert "QDRANT_EXTRA_VALUES is a CI-rehearsal override" in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_ci_rehearsal_cannot_come_from_the_operator_file(tree):
    _release(tree)
    (tree[0] / "airgap.env").write_text("CI_REHEARSAL=1\n")
    r = _run(tree, ("QDRANT_EXTRA_VALUES", _values(tree, "resources: {}\n")), *_RELEASE_PATH)
    assert r.returncode != 0
    assert "CI-rehearsal override" in r.stderr
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize("text", [
    "service:\n  type: LoadBalancer\n",
    "service:\n  type: NodePort\n",
    "ingress:\n  enabled: true\n  hosts:\n    - host: qdrant.example.com\n      paths:\n        - path: /\n          pathType: Prefix\n          servicePort: 6333\n",
    "apiKey: false\nreadOnlyApiKey: false\n",
    "containerSecurityContext:\n  readOnlyRootFilesystem: false\n",
    "containerSecurityContext:\n  privileged: true\n",
    "sidecarContainers:\n  - name: x\n    image: evil.example/x:1\n    securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true}\n",
    "additionalVolumes:\n  - name: h\n    hostPath: {path: /}\n",
    "containerSecurityContext:\n  capabilities:\n    add: [SYS_ADMIN]\n",
    "containerSecurityContext:\n  runAsUser: 0\n  runAsNonRoot: false\n",
    "podSecurityContext:\n  runAsUser: 0\n",
    "sidecarContainers:\n  - name: x\n    image: reg.internal/qdrant/qdrant:x\n    ports: [{containerPort: 80, hostPort: 80}]\n    securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, runAsNonRoot: true, capabilities: {drop: [ALL]}}\n",
    "serviceAccount:\n  name: cluster-admin\n",
], ids=["loadbalancer", "nodeport", "ingress", "no-api-key", "writable-root", "privileged", "foreign-sidecar-image", "hostpath",
        "cap-add", "container-root", "pod-root", "hostport", "foreign-serviceaccount"])
def test_hostile_extra_values_are_refused_by_the_qdrant_render(tree, text):
    r = _run(tree, ("QDRANT_EXTRA_VALUES", _values(tree, text)), ("CI_REHEARSAL", "1"))
    assert r.returncode != 0, r.stdout
    assert "rendered Qdrant" in r.stderr
    assert "upgrade" not in _helm_log(tree)


_OPERATOR_KEYS = (("QDRANT_OPERATOR_SECRET_ENABLED", "true"), ("QDRANT_KEYS", "whole keep 7"))


def test_the_operator_key_secret_renders_no_secret_and_the_same_bytes_every_time(tree):
    """QDRANT_OPERATOR_SECRET_ENABLED: nothing random in the render, no Secret for Helm to write,
    and Qdrant reads both keys from the Secret and data keys the agent and ingest already use."""
    install_rendering_helm(tree[0], shared=False)
    renders = []
    for _ in range(2):
        r = _run(tree, *_OPERATOR_KEYS)
        assert r.returncode == 0, r.stderr
        renders.append((tree[0] / "dist" / "qdrant-rendered.yaml").read_bytes())
    assert renders[0] == renders[1]
    docs = [doc for doc in yaml.safe_load_all(renders[0]) if doc]
    assert "Secret" not in {doc["kind"] for doc in docs}
    env = _qdrant_statefulset(renders[0].decode())["spec"]["template"]["spec"]["containers"][0]["env"]
    assert {e["name"]: e["valueFrom"]["secretKeyRef"] for e in env if "valueFrom" in e} == {
        "QDRANT__SERVICE__API_KEY": {"name": "qdrant-apikey", "key": "api-key"},
        "QDRANT__SERVICE__READ_ONLY_API_KEY": {"name": "qdrant-apikey", "key": "read-only-api-key"}}
    applied = _helm_log(tree).split("upgrade\n-i\n", 1)[1].split("upgrade\n", 1)[0]
    assert "charts/qdrant-operator-secret.values.yaml" in applied, "the upgrade takes what was rendered"


@pytest.mark.parametrize(("state", "code"), [
    ("", "E_QDRANT_KEYS_ABSENT"),
    ("whole - 7", "E_QDRANT_KEYS_NOT_KEPT"),  # Helm would delete it with the running keys
    ("- keep 7", "E_QDRANT_KEYS_INCOMPLETE"),  # a chart-form pod could restart open
    ("unreadable", "E_QDRANT_KEYS_UNREADABLE"),
])
def test_an_operator_key_secret_helm_could_lose_is_refused_before_any_change(tree, state, code):
    r = _run(tree, ("QDRANT_OPERATOR_SECRET_ENABLED", "true"), ("QDRANT_KEYS", state))
    assert r.returncode != 0
    assert f"FAIL: {code}: " in r.stderr
    assert _mutations_before_refusal(tree) == []


@pytest.mark.parametrize("text", [
    "apiKey: true\n",
    "env: [{name: QDRANT__SERVICE__API_KEY, value: x}]\n",
], ids=["chart-secret", "literal-key"])
def test_a_render_that_leaves_the_operator_key_secret_is_refused(tree, text):
    r = _run(tree, *_OPERATOR_KEYS, ("QDRANT_EXTRA_VALUES", _values(tree, text)), ("CI_REHEARSAL", "1"))
    assert r.returncode != 0
    assert "rendered Qdrant release refused" in r.stderr
    assert "upgrade" not in _helm_log(tree)


# Argo CD's answer about Application rosetta: before the apply what ARGO_BEFORE holds; after it, the applied
# Application with the sync it asked for ended, changed by ARGO_CHANGE (a dotted path and a JSON value).
_ARGO_ANSWER = '''
import json, os, pathlib
applied = pathlib.Path("dist/argocd-application.json")
if not applied.exists():
    print(os.environ.get("ARGO_BEFORE", ""))
    raise SystemExit
app = json.loads(applied.read_text())
sources = app["spec"]["sources"]
state = {"phase": "Succeeded", "message": "done", "operation": app.pop("operation"),
         "syncResult": {"sources": sources, "revisions": [s["targetRevision"] for s in sources],
                        "resources": [{"kind": "Service", "name": "rag-agent", "status": "Synced"}]}}
path, _, value = os.environ.get("ARGO_CHANGE", "").partition("=")
if path:
    *parents, last = path.split(".")
    at = state
    for name in parents:
        at = at[name]
    at[last] = json.loads(value)
app["status"] = {"operationState": state}
print(json.dumps(app))
'''


def _argo_run(tree, *env, script="deploy.sh"):
    """A deploy with ARGOCD_PROJECT of a loaded release; returns it and the digest of the charts artifact."""
    charts = json.dumps({"schemaVersion": 2, "config": {"digest": _config_of("charts")}, "layers": []}).encode()
    digests = _load_all(tree)
    (tree[0] / "registry" / f"reg.internal_rosetta-charts_{IMAGE_SHA}.raw").write_bytes(charts)
    _write_pods(tree, digests)
    # The front end's workload, as the agent's: two containers, each on its loaded image.
    front = {"openwebui": ("openwebui", "reg.internal/rosetta-openwebui", "v0.13.4-slim"),
             "openwebui_proxy": ("proxy", "reg.internal/nginxinc/nginx-unprivileged", "1.30.6-alpine")}
    pods = json.loads((tree[0] / "pods.json").read_text())["items"]
    added = json.loads(re.sub("rag-agent|agent-", lambda m: {"rag-agent": "rag-openwebui", "agent-": "front-"}[m[0]], json.dumps(
        [item for item in pods if item["metadata"]["name"] in ("rag-agent", "agent-rs", "agent-0")])))
    for role, (_, repo, tag) in front.items():
        (tree[0] / "registry" / f"{repo.replace('/', '_')}_{tag}.raw").write_bytes(_image_manifest(role))
    containers = [{"name": name, "image": f"{repo}:tag"} for name, repo, _ in front.values()]
    added[0]["spec"]["template"]["spec"] = added[2]["spec"] = {"containers": containers}
    added[2]["status"]["containerStatuses"] = [
        {"name": name, "imageID": f"{repo}@{_digest_of(_image_manifest(role))}"} for role, (name, repo, _) in front.items()]
    (tree[0] / "pods.json").write_text(json.dumps({"items": pods + added}))
    write_git_identity_stub(tree[0], IMAGE_SHA)
    facts = [f"sha: {IMAGE_SHA}", f"chart_sha256: {sha256_bytes(_chart(tree).read_bytes())}",
             *(f"{role}_config_digest: {_config_of(role)}" for role in (*ROLE_REFS, *front, "charts")),
             *(f"{role}: {pin}@{sha}" for role, (_, repo, _) in front.items() for pin, sha in re.findall(
                 rf"(?m)^(\S+/{repo.split('/')[-1]}):\S+\s+(\S+)$", (tree[0] / "images.txt").read_text())),
             f"charts_digest: {_digest_of(charts)}"]
    write_signed_manifest(tree[0] / "dist", "\n".join(facts) + "\n")
    answer = tree[0] / "argo_answer.py"
    answer.write_text(_ARGO_ANSWER)
    return _run(tree, *_OPERATOR_KEYS, ("ARGOCD_PROJECT", "apps"), ("ARGO_ANSWER", str(answer)), *env,
                script=script), _digest_of(charts)


# Every place that asks whose object a live one is, by the stub input that answers it.
_LABEL_READERS = ("OWNERSHIP_FILE", "SM_FILE", "ROUTES_FILE", "OWUI_ROUTE_LIVE_FILE")


def _labelled(tree, reader, tracked="ns_rosetta"):
    """The environment in which that reader finds an object with Argo CD's label."""
    labels = {"app.kubernetes.io/instance": tracked}
    if reader == "OWNERSHIP_FILE":
        return [(reader, _policy_inventory(tree, labels=labels))]
    if reader == "SM_FILE":
        return [(reader, _write_json(tree, "sm.json", {"apiVersion": "monitoring.coreos.com/v1", "kind": "ServiceMonitor",
                                                       "metadata": {"name": "rag-agent", "namespace": "ns", "labels": labels}}))]
    route = _owui_route()
    route["metadata"]["labels"] = labels
    return [(reader, _route_list(tree, route) if reader == "ROUTES_FILE" else _write_json(tree, "live-route.json", route))]


def test_with_a_project_argo_cd_gets_what_helm_would_have_rendered(tree):
    """ADR-0016: one Application at the verified charts digest, no Helm release, and its two sources
    render, through Helm's own flags of the same meaning, the bytes deploy checked. The live objects
    carry Argo CD's label, as after its first sync, wherever a check reads them."""
    extra = _values(tree, "podAnnotations:\n  note: 'kept'\n")
    r, digest = _owui_deploy(tree, *(pair for reader in _LABEL_READERS for pair in _labelled(tree, reader)),
                             ("QDRANT_EXTRA_VALUES", extra), ("CI_REHEARSAL", "1"), ("PULL_SECRET", "registry-pull"), run=_argo_run)
    assert r.returncode == 0, r.stderr
    assert "Route rag-openwebui verified" in r.stdout and "docs Pipe installed" in r.stdout
    assert "OpenObserve dashboard: stub" in r.stdout
    assert "ServiceMonitor" in (tree[0] / "dist/app-disabled-cleanup.json").read_text()
    log = _helm_log(tree)
    assert "upgrade\n" not in log and "apply\n-f\ndist/argocd-application.json" in log
    app = json.loads((tree[0] / "dist/argocd-application.json").read_text())
    assert app["metadata"] == {"name": "rosetta", "namespace": "ns"} and app["spec"]["project"] == "apps"
    assert app["operation"]["sync"] == {"prune": True} and "syncPolicy" not in app["spec"]
    helm = shutil.which("helm")
    charts = {"charts/qdrant": str(_chart(tree)), "charts/rosetta": str(tree[0] / "charts/rosetta")}
    rendered = []
    for source in app["spec"]["sources"]:
        assert (source["repoURL"], source["targetRevision"]) == ("oci://reg.internal/rosetta-charts", digest)
        flags = [flag for name in source["helm"].get("valueFiles", ()) for flag in ("-f", str(tree[0] / "charts" / name.removeprefix("../")))]
        values = tree[0] / "source-values.yaml"
        values.write_text(source["helm"].get("values", ""))
        flags += ["-f", str(values)]
        for item in source["helm"].get("parameters", ()):
            flags += ["--set-string" if item.get("forceString") else "--set", f"{item['name']}={item['value']}"]
        rendered.append(subprocess.run([helm, "template", source["helm"]["releaseName"], charts[source["path"]], "-n", "ns", *flags],
                                       check=True, capture_output=True, text=True).stdout)
    assert rendered[0] == (tree[0] / "dist/qdrant-rendered.yaml").read_text()
    checked = [path.read_text() for path in (tree[0] / "dist/app-helm-render").rglob("*.yaml")]
    assert sorted(json.dumps(d, sort_keys=True) for d in yaml.safe_load_all(rendered[1]) if d) == sorted(
        json.dumps(d, sort_keys=True) for text in checked for d in yaml.safe_load_all(text) if d)


@pytest.mark.parametrize(("change", "message"), [
    ('phase="Failed"', "E_ARGOCD_SYNC: Argo CD did not apply this release: Failed done"),
    ('syncResult.revisions=["sha256:other","sha256:other"]', "someone else changed the Application"),
    ("syncResult.sources=[]", "someone else changed the Application"),
], ids=["failed", "other-charts", "other-values"])
def test_a_sync_that_did_not_apply_this_release_fails_the_deploy(tree, change, message):
    r, _ = _argo_run(tree, ("ARGO_CHANGE", change))
    assert r.returncode != 0
    assert message in r.stderr
    assert "rollout\nstatus" not in _helm_log(tree), "no later step takes it for deployed"


_OURS = {"destination": {"namespace": "ns"}, "sources": [{"path": "charts/qdrant"}, {"path": "charts/rosetta"}]}


@pytest.mark.parametrize(("env", "message"), [
    ((("ARGO_FORBIDDEN", "1"),), "E_ARGOCD_UNREADABLE"),
    ((("ARGO_BEFORE", json.dumps({"spec": {"source": {"path": "other"}}})),), "deploys something else"),
    ((("ARGO_BEFORE", json.dumps({"spec": _OURS, "status": {"operationState": {"phase": "Running"}}})),), "still running a sync"),
    ((("QDRANT_OPERATOR_SECRET_ENABLED", "false"),), "E_ARGOCD_KEYS"),
    ("ns_other", "deployed by Argo CD"),  # another Application's object
], ids=["unreadable", "foreign", "running", "chart-makes-keys", "foreign-object"])
def test_a_namespace_argo_cd_cannot_deploy_is_refused_before_any_change(tree, env, message):
    r, _ = _argo_run(tree, *(_labelled(tree, "OWNERSHIP_FILE", env) if isinstance(env, str) else env))
    assert r.returncode != 0
    assert message in r.stderr
    assert _mutations_before_refusal(tree) == [] and "apply" not in _helm_log(tree).split()


def test_a_project_without_a_packed_release_is_refused_before_any_change(tree):
    r = _run(tree, *_OPERATOR_KEYS, ("ARGOCD_PROJECT", "apps"))
    assert r.returncode != 0
    assert "E_ARGOCD_RELEASE" in r.stderr
    assert _mutations_before_refusal(tree) == [] and "apply" not in _helm_log(tree).split()


@pytest.mark.parametrize("reader", _LABEL_READERS)
def test_helm_refuses_the_objects_argo_cd_deploys(tree, reader):
    """Two writers: a deploy that lost ARGOCD_PROJECT must not take the release over."""
    r = _owui_deploy(tree, *_labelled(tree, reader))
    assert r.returncode != 0
    assert "Route exposure preflight refused" in r.stderr if reader == "ROUTES_FILE" else "deployed by Argo CD" in r.stderr
    if reader != "OWUI_ROUTE_LIVE_FILE":  # read after the release
        assert _mutations_before_refusal(tree) == []


def test_the_way_back_makes_helm_the_owner_of_what_argo_cd_wrote():
    """Every other owner stays, another Application's object is left alone, and a second run finds nothing."""
    def owned(name, *owners, **labels):
        return {"kind": "ConfigMap", "metadata": {"name": name, "resourceVersion": "7", "labels": labels, "managedFields": [
            {"manager": manager, "operation": operation, "fieldsV1": {f"f:{n}": {}}} for n, (manager, operation) in enumerate(owners)]}}

    argo, helm, person = ("argocd-controller", "Update"), ("helm", "Apply"), ("kubectl-annotate", "Update")
    items = [owned("only-argo", argo), owned("three", argo, person, helm), owned("none", person),
             owned("theirs", argo, **{"app.kubernetes.io/instance": "ns_other"})]

    def patches():
        out = subprocess.run([sys.executable, "-I", str(REPO / "scripts/airgap/argocd_application.py"), "handover"],
                             input=json.dumps({"kind": "List", "items": items}), check=True, capture_output=True, text=True).stdout
        return dict(line.split(" ", 1) for line in out.splitlines())

    found = {name: json.loads(patch)["metadata"] for name, patch in patches().items()}
    assert found == {
        "configmap/only-argo": {"resourceVersion": "7", "managedFields": owned("", helm)["metadata"]["managedFields"]},
        "configmap/three": {"resourceVersion": "7", "managedFields": items[1]["metadata"]["managedFields"][1:]}}
    for item in items[:2]:
        item["metadata"].update(found[f"configmap/{item['metadata']['name']}"])
    assert patches() == {}


def test_rendered_manifest_substituted_and_written(tree):
    r = _run(tree)
    assert r.returncode == 0, r.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    # Identical default runs share a render; every field oracle stays explicit.
    assert "reg.internal/rosetta-agent" in rendered
    assert re.search(r"(?m)^\s*- name: EMBED_MODEL_REVISION$", rendered)
    assert rendered_env(rendered, "agent")["EMBED_MODEL_REVISION"] == "rev-1"
    assert_no_placeholders(rendered)
    log = _helm_log(tree)
    assert "imagePullSecrets=null" in log
    assert "PLACEHOLDER" not in log
    block = _qdrant_block((tree[0] / "dist" / "agent-rendered.yaml").read_text())
    assert re.search(r"(?m)^\s*key: read-only-api-key$", block)
    assert not re.search(r"(?m)^\s*key: api-key$", block)
    assert "not release-verified" in r.stdout
    assert (tree[0] / "dist" / "openobserve-rendered.yaml").exists()
    assert "Tracing off" not in r.stdout
    assert rendered_env(rendered, "agent")["IMAGE_SHA"] == IMAGE_SHA
    assert rendered_env(rendered, "agent")["OTEL_DEPLOYMENT_ENVIRONMENT"] == ""
    assert "OTEL_SERVICE_NAME" not in rendered
    assert "__OTEL_SERVICE_NAME__" not in rendered
    assert not (tree[0] / "dist" / "servicemonitor-rendered.yaml").exists()
    assert re.search(r'METRICS_ENABLED\n\s+value: "false"', rendered, re.MULTILINE)
    assert "Metrics off" in r.stdout
    assert 'value: "false"' in rendered or "value: false" in rendered
    assert "__RERANK_" not in rendered
    assert rendered_env(rendered, "agent")["RERANK_ENDPOINT_ORDER"] == "score_first"
    assert "__RERANK_ENDPOINT_ORDER__" not in rendered
    for env_name in ("LLM_API_KEY", "EMBED_API_KEY", "RERANK_API_KEY"):
        assert env_name not in rendered
    assert "__GATEWAY_API_KEY_SECRET__" not in rendered
    assert "QDRANT_API_KEY" in rendered
    assert "RERANK_MODEL" in rendered
    assert "Gateway keys off" in r.stdout


def test_a_deploy_with_the_site_evaluation_on_installs_its_cronjob_and_starts_no_job(tree):
    """The deploy installs the CronJob through Helm and starts no run: no client call
    creates a Job (a run by hand is site_eval.sh rehearse alone)."""
    result = _run(tree, ("SITE_EVAL_ENABLED", "true"))
    assert result.returncode == 0, result.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    # The evaluation was rendered into the release, so the proof below is not vacuous.
    assert re.search(r"(?m)^kind: CronJob\nmetadata:\n  name: rag-site-eval$", rendered)
    args = _helm_log(tree).splitlines()
    assert "upgrade" in args
    created = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "create"]
    assert not {"job", "jobs", "job.batch", "jobs.batch"} & set(created), created
    assert not any(arg.startswith(("--from=cronjob", "job/")) for arg in args)


# --------------------------------------------- OpenObserve / tracing


def test_tracing_on_deploys_openobserve_and_off_removes_it(tree):
    r = _run(tree)
    assert r.returncode == 0, r.stderr
    oo = (tree[0] / "dist" / "openobserve-rendered.yaml").read_text()
    agent = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "reg.internal/openobserve/openobserve:v1.2.0" in oo
    assert "namespace: ns" in oo
    assert_no_placeholders(oo)
    assert_no_placeholders(agent)
    assert "deploy/openobserve" in _helm_log(tree)
    # The collector scrapes /metrics: metrics off renders no otelcol, so no wait
    # and no image check for it; metrics on waits for it.
    assert "deploy/otelcol" not in _helm_log(tree)
    on = _run(tree, ("METRICS_ENABLED", "true"))
    assert on.returncode == 0, on.stderr
    assert "deploy/otelcol" in _helm_log(tree)
    assert "name: otelcol" in (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "name: otelcol" not in agent
    # The off sentinel renders no backend and waits for none.
    off = _run(tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "off"))
    assert off.returncode == 0, off.stderr
    assert not (tree[0] / "dist" / "openobserve-rendered.yaml").exists()
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert rendered_env(rendered, "agent")["OTEL_EXPORTER_OTLP_ENDPOINT"] == ""
    assert "OpenObserve not deployed" in off.stdout
    # An external OTLP endpoint (tracing.endpoint escape hatch) renders no
    # backend either: no Secret check, identity check, render or rollout wait.
    ext = _run(tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.platform:4318"))
    assert ext.returncode == 0, ext.stderr
    assert not (tree[0] / "dist" / "openobserve-rendered.yaml").exists()
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert rendered_env(rendered, "agent")["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://collector.platform:4318"
    assert "name: openobserve" not in rendered and "name: otelcol" not in rendered
    assert "OpenObserve not deployed" in ext.stdout


@pytest.mark.parametrize("role", ["openobserve", "otelcol"])
def test_missing_registry_image_refuses_before_any_mutation(tree, role):
    """pipeline --skip-load / standalone deploy against an empty or partial
    registry refuses before mutation; the next run with the image loaded deploys."""
    _release(tree)
    _put_registry(tree, role, None)
    metrics = (("METRICS_ENABLED", "true"),)  # otelcol renders only with metrics on
    result = _run(tree, *metrics)
    assert result.returncode != 0
    assert f"cannot read back registry image {ROLE_REFS[role]}" in result.stderr
    assert _mutations(tree) == []
    _load_all(tree)
    assert _run(tree, *metrics).returncode == 0


# OpenObserve v1.2.0 crash-loops on a weak root password: refuse it up front with a
# stable code and never echo the value.
@pytest.mark.parametrize("password", ["abcdef0123456789abcdef", "Short1!", "NOLOWER-123", "nodigit-Aaaa",
                                     "NoSpecial123x", "x" * 129 + "Aa1!"])
def test_weak_openobserve_root_password_refuses_before_any_mutation(tree, password):
    r = _run(tree, ("OO_PASSWORD_B64", b64(password)))
    assert r.returncode != 0
    assert "E_OPENOBSERVE_WEAK_PASSWORD" in r.stderr
    assert password not in r.stdout + r.stderr and b64(password) not in r.stdout + r.stderr
    assert _mutations(tree) == []
    assert "upgrade" not in _helm_log(tree)
    ok = _run(tree, ("OO_PASSWORD_B64", b64("Strong-pass-1")))
    assert ok.returncode == 0, ok.stderr
    # Tracing off or an external endpoint never reads the Secret.
    off = _run(tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "off"), ("OO_PASSWORD_B64", b64(password)))
    assert off.returncode == 0, off.stderr


@pytest.mark.parametrize("missing_key", ["root-user-email", "root-user-password", "otlp-headers", "metrics-auth"])
def test_missing_openobserve_credentials_refuse_before_any_mutation(tree, missing_key):
    r = _run(tree, ("MISSING_KEY", missing_key))
    assert r.returncode != 0
    assert "E_OPENOBSERVE_CREDENTIALS" in r.stderr
    assert "openobserve-credentials" in r.stderr
    assert _mutations(tree) == []
    # Tracing off does not need the Secret; the next ordinary run succeeds.
    ok = _run(tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "off"), ("MISSING_KEY", missing_key))
    assert ok.returncode == 0, ok.stderr


class _OpenObserve(BaseHTTPRequestHandler):
    """The dashboards API as v1.1.2 answers it: without a title it lists the folder "default"
    only, with one every folder, by substring; a stale hash is refused."""

    def _answer(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self):
        boards, url = self.server.boards, urlsplit(self.path)
        query = dict(parse_qsl(url.query))
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "null")
        if self.headers.get("Authorization") != "Basic " + b64(f"test-user:{self.server.password}"):
            return self._answer(401, {"message": "upstream-text"})
        if self.command == "GET":
            wanted = query.get("title", "").lower()
            return self._answer(200, {"dashboards": [
                board for board in boards if wanted in board["title"].lower()
                and (wanted or board["folder_id"] == "default")]})
        if self.command == "POST":
            boards.append({"title": body["title"], "dashboard_id": f"id{len(boards)}", "hash": "1",
                           "folder_id": query["folder"], "body": body})
            return self._answer(200, {})
        board = next(b for b in boards if b["dashboard_id"] == url.path.rpartition("/")[2])
        if query["hash"] != board["hash"]:
            return self._answer(409, {"message": "upstream-text"})
        board.update(folder_id=query["folder"], hash=board["hash"] + "1", body=body)
        return self._answer(200, {})

    do_GET = do_POST = do_PUT = _handle

    def log_message(self, *args):
        pass


def test_a_deploy_loads_the_dashboard_and_a_failed_load_only_warns(tree):
    server = HTTPServer(("127.0.0.1", 0), _OpenObserve)
    server.boards, server.password = [], "Test-pass1"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = (("OO_LOADER", str(REPO / "scripts/load_dashboard.py")),
           ("OO_URL", f"http://127.0.0.1:{server.server_port}"))
    try:
        first = _run(tree, *env, ("OPENOBSERVE_RETENTION_DAYS", "30"), ("METRICS_ENABLED", "true"))
        assert first.returncode == 0 and '"Model performance": created' in first.stdout, first.stderr
        assert "OpenObserve keeps traces and metrics for 30 days (OPENOBSERVE_RETENTION_DAYS); older data is deleted" in first.stdout
        # A person moves it to a folder of the team, edits it and keeps a copy under another title.
        (board,) = server.boards
        shipped = json.loads((REPO / "scripts/dashboards/model_performance.json").read_text())
        # The panel on the feedback store's clean-up comes only where the collector reads that service.
        purge = [panel["id"] for panel in shipped["tabs"][0]["panels"] if "rag_feedback_purge" in str(panel["queries"])]
        assert len(purge) == 1 and purge[0] not in str(board["body"])
        assert len(board["body"]["tabs"][0]["panels"]) == len(shipped["tabs"][0]["panels"]) - 1
        board.update(folder_id="team", hash="7", body={"edited": True})
        copy = {**board, "title": "Model performance (ours)", "dashboard_id": "copy"}
        server.boards.append(dict(copy))
        by_hand = _run(tree, *env, ("FEEDBACK_ENABLED", "true"), ("METRICS_ENABLED", "true"), script="dashboard.sh")
        assert by_hand.returncode == 0 and "updated in place" in by_hand.stdout, by_hand.stderr
        assert server.boards == [{**board, "folder_id": "team",
                                  "body": {**shipped, "dashboardId": board["dashboard_id"]}}, copy]
        # The Secret's password is not OpenObserve's: the deploy ends well with one warning.
        wrong = ("OO_PASSWORD_B64", b64("Wrong-pass-1"))
        warned = _run(tree, *env, wrong)
        assert warned.returncode == 0 and "Next: " in warned.stdout
        (warning,) = [line for line in warned.stderr.splitlines() if line.startswith("WARNING")]
        assert "refused the credentials of Secret openobserve-credentials" in warning
        assert warning.endswith("sh scripts/airgap/dashboard.sh")
        refused = _run(tree, *env, wrong, script="dashboard.sh")
        assert refused.returncode == 1 and refused.stderr.startswith("FAIL: the OpenObserve dashboard was not loaded")
        shown = warned.stdout + warned.stderr + refused.stdout + refused.stderr + _helm_log(tree)
        assert not [text for text in ("Wrong-pass-1", b64("Wrong-pass-1"), "upstream-text") if text in shown]
        assert len(server.boards) == 2
        # A client call that hangs is stopped on this host and is a warning like any other.
        for call, reason in (("root-user-email", "cannot read root-user-email"), ("root-user-password", "cannot read root-user-email"),
                             ("load_dashboard.py", "the load did not end in time and was stopped.")):
            tree[1].unlink()
            hung = _run(tree, *env, ("CLIENT_HANGS", call), ("AIRGAP_TEST_CLIENT_LIMIT_S", "1"))
            assert hung.returncode == 0 and "Next: " in hung.stdout, call
            assert f"dashboard was not loaded: {reason}" in hung.stderr
    finally:
        server.shutdown()
        server.server_close()
    # No bundled OpenObserve: nothing to load, and the command by hand says so.
    tree[1].unlink()
    off = ("OTEL_EXPORTER_OTLP_ENDPOINT", "off")
    assert _run(tree, off).returncode == 0 and "load_dashboard" not in _helm_log(tree)
    assert "no bundled OpenObserve" in _run(tree, off, script="dashboard.sh").stderr


# ------------------------------------------------------- ServiceMonitor


def test_metrics_enabled_deploys_servicemonitor_and_wires_env(tree):
    r = _run(tree, ("METRICS_ENABLED", "true"))
    assert r.returncode == 0, r.stderr
    sm = (tree[0] / "dist" / "servicemonitor-rendered.yaml").read_text()
    agent = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "kind: ServiceMonitor" in sm
    assert "path: /metrics" in sm
    assert "namespace: ns" in sm
    assert_no_placeholders(sm)
    assert re.search(r'METRICS_ENABLED\n\s+value: "true"', agent, re.MULTILINE)
    assert_no_placeholders(agent)
    # Only the literal "true" opts in: "false"/"1"/empty all stay off.
    for value in ("false", "1", ""):
        (tree[0] / "dist" / "servicemonitor-rendered.yaml").unlink(missing_ok=True)
        off = _run(tree, ("METRICS_ENABLED", value))
        assert off.returncode == 0, off.stderr
        assert not (tree[0] / "dist" / "servicemonitor-rendered.yaml").exists()


# ------------------------------------------------------- gateway keys (LiteLLM)


def test_gateway_keys_wired_when_secret_set(tree):
    r = _run(tree, ("GATEWAY_API_KEY_SECRET", "gateway-api-keys"))
    assert r.returncode == 0, r.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    for env_name, data_key in (
        ("LLM_API_KEY", "llm-api-key"),
        ("EMBED_API_KEY", "embed-api-key"),
        ("RERANK_API_KEY", "rerank-api-key"),
    ):
        # Exercise key-before-name ordering in the Secret reference.
        assert rendered_env(rendered, "agent")[env_name] == {
            "secretKeyRef": {"key": data_key, "name": "gateway-api-keys"}
        }
    assert "__GATEWAY_API_KEY_SECRET__" not in rendered
    assert_no_placeholders(rendered)
    assert "Gateway keys wired" in r.stdout


def _policy_inventory(tree, **meta_extra):
    path = tree[0] / "existing-policy.json"
    path.write_text(json.dumps({"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
         "metadata": {"name": name, "namespace": "ns", **meta_extra}}
        for name in ("rag-agent-ingress", "rag-qdrant-ingress")
    ]}))
    return str(path)


def test_agent_networkpolicy_is_rendered_by_default_and_announced(tree):
    """Default ON, in the one rendered application manifest."""
    r = _run(tree)
    assert r.returncode == 0, r.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "kind: NetworkPolicy" in rendered and "name: rag-agent-ingress" in rendered
    assert "==> NetworkPolicy rag-agent-ingress: agent HTTP 8080 only from this namespace" in r.stdout
    assert "name: rag-qdrant-ingress" in rendered
    assert "==> Qdrant NetworkPolicy rag-qdrant-ingress: Qdrant 6333 and 6334 only from" in r.stdout


def test_next_ordinary_deploy_adopts_the_owned_networkpolicy(tree):
    """The second deploy finds the release's own policy in the live inventory
    and must proceed: it must be in check_app_ownership.ALLOWED (lifecycle,
    not just first install)."""
    inventory = _policy_inventory(tree, annotations={
        "meta.helm.sh/release-name": "mainframe-rag", "meta.helm.sh/release-namespace": "ns"},
        labels={"app.kubernetes.io/managed-by": "Helm"})
    r = _run(tree, ("OWNERSHIP_FILE", inventory))
    assert r.returncode == 0, r.stderr
    log = _helm_log(tree)
    assert "upgrade" in log and "ownership preflight refused" not in r.stderr


@pytest.mark.parametrize("foreign", [
    {"annotations": {"meta.helm.sh/release-name": "other"}},
    {"annotations": {"meta.helm.sh/release-namespace": "elsewhere"}},
    {"ownerReferences": [{"name": "operator"}]},
    {"labels": {"app.kubernetes.io/managed-by": "other"}},
])
def test_foreign_networkpolicy_is_refused_before_any_mutation(tree, foreign):
    r = _run(tree, ("OWNERSHIP_FILE", _policy_inventory(tree, **foreign)))
    assert r.returncode != 0
    assert "ownership preflight refused" in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_other_networkpolicy_names_are_not_application_inventory(tree):
    path = tree[0] / "existing.json"
    path.write_text(json.dumps({"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
         "metadata": {"name": "site-default-deny", "namespace": "ns"}}]}))
    r = _run(tree, ("OWNERSHIP_FILE", str(path)))
    assert r.returncode != 0
    assert "upgrade" not in _helm_log(tree)


def test_disabling_the_networkpolicy_leaves_removal_to_the_release(tree):
    """Helm owns the policy it created: the disabled render omits it, the
    release upgrade prunes it, and the deploy needs no extra cleanup entry
    (the disabled-cleanup inventory stays for pre-Helm legacy objects)."""
    r = _run(tree, ("AGENT_NETWORK_POLICY", "false"))
    assert r.returncode == 0, r.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    # AGENT_NETWORK_POLICY governs the agent and Qdrant ingress policies (docs/deploy.md
    # #agent-networkpolicy); the OpenObserve egress-deny policy is its own
    # object and stays rendered.
    assert "name: rag-agent-ingress" not in rendered and "name: rag-qdrant-ingress" not in rendered
    assert "==> Qdrant NetworkPolicy off (AGENT_NETWORK_POLICY=false)" in r.stdout
    assert "name: openobserve-egress-deny" in rendered
    assert "off (AGENT_NETWORK_POLICY=false)" in r.stdout
    assert "upgrade" in _helm_log(tree)
    assert "NetworkPolicy" not in (tree[0] / "dist/app-disabled-cleanup.json").read_text()


def test_networkpolicy_allowed_namespaces_reach_the_rendered_manifest(tree):
    r = _run(tree, ("AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES", "mcp,tools-1"))
    assert r.returncode == 0, r.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert 'kubernetes.io/metadata.name: "mcp"' in rendered
    assert 'kubernetes.io/metadata.name: "tools-1"' in rendered
    assert "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES (mcp,tools-1)" in r.stdout


@pytest.mark.parametrize("env", [
    (("AGENT_NETWORK_POLICY", "maybe"),),
    (("AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES", "Bad_Name"),),
    (("AGENT_NETWORK_POLICY", "false"), ("AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES", "mcp")),
])
def test_invalid_networkpolicy_selection_fails_before_any_mutation(tree, env):
    r = _run(tree, *env)
    assert r.returncode != 0
    log = _helm_log(tree)
    assert "upgrade" not in log and "new-project" not in log


@pytest.mark.parametrize("ownership", ["legacy", "ours", "other-release", "controller", "other-manager"])
def test_app_adoption_checks_ownership_before_any_release_mutation(tree, ownership):
    meta = {"name": "rag-agent", "namespace": "ns"}
    if ownership in ("ours", "other-release", "other-namespace"):
        meta["annotations"] = {
            "meta.helm.sh/release-name": "other" if ownership == "other-release" else "mainframe-rag",
            "meta.helm.sh/release-namespace": "other" if ownership == "other-namespace" else "ns",
        }
    if ownership == "controller":
        meta["ownerReferences"] = [{"name": "operator"}]
    if ownership == "other-manager":
        meta["labels"] = {"app.kubernetes.io/managed-by": "other"}
    inventory = tree[0] / "existing.json"
    inventory.write_text(json.dumps({"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta},
    ]}))
    result = _run(tree, ("OWNERSHIP_FILE", str(inventory)))
    allowed = ownership in ("legacy", "ours")
    assert (result.returncode == 0) == allowed, result.stderr
    log = _helm_log(tree)
    assert ("upgrade" in log) == allowed
    if allowed:
        assert "--take-ownership" in log
        assert "--server-side=false" in log
    else:
        assert "ownership preflight refused" in result.stderr


@pytest.mark.parametrize("key", ["llm-api-key", ".dockerconfigjson"])
def test_missing_referenced_secret_key_blocks_before_mutation(tree, key):
    result = _run(tree, ("GATEWAY_API_KEY_SECRET", "gateway-keys"),
                  ("PULL_SECRET", "registry-pull"), ("MISSING_KEY", key))
    assert result.returncode != 0
    assert "required Secret key is missing or empty" in result.stderr
    assert "upgrade" not in _helm_log(tree)


def test_invalid_schema_fails_before_namespace_or_release_mutation(tree):
    result = _run(tree, ("RERANK_ENDPOINT_ORDER", "invalid"))
    assert result.returncode != 0
    log = _helm_log(tree)
    assert "upgrade" not in log
    assert "new-project" not in log
    assert "create" not in log


def test_model_revision_yaml_characters_round_trip(tree):
    revision = 'release: #tag | a & b "quoted"\nsecond line'
    result = _run(tree, ("EMBED_MODEL_REVISION", revision), ("EMBED_MODEL", "true"))
    assert result.returncode == 0, result.stderr
    rendered = (tree[0] / "dist/agent-rendered.yaml").read_text()
    assert rendered_env(rendered, "agent")["EMBED_MODEL_REVISION"] == revision
    assert rendered_env(rendered, "agent")["EMBED_MODEL"] == "true"


def test_corrupt_ownership_inventory_blocks_mutation(tree):
    inventory = tree[0] / "existing.json"
    inventory.write_text('{"kind":"List"}')
    result = _run(tree, ("OWNERSHIP_FILE", str(inventory)))
    assert result.returncode != 0
    assert "ownership preflight refused" in result.stderr
    assert "upgrade" not in _helm_log(tree)


def test_old_helm_fails_before_any_release_mutation(tree):
    helm = tree[0] / "bin/helm"
    helm.write_text(helm.read_text().replace('case "$1" in',
        'if [ "$1" = version ]; then echo v3.19.0; exit 0; fi\ncase "$1" in'))
    result = _run(tree)
    assert result.returncode != 0
    assert "Helm 4 is required" in result.stderr
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize("owner", ["legacy", "other", "controller"])
def test_disabled_legacy_resources_are_checked_then_cleaned_after_rollout(tree, owner):
    meta = {"name": "jaeger", "namespace": "ns"}
    if owner == "other":
        meta["annotations"] = {"meta.helm.sh/release-name": "another"}
    if owner == "controller":
        meta["ownerReferences"] = [{"name": "operator"}]
    path = tree[0] / "disabled.json"
    path.write_text(json.dumps({"kind": "List", "items": [
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": meta,
         "spec": {"unrelated": "must not enter deletion file"}},
    ]}))
    result = _run(tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "off"), ("DISABLED_FILE", str(path)))
    log = _helm_log(tree)
    if owner in ("other", "controller"):
        assert result.returncode != 0
        assert "upgrade" not in log
        assert "delete" not in log
    else:
        assert result.returncode == 0, result.stderr
        cleanup = json.loads((tree[0] / "dist/app-disabled-cleanup.json").read_text())
        assert cleanup["items"] == [{"apiVersion": "apps/v1", "kind": "Deployment",
                                      "metadata": {"name": "jaeger", "namespace": "ns"}}]
        assert log.index("delete") > log.index("rollout") > log.index("upgrade")


@pytest.mark.parametrize("failure", ["DISCOVERY_FAIL", "DISABLED_READ_FAIL", "ACTIVE_READ_FAIL"])
def test_disabled_resource_read_failures_block_mutations(tree, failure):
    result = _run(tree, (failure, "1"))
    assert result.returncode != 0
    assert "upgrade" not in _helm_log(tree)
    assert "delete" not in _helm_log(tree)


def test_forbidden_servicemonitor_read_is_a_notice_for_namespace_admins(tree):
    """OpenShift's namespace admin role cannot read monitoring.coreos.com.
    The disabled ServiceMonitor check becomes a notice; deploy proceeds and the
    client's text (it names the user) is not echoed."""
    result = _run(tree, ("SM_READ", "forbidden"))
    assert result.returncode == 0, result.stderr
    assert "may not read ServiceMonitors (Forbidden)" in result.stdout
    assert "site-user" not in result.stdout + result.stderr
    log = _helm_log(tree)
    assert "upgrade" in log
    assert "delete" not in log


def test_other_servicemonitor_read_error_still_blocks_mutations(tree):
    result = _run(tree, ("SM_READ", "fail"))
    assert result.returncode != 0
    assert "cannot read disabled ServiceMonitor rag-agent (unexpected client error)" in result.stderr
    assert "10.0.0.1" not in result.stdout + result.stderr
    assert "upgrade" not in _helm_log(tree)


def test_readable_owned_leftover_servicemonitor_is_still_cleaned(tree):
    path = tree[0] / "sm.json"
    path.write_text(json.dumps({"apiVersion": "monitoring.coreos.com/v1", "kind": "ServiceMonitor",
                                "metadata": {"name": "rag-agent", "namespace": "ns"}}))
    result = _run(tree, ("SM_FILE", str(path)))
    assert result.returncode == 0, result.stderr
    cleanup = json.loads((tree[0] / "dist/app-disabled-cleanup.json").read_text())
    assert {"apiVersion": "monitoring.coreos.com/v1", "kind": "ServiceMonitor",
            "metadata": {"name": "rag-agent", "namespace": "ns"}} in cleanup["items"]
    log = _helm_log(tree)
    assert log.index("delete") > log.index("rollout") > log.index("upgrade")


def test_disabled_cleanup_never_accepts_a_pvc(tree):
    path = tree[0] / "disabled.json"
    path.write_text(json.dumps({"kind": "List", "items": [
        {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
         "metadata": {"name": "jaeger-badger", "namespace": "ns"}},
    ]}))
    result = _run(tree, ("DISABLED_FILE", str(path)))
    assert result.returncode != 0
    assert "upgrade" not in _helm_log(tree)
    assert "delete" not in _helm_log(tree)


def _no_sleep(tree):
    sleep = tree[0] / "bin/sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n")
    sleep.chmod(0o755)


def test_deploy_ends_after_the_answers_of_the_old_agent_pods(tree):
    _no_sleep(tree)
    leaving = tree[0] / "leaving"
    leaving.write_text("300 rag-agent-old\n300 rag-agent-old\n")
    result = _run(tree, ("LEAVING", str(leaving)))
    assert result.returncode == 0, result.stderr
    assert "Waiting for 1 old agent pod(s), at most 300s" in result.stdout
    assert leaving.read_text() == "", "deploy went on while an old pod was still there"


@pytest.mark.parametrize(("replicas", "leaving", "ends"), [
    pytest.param("3 1", "300 rag-agent-old\n", 0, id="an-old-pod-still-answers"),
    pytest.param("3 1", "", 1, id="the-new-pod-does-not-start"),
    pytest.param("3 2", "", 0, id="another-new-pod-started-and-no-old-one-leaves"),
])
def test_agent_rollout_that_waits_for_old_pods_is_waited_for_again(tree, replicas, leaving, ends):
    """In a full namespace quota a new pod starts only when an old one is gone."""
    _no_sleep(tree)
    stalls, old = tree[0] / "stalls", tree[0] / "leaving"
    stalls.write_text("once\n")
    old.write_text(leaving)
    result = _run(tree, ("AGENT_STALLS", str(stalls)), ("LEAVING", str(old)), ("AGENT_REPLICAS", replicas))
    assert (result.returncode != 0) is bool(ends), result.stderr
    assert ("rollout of deploy/rag-agent did not succeed within 300s" in result.stderr) is bool(ends)
    assert ("The agent rollout goes on: old pods finish" in result.stdout) is bool(leaving)


def test_legacy_cleanup_waits_for_successful_rollouts(tree):
    path = tree[0] / "disabled.json"
    path.write_text(json.dumps({"kind": "List", "items": [
        {"apiVersion": "apps/v1", "kind": "Deployment",
         "metadata": {"name": "jaeger", "namespace": "ns"}},
    ]}))
    result = _run(tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "off"),
                  ("DISABLED_FILE", str(path)), ("ROLLOUT_FAIL", "1"))
    assert result.returncode != 0
    log = _helm_log(tree)
    assert "upgrade" in log
    assert "delete" not in log


def test_shared_gateway_aliases_and_secret_reach_requests(tree):
    import httpx2

    from rosetta.agent.answer import HttpxLLMClient
    from rosetta.config import Settings
    from rosetta.ingest.embed import VllmEmbedder
    from rosetta.ports import ChatMessage
    from tests.helpers_airgap import rendered_container

    extras = [
        ("EMBED_BASE_URL", ""),  # no explicit override: the shared gateway applies
        ("GATEWAY_BASE_URL", "https://sample-api/v1/"),
        ("GATEWAY_API_KEY_SECRET", "shared-gateway"),
        ("GATEWAY_API_KEY_SECRET_KEY", "api-key"),
        ("EMBED_MODEL", "embedding-v1"),
        ("LLM_MODEL_REASONING", "code"),
    ]
    result = _run(tree, *extras)
    assert result.returncode == 0, result.stderr
    rendered = (tree[0] / "dist/agent-rendered.yaml").read_text()
    scalars = rendered_env(rendered, "agent")
    for key in ("EMBED_BASE_URL", "LLM_BASE_URL", "RERANK_BASE_URL"):
        assert scalars[key] == "https://sample-api/v1/"
    assert scalars["EMBED_MODEL"] == "embedding-v1"
    assert scalars["LLM_MODEL_REASONING"] == "code"
    env = {entry["name"]: entry for entry in rendered_container(rendered, "agent")["env"]}
    for key in ("EMBED_API_KEY", "LLM_API_KEY", "RERANK_API_KEY"):
        assert env[key]['valueFrom']['secretKeyRef'] == {'name': 'shared-gateway', 'key': 'api-key'}
    seen = []

    def respond(request):
        body = json.loads(request.content)
        seen.append((str(request.url), body["model"], request.headers["Authorization"]))
        if request.url.path == "/v1/embeddings":
            return httpx2.Response(200, json={"data": [{"index": 0, "embedding": [0.25, 0.75]}]})
        assert request.url.path == "/v1/chat/completions"
        # A buffered answer is read from the streamed wire.
        sse = ('data: {"choices": [{"delta": {"content": "Synthetic answer"}}]}\n\n'
               'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\n'
               "data: [DONE]\n\n")
        return httpx2.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    # Simulate Kubernetes resolving the single referenced Secret, then use
    # real runtime clients/HTTP serialization with an in-process transport.
    settings = Settings(
        _env_file=None, embed_base_url=scalars["EMBED_BASE_URL"],
        embed_model=scalars["EMBED_MODEL"], llm_base_url=scalars["LLM_BASE_URL"],
        llm_model_reasoning=scalars["LLM_MODEL_REASONING"], llm_stream=False,
        embed_api_key="synthetic-shared-key", llm_api_key="synthetic-shared-key",
    )
    with httpx2.Client(transport=httpx2.MockTransport(respond)) as client:
        assert VllmEmbedder(settings, client=client).dense(["Synthetic input"]) == [[0.25, 0.75]]
        answer = HttpxLLMClient(settings, client=client).chat([ChatMessage(role="user", content="Hello")])
        assert answer.content == "Synthetic answer"
    assert seen == [
        ("https://sample-api/v1/embeddings", "embedding-v1", "Bearer synthetic-shared-key"),
        ("https://sample-api/v1/chat/completions", "code", "Bearer synthetic-shared-key"),
    ]


def test_shared_gateway_specific_url_and_caller_override_win(tree):
    path = tree[0] / "gateway.env"
    path.write_text("GATEWAY_BASE_URL=https://file-gateway/v1\nGATEWAY_API_KEY_SECRET_KEY=file-key\n")
    result = _run(tree, ("AIRGAP_ENV", str(path)), ("EMBED_BASE_URL", ""),
                  ("GATEWAY_BASE_URL", "https://caller-gateway/v1"),
                  ("LLM_BASE_URL", "https://reasoning-override/v1"),
                  ("LLM_MODEL_REASONING", "code"),
                  ("GATEWAY_API_KEY_SECRET", "shared"), ("GATEWAY_API_KEY_SECRET_KEY", "caller-key"))
    assert result.returncode == 0, result.stderr
    rendered = (tree[0] / "dist/agent-rendered.yaml").read_text()
    values = rendered_env(rendered, "agent")
    assert values["EMBED_BASE_URL"] == "https://caller-gateway/v1"
    assert values["LLM_BASE_URL"] == "https://reasoning-override/v1"
    assert 'key: "caller-key"' in rendered
    assert "file-key" not in rendered


def test_missing_shared_gateway_key_blocks_before_mutation(tree):
    result = _run(tree, ("AIRGAP_DRYRUN", "0"),
                  ("GATEWAY_API_KEY_SECRET", "shared"), ("GATEWAY_API_KEY_SECRET_KEY", "shared-key"),
                  ("MISSING_KEY", "shared-key"))
    assert result.returncode != 0
    assert "required Secret key is missing or empty: shared-key" in result.stderr
    log = _helm_log(tree)
    assert "upgrade" not in log and "apply" not in log


@pytest.mark.parametrize("key,secret", [('bad"key', "shared"), ("api-key", "")])
def test_invalid_shared_gateway_key_refuses_before_commands(tree, key, secret):
    result = _run(tree, ("GATEWAY_API_KEY_SECRET", secret), ("GATEWAY_API_KEY_SECRET_KEY", key))
    assert result.returncode != 0
    assert "GATEWAY_API_KEY_SECRET_KEY" in result.stderr
    assert not tree[1].exists()


# --------------------------------- Decoupled backends


def test_upgrade_from_bundled_jaeger_removes_it_after_rollout(tree):
    # Leftover Jaeger objects are removed only after the release is upgraded
    # and the workloads rolled out; the retained Jaeger PVC is never listed.
    path = tree[0] / "disabled.json"
    path.write_text(json.dumps({"kind": "List", "items": [
        {"apiVersion": "apps/v1", "kind": "Deployment",
         "metadata": {"name": "jaeger", "namespace": "ns"}},
    ]}))
    r = _run(tree, ("DISABLED_FILE", str(path)))
    assert r.returncode == 0, r.stderr
    cleanup = json.loads((tree[0] / "dist/app-disabled-cleanup.json").read_text())
    assert [i["kind"] for i in cleanup["items"]] == ["Deployment"]
    log = _helm_log(tree)
    assert log.index("delete") > log.index("rollout") > log.index("upgrade")
    assert "jaeger-badger" not in log


# ----------------------------------------------------- console Route

SERVICE_CA = "-----BEGIN CERTIFICATE-----\nU0VSVklDRS1DQQ==\n-----END CERTIFICATE-----"
GOOD_PIN = "sha256:" + "b" * 64


def _route(name="rag-agent", *, to="rag-agent", port="oauth", termination="reencrypt",
           insecure="Redirect", ca=SERVICE_CA, alternates=()):
    spec = {
        "to": {"kind": "Service", "name": to},
        "port": {"targetPort": port},
        "tls": {"termination": termination, "insecureEdgeTerminationPolicy": insecure,
                "destinationCACertificate": ca + "\n"},
    }
    if alternates:
        spec["alternateBackends"] = [{"kind": "Service", "name": n} for n in alternates]
    return {"apiVersion": "route.openshift.io/v1", "kind": "Route",
            "metadata": {"name": name, "namespace": "ns"}, "spec": spec}


def _write_json(tree, name, document):
    path = tree[0] / name
    path.write_text(json.dumps(document))
    return str(path)


def _route_list(tree, *routes):
    return _write_json(tree, "routes.json", {"apiVersion": "v1", "kind": "List", "items": list(routes)})


@pytest.mark.parametrize(("backend", "port", "route_on"), [
    ("rag-agent", "http", False),
    ("rag-agent-pods", "8080", False),
    ("qdrant", "6333", False), ("qdrant-headless", "6333", False),
    # The content store is a protected Service whether or not it is enabled.
    ("rag-feedback", "8080", False), ("rag-feedback", "8080", True),
    # The console front end is a protected Service too.
    ("rag-openwebui", "https", True), ("rag-openwebui", "https", False),
], ids=["agent", "agent-pods", "qdrant", "qdrant-headless",
        "feedback-off", "feedback-on", "openwebui-route-on", "openwebui-route-off"])
def test_other_routes_to_a_protected_service_refuse_before_any_mutation(tree, backend, port, route_on):
    routes = _route_list(tree, _route("shortcut", to=backend, port=port))
    if route_on:
        r = _owui_deploy(tree, ("ROUTES_FILE", routes))
    else:
        r = _run(tree, ("ROUTES_FILE", routes))
    assert r.returncode != 0
    assert "Route shortcut exposes a protected Service" in r.stderr
    assert _mutations(tree) == []


def test_route_with_a_protected_alternate_backend_refuses_before_mutation(tree):
    routes = _route_list(tree, _route("docs", to="docs-site", alternates=("qdrant",)))
    r = _run(tree, ("ROUTES_FILE", routes))
    assert r.returncode != 0
    assert "Route docs exposes" in r.stderr
    assert _mutations(tree) == []


# ------------------------------------------- Open WebUI front end

OWUI_HOST = "docs.apps.example.internal"
OWUI_PIPE = "class Pipe:\n    pass\n"
OWUI_ENV = (
    ("OPENWEBUI_ENABLED", "true"), ("OPENWEBUI_SECRET", "owui-secrets"),
    ("OPENWEBUI_HOST", OWUI_HOST),
    ("OPENWEBUI_OIDC_PROVIDER_URL", "https://idp.example.internal/.well-known/openid-configuration"),
    ("OPENWEBUI_OIDC_CLIENT_ID", "docs-frontend"), ("OPENWEBUI_OIDC_ALLOWED_ROLES", "staff"),
    ("OPENWEBUI_OIDC_ADMIN_ROLES", "docs-admins"), ("OPENWEBUI_IDP_EGRESS_CIDRS", "10.20.0.0/24"),
    ("SERVICE_CA", SERVICE_CA),
)
OWUI_ADMIN_KEY = "sk-synthetic-admin"
GROUP_STATEMENT = "Gs5_-" * 8  # the group statement's key (Secret rag-group-statement): 40 allowed characters


def _owui_route(*, host=OWUI_HOST, **kw):
    route = _route("rag-openwebui", **{"to": "rag-openwebui", "port": "https", **kw})
    route["spec"]["host"] = host
    return route


def _owui_deploy(tree, *extra, live=None, admin_key=True, pipe_text=OWUI_PIPE, run=None):
    root = tree[0]
    set_openwebui_pin(root, GOOD_PIN)
    pipe = root / "charts" / "rosetta" / "files" / "openwebui" / "docs_pipe.py"
    pipe.write_text(pipe_text)
    env = [*OWUI_ENV, ("OWUI_ROUTE_LIVE_FILE", live or _write_json(tree, "owui-route.json", _owui_route())),
           ("OWUI_EXEC_STDIN", str(root / "exec-stdin.txt")), ("FAKE_STATEMENT_B64", b64(GROUP_STATEMENT))]
    if admin_key:
        env.append(("OWUI_ADMIN_KEY_B64", b64(OWUI_ADMIN_KEY)))
    return (run or _run)(tree, *env, *extra)


def test_openwebui_enabled_deploy_renders_verifies_and_installs_the_pipe(tree):
    import hashlib

    r = _owui_deploy(tree, ("OWUI_OLD_POD_S", "300"))
    assert r.returncode == 0, r.stderr
    # The old pod is still ending: the operator reads why nobody can log in, and for how long at most.
    assert r.stdout.count("==> Open WebUI: waiting for the old pod to end, at most 300 s: it may be finishing "
                          "answers. Nobody can log in until the new pod is ready.\n") == 1
    rendered = (tree[0] / "dist/agent-rendered.yaml").read_text()
    for name in ("Deployment", "Route", "NetworkPolicy", "ConfigMap"):
        assert re.search(rf"kind: {name}\n(?:.*\n){{0,3}}  name: rag-openwebui", rendered), name
    # Stored content: the Route carries the namespace CA read from the cluster.
    assert "U0VSVklDRS1DQQ==" in rendered and f'host: "{OWUI_HOST}"' in rendered
    assert "Route rag-openwebui verified" in r.stdout
    log = _helm_log(tree)
    assert "deploy/rag-openwebui" in log
    assert log.index("deploy/rag-openwebui") > log.index("upgrade")
    # The installer runs with the repository Pipe hash; the key reaches it on
    # stdin only, never argv or output.
    sha = hashlib.sha256(OWUI_PIPE.encode()).hexdigest()
    assert f"python3\n/opt/rosetta/openwebui/provision_pipe.py\n{sha}" in log
    assert (tree[0] / "exec-stdin.txt").read_text() == OWUI_ADMIN_KEY
    assert OWUI_ADMIN_KEY not in log and OWUI_ADMIN_KEY not in r.stdout + r.stderr
    assert "docs Pipe installed" in r.stdout


# Domain-qualified AD group names (tokenGroups claim): a shell would drop a backslash
# outside single quotes (DOMAIN\group -> DOMAINgroup), so the documented form in airgap.env is
# single-quoted, and Task, the mapper and Helm must keep it as is.
QUALIFIED_ROLES = {"OPENWEBUI_OIDC_ALLOWED_ROLES": "CORP\\docs-users,CORP\\docs-readers",
                   "OPENWEBUI_OIDC_ADMIN_ROLES": "CORP\\docs-admins"}
QUALIFIED_CLAIMS = {"OPENWEBUI_OIDC_GROUP_CLAIM": "groups", "OPENWEBUI_OIDC_ROLES_CLAIM": "groups"}


@pytest.mark.parametrize("source", ["file", "environment", "task"])
def test_openwebui_domain_qualified_roles_reach_the_pod_verbatim(tree, source):
    import base64

    root, log = tree
    set_openwebui_pin(root, GOOD_PIN)
    (root / "charts/rosetta/files/openwebui/docs_pipe.py").write_text(OWUI_PIPE)
    base = [(k, v) for k, v in OWUI_ENV if k not in QUALIFIED_ROLES]
    base += [("OWUI_ROUTE_LIVE_FILE", _write_json(tree, "owui-route.json", _owui_route())),
             ("OWUI_EXEC_STDIN", str(root / "exec-stdin.txt")),
             ("OWUI_ADMIN_KEY_B64", base64.b64encode(OWUI_ADMIN_KEY.encode()).decode())]
    selected = {**QUALIFIED_ROLES, **QUALIFIED_CLAIMS}
    env_file = root / "airgap.env"
    if source == "file":
        # The documented airgap.env form: one single-quoted value per line.
        env_file.write_text("".join(f"{k}='{v}'\n" for k, v in selected.items()))
        result = _run(tree, ("AIRGAP_ENV", str(env_file)), *base)
    elif source == "environment":
        env_file.write_text("")
        result = _run(tree, ("AIRGAP_ENV", str(env_file)), *base, *selected.items())
    else:
        env_file.write_text("")
        shutil.copyfile(REPO / "Taskfile.yml", root / "Taskfile.yml")
        shutil.copytree(REPO / "taskfiles", root / "taskfiles")
        tools = root / "scripts/tools"
        tools.mkdir()
        for name in ("run-task.sh", "task-pin.txt"):
            shutil.copyfile(REPO / "scripts/tools" / name, tools / name)
        (root / ".tools/bin").mkdir(parents=True)
        (root / ".tools/bin/task").symlink_to(REPO / ".tools/bin/task")
        env = {"PATH": system_path(root / 'bin'), "HELM_LOG": str(log),
               "IMAGE_SHA": IMAGE_SHA, "INTERNAL_REGISTRY": "reg.internal", "NAMESPACE": "ns",
               "STORAGE_CLASS": "standard", "EMBED_MODEL": "embed", "DENSE_DIM": "64",
               "EMBED_MODEL_REVISION": "rev-1", "EMBED_BASE_URL": "http://vllm:8000/v1",
               "SKOPEO_REGISTRY": str(root / "registry"), "PODS_FILE": str(root / "pods.json"),
               "AIRGAP_ENV": str(env_file), **dict(base)}
        connected_checkout(env)  # a plain tree: the opt-out rides through Task
        # Task CLI variables (no shell between the caller and Task).
        result = subprocess.run(
            ["sh", str(tools / "run-task.sh"), "airgap:deploy",
             *[f"{k}={v}" for k, v in selected.items()]],
            capture_output=True, text=True, check=False, cwd=root, env=env)
    assert result.returncode == 0, result.stderr
    pod = rendered_env((root / "dist/agent-rendered.yaml").read_text(), "openwebui")
    assert {k: pod[k] for k in ("OAUTH_ALLOWED_ROLES", "OAUTH_ADMIN_ROLES", "OAUTH_ROLES_CLAIM",
                                "OAUTH_GROUP_CLAIM")} == {
        "OAUTH_ALLOWED_ROLES": "CORP\\docs-users,CORP\\docs-readers",
        "OAUTH_ADMIN_ROLES": "CORP\\docs-admins",
        "OAUTH_ROLES_CLAIM": "groups", "OAUTH_GROUP_CLAIM": "groups"}


def test_a_settings_file_with_a_line_that_is_no_setting_refuses_the_deploy_before_mutation(tree):
    """What each form is refused for: test_airgap_operator_config."""
    env_file = tree[0] / "airgap.env"
    env_file.write_text("OPENWEBUI_OIDC_ADMIN_ROLES=CORP\\docs-admins\n")
    r = _owui_deploy(tree, ("AIRGAP_ENV", str(env_file)))
    assert r.returncode != 0
    assert "line 1, OPENWEBUI_OIDC_ADMIN_ROLES: has a backslash outside single quotes" in r.stderr
    assert "CORP" not in r.stderr  # the value is never printed
    assert not _helm_log(tree)


@pytest.mark.parametrize("feedback", [False, True])
def test_openwebui_without_an_admin_key_says_the_pipe_is_not_installed(tree, feedback):
    """The Pipe of an earlier release goes on answering, so the notice says what the feedback store may miss."""
    r = _owui_deploy(tree, *(FEEDBACK_ENV if feedback else ()), admin_key=False)
    assert r.returncode == 0, r.stderr
    assert "docs Pipe NOT installed" in r.stdout and "goes on answering with it." in r.stdout
    assert ("chats may not be saved in the feedback store" in r.stdout) is feedback
    words = _helm_log(tree).split()   # the one exec is the OpenObserve dashboard's, in the agent
    assert [words[at + 2] for at, word in enumerate(words) if word == "exec"] == ["deploy/rag-agent"]


# Every file of ConfigMap rag-openwebui-pipe the deploy installs from. The kubelet swaps the
# projection at once, so one wait over all of them covers a prompts.json-only release that a
# Pipe-only wait would miss.
MOUNTED_FILES = ("docs_pipe.py", "provision_pipe.py", "prompts.json", "provision_prompts.py")


def _stale_mount(tree, *, stale_reads, wait="9", poll="1", stale_file="docs_pipe.py"):
    """The old release's Pipe files as the pod still sees them for `stale_reads`
    reads: `stale_file` differs from this release, the other one already matches."""
    root = tree[0]
    stale = root / "stale-mount"
    stale.mkdir()
    (root / "charts/rosetta/files/openwebui/docs_pipe.py").write_text(OWUI_PIPE)
    for name in MOUNTED_FILES:
        shutil.copy(root / "charts/rosetta/files/openwebui" / name, stale)
    with (stale / stale_file).open("a") as f:
        f.write("# old release\n")
    return (("OWUI_MOUNT_STALE_DIR", str(stale)), ("OWUI_MOUNT_STALE", str(stale_reads)),
            ("OWUI_MOUNT_READS", str(root / "mount-reads.txt")),
            ("AIRGAP_TEST_PIPE_MOUNT_WAIT_S", wait), ("AIRGAP_TEST_PIPE_MOUNT_POLL_S", poll))


def _mount_reads(tree):
    path = tree[0] / "mount-reads.txt"
    return int(path.read_text()) if path.exists() else 0


def test_openwebui_pipe_install_waits_for_the_mount_to_catch_up(tree):
    """After a Helm upgrade the kubelet can show the old Pipe for tens of
    seconds (51 s observed in a rehearsal); the deploy must wait for the new
    files, then install them."""
    r = _owui_deploy(tree, *_stale_mount(tree, stale_reads=2))
    assert r.returncode == 0, r.stderr
    assert _mount_reads(tree) == 3
    assert "waiting for the Open WebUI pod to see the new docs Pipe" in r.stdout
    assert "docs Pipe installed" in r.stdout
    log = _helm_log(tree)
    assert log.index("/opt/rosetta/openwebui/provision_pipe.py") > log.rindex("exec\ndeploy/rag-openwebui")


@pytest.mark.parametrize("stale_file", MOUNTED_FILES)
def test_openwebui_pipe_mount_that_never_catches_up_fails_without_installing(tree, stale_file):
    """The installers and the prompt file are mounted from the same ConfigMap: a
    stale one (the old release's checks or templates) is refused like a stale Pipe."""
    r = _owui_deploy(tree, *_stale_mount(tree, stale_reads=1000, wait="2", poll="1",
                                         stale_file=stale_file))
    assert r.returncode != 0
    assert ("the Open WebUI pod still mounts docs Pipe or shared-prompt files that differ from "
            "this release after 2 s; nothing was installed. Wait a minute, then re-run airgap:deploy") in r.stderr
    assert _mount_reads(tree) >= 2
    assert "/opt/rosetta/openwebui/provision_pipe.py" not in _helm_log(tree)
    assert "/opt/rosetta/openwebui/provision_prompts.py" not in _helm_log(tree)
    assert "docs Pipe installed" not in r.stdout


def test_openwebui_prompt_only_change_waits_for_the_mount_before_the_prompt_installer(tree):
    """A prompts.json-only release still waits for the new projection, then runs the prompt
    installer once and succeeds without a re-run."""
    r = _owui_deploy(tree, *_stale_mount(tree, stale_reads=2, stale_file="prompts.json"))
    assert r.returncode == 0, r.stderr
    assert _mount_reads(tree) == 3
    assert "waiting for the Open WebUI pod to see the new docs Pipe" in r.stdout
    assert "shared prompts converged" in r.stdout
    assert "waiting for the old pod" not in r.stdout  # it has ended already
    log = _helm_log(tree)
    assert log.count("/opt/rosetta/openwebui/provision_prompts.py") == 1
    assert log.index("/opt/rosetta/openwebui/provision_prompts.py") > log.rindex("exec\ndeploy/rag-openwebui")


def test_openwebui_pipe_mount_that_cannot_be_read_says_so_with_kubectl_s_error(tree):
    """An exec that never succeeds (RBAC, pod not running) is not a
    stale mount; the operator sees kubectl's own error, and nothing is installed."""
    r = _owui_deploy(tree, *_stale_mount(tree, stale_reads=0, wait="2", poll="1"),
                     ("OWUI_MOUNT_EXEC_FAIL", "1"))
    assert r.returncode != 0
    assert ("the docs Pipe files could not be read in the Open WebUI pod within 2 s; nothing "
            "was installed. Fix what kubectl reports, then re-run airgap:deploy. kubectl: Error from "
            'server (Forbidden): pods "rag-openwebui-0" is forbidden') in r.stderr
    assert "differs from this release" not in r.stderr
    assert "/opt/rosetta/openwebui/provision_pipe.py" not in _helm_log(tree)
    assert OWUI_ADMIN_KEY not in r.stdout + r.stderr


def test_openwebui_pipe_mount_already_current_installs_without_waiting(tree):
    r = _owui_deploy(tree, *_stale_mount(tree, stale_reads=0))
    assert r.returncode == 0, r.stderr
    assert _mount_reads(tree) == 1
    assert "waiting for the Open WebUI pod" not in r.stdout
    assert "docs Pipe installed" in r.stdout


def test_openwebui_installer_refusal_fails_the_deploy(tree):
    r = _owui_deploy(tree, ("OWUI_EXEC_FAIL", "1"))
    assert r.returncode != 0
    assert "docs Pipe was not installed" in r.stderr


def test_openwebui_deploy_converges_the_shared_prompts_after_the_pipe(tree):
    """The in-pod installer gets the repository hashes of prompts.json and
    of itself in argv and the admin key on stdin only, after the Pipe."""
    import hashlib

    files = tree[0] / "charts" / "rosetta" / "files" / "openwebui"
    r = _owui_deploy(tree, ("OWUI_PROMPTS_EXEC_STDIN", str(tree[0] / "prompts-stdin.txt")))
    assert r.returncode == 0, r.stderr
    shas = [hashlib.sha256((files / name).read_bytes()).hexdigest()
            for name in ("prompts.json", "provision_prompts.py")]
    log = _helm_log(tree)
    call = f"python3\n/opt/rosetta/openwebui/provision_prompts.py\n{shas[0]}\n{shas[1]}"
    assert call in log
    assert log.index(call) > log.index("/opt/rosetta/openwebui/provision_pipe.py")
    assert (tree[0] / "prompts-stdin.txt").read_text() == OWUI_ADMIN_KEY
    assert OWUI_ADMIN_KEY not in log and OWUI_ADMIN_KEY not in r.stdout + r.stderr
    assert "shared prompts converged" in r.stdout


def test_openwebui_without_an_admin_key_says_the_shared_prompts_are_not_provisioned(tree):
    r = _owui_deploy(tree, admin_key=False)
    assert r.returncode == 0, r.stderr
    assert "shared prompts NOT provisioned" in r.stdout
    assert "provision_prompts.py" not in _helm_log(tree)


def test_openwebui_shared_prompt_refusal_fails_the_deploy_with_a_rerun_hint(tree):
    r = _owui_deploy(tree, ("OWUI_PROMPTS_EXEC_FAIL", "1"))
    assert r.returncode != 0
    assert "shared prompts were not provisioned" in r.stderr
    assert "re-run airgap:deploy" in r.stderr


def test_openwebui_missing_secret_key_refuses_before_mutation(tree):
    r = _owui_deploy(tree, ("MISSING_KEY", "oidc-client-secret"))
    assert r.returncode != 0
    assert "oidc-client-secret" in r.stderr
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize("drift", [{"port": "http"}, {"termination": "edge"},
                                   {"alternates": ("rag-agent",)}, {"host": "other.example"}])
def test_openwebui_route_not_converged_after_release_is_deleted_and_fails(tree, drift):
    live = _write_json(tree, "owui-route.json", _owui_route(**drift))
    r = _owui_deploy(tree, live=live)
    assert r.returncode != 0
    assert "Route rag-openwebui did not converge" in r.stderr
    log = _helm_log(tree)
    assert log.index("delete\nroute.route.openshift.io/rag-openwebui") > log.index("upgrade")


def test_openwebui_incompatible_owned_route_is_retired_before_the_release(tree):
    routes = _route_list(tree, _owui_route(termination="edge"))
    r = _owui_deploy(tree, ("ROUTES_FILE", routes))
    assert r.returncode == 0, r.stderr
    log = _helm_log(tree)
    assert log.index("delete\nroute.route.openshift.io/rag-openwebui") < log.index("upgrade")


def test_openwebui_off_renders_and_runs_nothing_of_it(tree):
    r = _run(tree)
    assert r.returncode == 0, r.stderr
    assert "rag-openwebui" not in (tree[0] / "dist/agent-rendered.yaml").read_text()
    assert "rag-openwebui" not in _helm_log(tree)
    assert "Open WebUI front end off" in r.stdout


def test_unrelated_routes_do_not_block_the_deploy(tree):
    routes = _route_list(tree, _route("docs", to="docs-site"))
    r = _run(tree, ("ROUTES_FILE", routes))
    assert r.returncode == 0, r.stderr
    assert "delete" not in _helm_log(tree)


def test_owned_route_with_a_protected_alternate_backend_is_removed_before_the_release(tree):
    routes = _route_list(tree, _route(alternates=("qdrant",)))
    r = _run(tree, ("ROUTES_FILE", routes))
    assert r.returncode == 0, r.stderr
    log = _helm_log(tree)
    assert log.index("delete\nroute.route.openshift.io/rag-agent") < log.index("upgrade")


def test_route_off_retires_existing_public_route_before_the_first_mutation(tree):
    # Upgrade from a release with a Route to Route-off: the Route (pointing
    # at the unauthenticated HTTP port) goes first, not after the rollout.
    routes = _route_list(tree, _route(port="http", termination="edge"))
    r = _run(tree, ("ROUTES_FILE", routes))
    assert r.returncode == 0, r.stderr
    log = _helm_log(tree)
    assert log.index("delete\nroute.route.openshift.io/rag-agent") < log.index("upgrade")
    # Next ordinary run: nothing left to retire, no stray delete.
    tree[1].write_text("")
    r = _run(tree)
    assert r.returncode == 0, r.stderr
    assert "delete" not in _helm_log(tree)


def test_route_off_removal_failure_blocks_the_release(tree):
    routes = _route_list(tree, _route(port="http"))
    r = _run(tree, ("ROUTES_FILE", routes), ("DELETE_FAIL", "1"))
    assert r.returncode != 0
    assert "cannot remove the retired owned Route rag-agent before the release" in r.stderr
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize(("env", "payload", "message"), [
    (("ROUTES_READ_FAIL", "1"), None, None),
    (("DISCOVERY_FAIL", "1"), None, None),
    ((), "not-json", "Route exposure preflight refused"),
    ((), '{"kind":"List","items":[{"kind":"Deployment"}]}', "Route exposure preflight refused"),
], ids=["routes-read-fail", "discovery-fail", "not-json", "not-a-route"])
def test_route_inventory_failures_block_mutation(tree, env, payload, message):
    pairs = [env] if env else []
    if payload is not None:
        path = tree[0] / "bad-routes.json"
        path.write_text(payload)
        pairs.append(("ROUTES_FILE", str(path)))
    r = _run(tree, *pairs)
    assert r.returncode != 0
    if message:
        assert message in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_route_inventory_failure_never_echoes_route_data(tree):
    secret = "PRIVATE-KEY-MATERIAL-DO-NOT-ECHO"
    bad = _route("custom", to="rag-agent")
    bad["spec"]["tls"]["key"] = secret
    r = _run(tree, ("ROUTES_FILE", _route_list(tree, bad)))
    assert r.returncode != 0
    assert secret not in r.stdout + r.stderr + (tree[0] / "helm-args.log").read_text()


@pytest.mark.parametrize("ca", ["not a certificate"])
def test_unusable_service_ca_blocks_route_before_mutation(tree, ca):
    r = _owui_deploy(tree, ("SERVICE_CA", ca))
    assert r.returncode != 0
    assert "not a PEM certificate bundle" in r.stderr
    assert "upgrade" not in _helm_log(tree)


# ------------------------------------------------- registry image identity

def _release(tree, origin="upstream", key=None):
    """A release-path deploy: packed MANIFEST, loaded registry, running pods."""
    _manifest(tree, sha256_bytes(_chart(tree).read_bytes()), origin=origin, key=key)
    digests = _load_all(tree)
    _write_pods(tree, digests)
    return digests


def _mutations(tree):
    log = _helm_log(tree) if tree[1].exists() else ""
    return [w for w in ("upgrade", "create", "apply", "delete") if w in log.split()]


def test_release_renders_first_party_images_by_verified_digest(tree):
    digests = _release(tree)
    result = _run(tree)
    assert result.returncode == 0, result.stderr
    values = (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
    assert f'digest: "{digests["agent"]}"' in values
    # Chart values carry repository and tag only; the digests are enforced at
    # pack/load and by the registry and running-pod checks.
    assert 'repository: "reg.internal/openobserve/openobserve"' in values
    assert 'tag: "v1.2.0"' in values
    assert digests["openobserve"] not in values and digests["otelcol"] not in values
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert f"image: reg.internal/rosetta-agent@{digests['agent']}" in rendered
    assert f"reg.internal/rosetta-agent:{IMAGE_SHA}" not in rendered
    assert "running images match the verified registry digests" in result.stdout
    # The vendored Qdrant chart cannot render a digest: its tag stays, the pods are compared.
    assert "image.tag=v1.19.2" in _helm_log(tree)


# --- The release origin and its anchor, through deploy.sh -------------------

_BOTH_ANCHORS = (("SNEAKERNET_TRUSTED_PUB", str(release_anchor())),
                 ("SNEAKERNET_GAP_TRUSTED_PUB", str(gap_release_anchor())))


@pytest.mark.parametrize(("origin", "signer", "anchors", "needle"), [
    ("upstream", "gap", "both", ("bundle pubkey does not match SNEAKERNET_TRUSTED_PUB, the release trust anchor "
                                 "for the bundle's origin (upstream)")),
    ("gap", "upstream", "both", ("bundle pubkey does not match SNEAKERNET_GAP_TRUSTED_PUB, the release trust "
                                 "anchor for the bundle's origin (gap)")),
    ("gap", "gap", "upstream-only", "no release trust anchor is configured for the bundle's origin (gap)"),
    ("upstream", "upstream", "same-key", ("release trust anchors SNEAKERNET_TRUSTED_PUB and "
                                          "SNEAKERNET_GAP_TRUSTED_PUB hold the same key")),
    (None, "upstream", "both", "packed MANIFEST declares no release origin"),
], ids=["gap-key-signs-upstream", "upstream-key-signs-gap", "gap-release-without-gap-anchor",
        "same-key-both-roles", "no-origin"])
def test_release_deploy_refuses_a_bundle_its_origin_anchor_did_not_sign(tree, origin, signer, anchors, needle):
    """Spot rows of the origin x anchor matrix through deploy.sh's release path: refused before
    any mutation; the bundle signed by its origin's key with both anchors then deploys."""
    key = gap_release_key() if signer == "gap" else release_key()
    _release(tree, origin=origin, key=key)
    env = dict(_BOTH_ANCHORS)
    if anchors == "upstream-only":
        env["SNEAKERNET_GAP_TRUSTED_PUB"] = ""
    elif anchors == "same-key":
        env["SNEAKERNET_GAP_TRUSTED_PUB"] = str(release_anchor())
    refused = _run(tree, *env.items(), *_RELEASE_PATH)
    assert refused.returncode == 1
    assert needle in refused.stderr
    assert _mutations(tree) == []
    _release(tree, origin=origin or "upstream", key=gap_release_key() if origin == "gap" else release_key())
    # A gap bundle deploys only in a declared stage: here its promotion.
    promote = (("GAP_PROMOTE_IDENTITY", release_identity(tree[0] / "dist")),) if origin == "gap" else ()
    again = _run(tree, *_BOTH_ANCHORS, *_RELEASE_PATH, *promote)
    assert again.returncode == 0, again.stderr
    assert "upgrade" in _helm_log(tree)


@pytest.mark.parametrize(("line", "said"), [
    ("0" * 40 + "\n", f"names release {'0' * 40}, but this workspace is release {IMAGE_SHA}"),
    ("next week\n", "must hold one line, the release commit"),
    (f"# since the last visit\n{IMAGE_SHA}\r\n", None),
], ids=["another", "no-commit", "this"])
def test_settings_that_name_another_release_stop_the_deploy(tree, line, said):
    """The file "release" beside the settings file, against the verified MANIFEST."""
    _release(tree)
    folder = tree[0] / "settings"
    folder.mkdir()
    (folder / "airgap.env").write_text("NAMESPACE=ns\n")
    (folder / "release").write_bytes(line.encode())
    done = _run(tree, *_BOTH_ANCHORS, *_RELEASE_PATH, ("AIRGAP_ENV", str(folder / "airgap.env")))
    assert (done.returncode == 0) is (said is None), done.stderr
    if said:
        assert f"FAIL: E_SETTINGS_RELEASE: {folder}/release {said}" in done.stderr
        assert _mutations(tree) == []


def test_release_deploy_of_a_gap_release_uses_the_gap_anchor_only(tree):
    """Refused when only the upstream anchor is set: the upstream key cannot stand in."""
    _release(tree, origin="gap", key=gap_release_key())
    # Declared as a promotion.
    ok = _run(tree, *_BOTH_ANCHORS, *_RELEASE_PATH, ("GAP_PROMOTE_IDENTITY", release_identity(tree[0] / "dist")))
    assert ok.returncode == 0, ok.stderr
    assert "upgrade" in _helm_log(tree)
    tree[1].unlink()
    refused = _run(tree, ("SNEAKERNET_TRUSTED_PUB", str(release_anchor())), ("SNEAKERNET_GAP_TRUSTED_PUB", ""),
                   *_RELEASE_PATH)
    assert refused.returncode == 1
    assert "no release trust anchor is configured for the bundle's origin (gap)" in refused.stderr
    assert _mutations(tree) == []


# --- The gap release stage, enforced inside deploy.sh -------------------------
# A gap bundle deploys only as a declared rehearsal (judged by rehearse-check before any
# cluster call) or a promotion naming its release identity. tree/installed is the live workspace.

REH_NS, LIVE_NS = "rosetta-reh", "rosetta-prod"
REH_CTX, LIVE_CTX = "rehearsal-ctx", "live-ctx"
_FIXED_A, _FIXED_C = "sha256:" + "a" * 64, "sha256:" + "c" * 64
_REH_ENV = f"NAMESPACE='{REH_NS}'\nINTERNAL_REGISTRY='reg.internal'\n"
_LIVE_ENV = f"NAMESPACE='{LIVE_NS}'\nINTERNAL_REGISTRY='reg.live'\n"
_GAP_REFUSED = "FAIL: gap release rehearsal refused (the STOP line above names the reason); nothing was changed"


def _gap_release(tree, qdrant_digest=_FIXED_A, namespace=REH_NS, gap_tag=None):
    """A verified gap bundle in the executing tree, its images loaded and running.
    `gap_tag` packs another signed bundle of the same code (another identity)."""
    root = tree[0]
    copy_gap_tools(root)
    write_git_identity_stub(root, IMAGE_SHA)
    lines = [f"sha: {IMAGE_SHA}", f"chart_sha256: {sha256_bytes(_chart(tree).read_bytes())}",
             f"qdrant_digest: {qdrant_digest}"]
    lines += [f"{role}_config_digest: {_config_of(role)}" for role in ROLE_REFS]
    if gap_tag:
        lines += ["origin: gap", GAP_MANIFEST_LINES.replace("gap-release-1", gap_tag).rstrip("\n")]
    write_signed_manifest(root / "dist", "\n".join(lines) + "\n", origin=None if gap_tag else "gap",
                          key=gap_release_key())
    _write_pods(tree, _load_all(tree), namespace=namespace)


def _rehearsal(tree, rehearsal_env=_REH_ENV, live_env=_LIVE_ENV, qdrant_digest=_FIXED_A):
    _gap_release(tree, qdrant_digest)
    (tree[0] / "airgap.env").write_text(rehearsal_env)
    return installed_workspace(tree[0], live_env, f"qdrant_digest: {_FIXED_A}\n")


def _run_gap(tree, *extra_env):
    """deploy.sh on the release path, the target from the workspace's airgap.env
    (the fixture's process-env NAMESPACE/INTERNAL_REGISTRY are cleared), declared
    a rehearsal of the installed workspace on the rehearsal cluster's login."""
    return _run(tree, *_BOTH_ANCHORS, *_RELEASE_PATH, ("NAMESPACE", ""), ("INTERNAL_REGISTRY", ""),
                ("GAP_REHEARSAL_INSTALLED_WORKSPACE", str(tree[0] / "installed")),
                ("GAP_REHEARSAL_KUBE_CONTEXT", REH_CTX), ("FAKE_KUBE_CTX", REH_CTX),
                ("FAKE_KUBECONFIG_LOG", str(tree[0] / "kubeconfig.log")), *extra_env)


def _refused_before_any_cluster_write(tree, result, needle):
    assert result.returncode == 1, result.stdout + result.stderr
    assert needle in result.stderr, result.stderr
    assert "Traceback" not in result.stderr
    assert _mutations_before_refusal(tree) == []
    assert "upgrade" not in _helm_log(tree).split()
    assert not (tree[0] / "dist" / "agent-rendered.yaml").exists()


def test_gap_rehearsal_deploys_only_into_its_own_namespace_and_reruns(tree):
    """The control: the guard passes, every namespaced helm call names the
    rehearsal namespace, and a repeat deploy into the same rehearsal passes too
    (repeat deploy is a rehearsal row; emptiness is rehearse-check's)."""
    _rehearsal(tree)
    for _ in range(2):
        tree[1].unlink(missing_ok=True)
        ok = _run_gap(tree)
        assert ok.returncode == 0, ok.stderr
        assert f"==> Gap release rehearsal: namespace={REH_NS} registry=reg.internal context={REH_CTX}" in ok.stdout
        log = _helm_log(tree).split("\n")
        assert "upgrade" in log
        assert LIVE_NS not in log
        assert {log[i + 1] for i, arg in enumerate(log) if arg in ("-n", "--namespace")} == {REH_NS}
    # A rehearsal never records a promotion: undeclared, it stays refused.
    assert not (tree[0] / _MARKER).exists()
    undeclared = _run(tree, *_BOTH_ANCHORS, *_RELEASE_PATH, ("NAMESPACE", ""), ("INTERNAL_REGISTRY", ""),
                      ("FAKE_KUBE_CTX", REH_CTX))
    assert undeclared.returncode == 1
    assert "this checkout is a gap release (origin: gap)" in undeclared.stderr


@pytest.mark.parametrize("declared", [
    None,
    # Stage declarations are process-env only: a copied operator file never declares one
    # (the pipeline path is in test_airgap_pipeline_sh).
    "",
    "export ",
], ids=["undeclared", "declared-in-airgap-env", "exported-from-airgap-env"])
def test_a_gap_release_without_a_declared_stage_is_refused_before_any_cluster_call(tree, declared):
    _rehearsal(tree)
    if declared is not None:
        identity = release_identity(tree[0] / "dist")
        (tree[0] / "airgap.env").write_text(
            _REH_ENV + f"{declared}GAP_PROMOTE_IDENTITY='{identity}'\n"
            f"{declared}GAP_REHEARSAL_INSTALLED_WORKSPACE='{tree[0] / 'installed'}'\n"
            f"{declared}GAP_REHEARSAL_KUBE_CONTEXT='{REH_CTX}'\n")
    result = _run(tree, *_BOTH_ANCHORS, *_RELEASE_PATH, ("NAMESPACE", ""), ("INTERNAL_REGISTRY", ""),
                  ("FAKE_KUBE_CTX", REH_CTX))
    _refused_before_any_cluster_write(tree, result, "this checkout is a gap release (origin: gap)")
    assert result.stderr.count("FAIL:") == 1
    assert _helm_log(tree) == "", "no client call before the stage is known"
    assert _run_gap(tree).returncode == 0


@pytest.mark.parametrize("origin", [None, "GAP"], ids=["missing", "malformed"])
def test_a_dry_run_refuses_the_manifest_origin_the_real_run_refuses(tree, origin):
    """A missing or malformed origin: line stops the dry-run with the real run's refusal,
    before any client call, instead of the ordinary preview."""
    _release(tree, origin=origin)
    real = _run(tree, *_RELEASE_PATH)
    dry = _run(tree, ("AIRGAP_DRYRUN", "1"))
    assert real.returncode == 1 and dry.returncode == 1, dry.stdout + dry.stderr
    fails = [[line for line in r.stderr.splitlines() if line.startswith("FAIL:")] for r in (real, dry)]
    assert len(fails[0]) == 1 and fails[0] == fails[1], fails
    assert "release origin" in fails[0][0]
    assert "helm upgrade" not in dry.stdout and "-n ns" not in dry.stdout
    assert _mutations(tree) == []
    if origin is None:
        # Under the connected opt-out both read a missing origin as upstream.
        opt_out = (("AIRGAP_UNVERIFIED_CHECKOUT", "1"), ("CI_REHEARSAL", "1"))
        dry_opt = _run(tree, ("AIRGAP_DRYRUN", "1"), *opt_out)
        assert dry_opt.returncode == 0, dry_opt.stderr
        assert "packed MANIFEST declares no release origin — read as upstream" in dry_opt.stderr
    # The same bundle with its origin line restored previews as before.
    _release(tree)
    ok = _run(tree, ("AIRGAP_DRYRUN", "1"))
    assert ok.returncode == 0, ok.stderr


def _live_kubeconfig(tree):
    path = tree[0] / "live.kubeconfig"
    path.write_text(LIVE_CTX + "\n")
    return path


# Each row: (rehearsal airgap.env, installed airgap.env, extra process env, the
# STOP reason), through the real deploy entry point.
_LIVE_TARGETS = {
    "live-namespace-in-airgap-env": (f"NAMESPACE='{LIVE_NS}'\nINTERNAL_REGISTRY='reg.internal'\n", _LIVE_ENV, (),
                                     "the rehearsal deploy would target the installed release's namespace"),
    # Inside a stage an exported value cannot be told from an airgap.env one, so
    # the stage's own target must equal its workspace's airgap.env resolution.
    "live-namespace-in-process-env": (_REH_ENV, _LIVE_ENV, (("NAMESPACE", LIVE_NS),),
                                      "this stage's NAMESPACE differs from the rehearsal workspace's airgap.env"),
    "registry-in-process-env": (_REH_ENV, _LIVE_ENV, (("INTERNAL_REGISTRY", "reg.live"),),
                                "this stage's INTERNAL_REGISTRY differs from the rehearsal workspace's airgap.env"),
    "installed-namespace-unset": (_REH_ENV, "INTERNAL_REGISTRY='reg.live'\n", (),
                                  "NAMESPACE is not set for the installed workspace"),
    "unset-namespace": ("INTERNAL_REGISTRY='reg.internal'\n", _LIVE_ENV, (),
                        "NAMESPACE is not set for the rehearsal workspace"),
    "both-unset-default": ("INTERNAL_REGISTRY='reg.internal'\n", "INTERNAL_REGISTRY='reg.live'\n", (),
                           "NAMESPACE is not set for the rehearsal workspace"),
    "kc-with-arguments": (_REH_ENV + f"KC='kubectl --context={LIVE_CTX}'\n", _LIVE_ENV, (),
                          "KC must name one command"),
    "helm-kubecontext-from-airgap-env": (_REH_ENV + f"export HELM_KUBECONTEXT='{LIVE_CTX}'\n", _LIVE_ENV, (),
                                         "HELM_KUBECONTEXT names another context"),
    "helm-kubecontext-in-process-env": (_REH_ENV, _LIVE_ENV, (("HELM_KUBECONTEXT", LIVE_CTX),),
                                        "HELM_KUBECONTEXT names another context"),
    "kubeconfig-from-airgap-env": (_REH_ENV + "export KUBECONFIG='{kubeconfig}'\n", _LIVE_ENV, (),
                                   "GAP_REHEARSAL_KUBE_CONTEXT does not name the context"),
    "installed-is-this-workspace": (_REH_ENV, _LIVE_ENV, (("GAP_REHEARSAL_INSTALLED_WORKSPACE", "{root}"),),
                                    "the rehearsal workspace is the installed workspace"),
    "installed-is-not-a-workspace": (_REH_ENV, _LIVE_ENV, (("GAP_REHEARSAL_INSTALLED_WORKSPACE", "{root}/dist"),),
                                     "the installed workspace is not a release workspace"),
    "no-login": (_REH_ENV, _LIVE_ENV, (("FAKE_KUBE_CTX", ""),), "no current kube context"),
}


@pytest.mark.parametrize("case", list(_LIVE_TARGETS))
def test_gap_rehearsal_refuses_a_live_or_unset_target_before_any_cluster_write(tree, case):
    rehearsal_env, live_env, extra, needle = _LIVE_TARGETS[case]
    kubeconfig = _live_kubeconfig(tree)
    fill = {"kubeconfig": str(kubeconfig), "root": str(tree[0])}
    _rehearsal(tree, rehearsal_env.format(**fill), live_env)
    refused = _run_gap(tree, *((k, v.format(**fill)) for k, v in extra))
    _refused_before_any_cluster_write(tree, refused, needle)
    assert refused.stderr.rstrip().endswith(_GAP_REFUSED)
    assert refused.stderr.count("STOP:") == 1 and refused.stderr.count("FAIL:") == 1
    if case == "kubeconfig-from-airgap-env":
        # The guard asked the context with the KUBECONFIG airgap.env exports,
        # the one the deploy's kubectl and helm would use.
        assert f"KUBECONFIG={kubeconfig}" in (tree[0] / "kubeconfig.log").read_text().splitlines()
    # The next ordinary rehearsal run, with the target fixed, deploys.
    (tree[0] / "airgap.env").write_text(_REH_ENV)
    (tree[0] / "installed" / "airgap.env").write_text(_LIVE_ENV)
    assert _run_gap(tree).returncode == 0


@pytest.mark.parametrize("rehearsal_registry", ["reg.live", "REG.live", "reg.live:443", "reg.live/"])
def test_gap_rehearsal_refuses_a_changed_fixed_tag_on_the_live_registry(tree, rehearsal_registry):
    """load pushes third-party images under fixed tags: a changed one on the
    installed release's registry path changes what a restarted live pod pulls."""
    _rehearsal(tree, f"NAMESPACE='{REH_NS}'\nINTERNAL_REGISTRY='{rehearsal_registry}'\n", qdrant_digest=_FIXED_C)
    _refused_before_any_cluster_write(tree, _run_gap(tree), "fixed-tag third-party image")
    assert "skopeo" not in _helm_log(tree), "refused before any registry read"


def test_gap_promotion_deploys_only_the_bundle_the_identity_names(tree):
    _gap_release(tree, namespace="ns")
    identity = release_identity(tree[0] / "dist")
    base = (*_BOTH_ANCHORS, *_RELEASE_PATH)
    wrong = _run(tree, *base, ("GAP_PROMOTE_IDENTITY", "0" * 64))
    _refused_before_any_cluster_write(tree, wrong, "GAP_PROMOTE_IDENTITY is not this bundle's release identity")
    both = _run(tree, *base, ("GAP_PROMOTE_IDENTITY", identity),
                ("GAP_REHEARSAL_INSTALLED_WORKSPACE", str(tree[0])), ("GAP_REHEARSAL_KUBE_CONTEXT", REH_CTX))
    _refused_before_any_cluster_write(tree, both, "declares both a rehearsal and a promotion")
    ok = _run(tree, *base, ("GAP_PROMOTE_IDENTITY", identity))
    assert ok.returncode == 0, ok.stderr
    assert f"==> Gap release promotion: release identity {identity}" in ok.stdout
    assert "upgrade" in _helm_log(tree).split()
    assert "current-context" not in _helm_log(tree), "a promotion runs no rehearsal resolution"


# --- The promotion marker -----------------------------------------------------
# A verified promotion run records dist/gap-promotion.txt. An undeclared later stage runs as
# that promotion only while the marker equals byte for byte what the promotion would write now
# (release identity, physical path and inode, NAMESPACE, INTERNAL_REGISTRY). Declarations win.

_MARKER = "dist/gap-promotion.txt"


def _marker_refused(field):
    return f"the gap promotion marker (dist/gap-promotion.txt) does not hold here ({field} differs)"


def _promote(tree, *extra_env):
    identity = release_identity(tree[0] / "dist")
    return _run(tree, *_BOTH_ANCHORS, *_RELEASE_PATH, ("GAP_PROMOTE_IDENTITY", identity), *extra_env)


def _undeclared(tree, *extra_env):
    return _run(tree, *_BOTH_ANCHORS, *_RELEASE_PATH, *extra_env)


def _promoted(tree):
    """The runbook's promotion step: the gap bundle deployed once with its identity exported."""
    _gap_release(tree, namespace="ns")
    ok = _promote(tree)
    assert ok.returncode == 0, ok.stderr
    assert "==> Gap release promotion recorded in dist/gap-promotion.txt" in ok.stdout
    tree[1].unlink()
    (tree[0] / "dist" / "agent-rendered.yaml").unlink()
    return release_identity(tree[0] / "dist")


def _copy_workspace(src, dest):
    shutil.copytree(src, dest, symlinks=True)
    return dest, dest / "helm-args.log"


def test_the_next_deploy_from_a_promoted_gap_workspace_runs_without_the_export(tree):
    identity = _promoted(tree)
    marker = (tree[0] / _MARKER).read_bytes()
    assert marker.decode().splitlines() == [
        "gap_promotion: 1", f"release_identity: {identity}", f"workspace: {tree[0].resolve()}",
        f"workspace_inode: {tree[0].stat().st_ino}", "namespace: ns", "internal_registry: reg.internal"]
    for _ in range(2):
        tree[1].unlink(missing_ok=True)
        again = _undeclared(tree)
        assert again.returncode == 0, again.stderr
        assert (f"==> Gap release promotion: release identity {identity} (recorded at promotion in "
                "dist/gap-promotion.txt)") in again.stdout
        assert "upgrade" in _helm_log(tree).split()
        assert "current-context" not in _helm_log(tree), "a promotion runs no rehearsal resolution"
    assert (tree[0] / _MARKER).read_bytes() == marker, "a recorded promotion is read, never rewritten"


_MARKER_CASES = {
    # cp -a of the promoted workspace to another path (marker included).
    "copied-workspace": "workspace",
    # Moved away and a copy put back at the same path. Best effort: a restored workspace may
    # reuse the inode, so there only the recorded bundle and target pass.
    "replaced-by-a-copy": "workspace_inode",
    "edited-namespace": "namespace",
    "edited-registry": "internal_registry",
    "extra-line": "format",
    "truncated": "format",
    # Another signed bundle bootstrapped into the same dist/ (never promoted).
    "another-bundle": "release_identity",
    "symlink": "file",
    # The same workspace and bundle, aimed at another target from the shell.
    "namespace-override": "namespace",
}


@pytest.mark.parametrize("case", list(_MARKER_CASES))
def test_a_promotion_marker_that_does_not_hold_is_refused_before_any_cluster_write(tree, case):
    _promoted(tree)
    field = _MARKER_CASES[case]
    run_tree, extra = tree, ()
    marker = tree[0] / _MARKER
    text = marker.read_text()
    if case == "copied-workspace":
        run_tree = _copy_workspace(tree[0], tree[0].with_name(tree[0].name + "-copy"))
    elif case == "replaced-by-a-copy":
        moved = tree[0].with_name(tree[0].name + "-moved")
        tree[0].rename(moved)
        _copy_workspace(moved, tree[0])
    elif case == "edited-namespace":
        marker.write_text(text.replace("namespace: ns\n", "namespace: rosetta-prod\n"))
    elif case == "edited-registry":
        marker.write_text(text.replace("internal_registry: reg.internal\n", "internal_registry: reg.live\n"))
    elif case == "extra-line":
        marker.write_text(text + "approved_by: operator\n")
    elif case == "truncated":
        marker.write_text(text.rsplit("internal_registry:", 1)[0])
    elif case == "another-bundle":
        _gap_release(tree, namespace="ns", gap_tag="gap-release-2")
        assert f"release_identity: {release_identity(tree[0] / 'dist')}" not in text
    elif case == "symlink":
        elsewhere = tree[0] / "elsewhere.txt"
        elsewhere.write_text(text)
        marker.unlink()
        marker.symlink_to(elsewhere)
    elif case == "namespace-override":
        extra = (("NAMESPACE", "rosetta-other"),)
    refused = _undeclared(run_tree, *extra)
    _refused_before_any_cluster_write(run_tree, refused, _marker_refused(field))
    assert refused.stderr.count("FAIL:") == 1
    assert _helm_log(run_tree) == "", "no client call before the stage is known"
    assert "Gap release promotion" not in refused.stdout
    if case == "namespace-override":
        # The next ordinary operation, at the recorded target, runs.
        assert _undeclared(run_tree).returncode == 0
        return
    # The next ordinary operation: declaring the promotion again records it for
    # this workspace, bundle and target, and the run after it needs no export.
    again = _promote(run_tree)
    assert again.returncode == 0, again.stderr
    assert "==> Gap release promotion recorded in dist/gap-promotion.txt" in again.stdout
    assert not (run_tree[0] / _MARKER).is_symlink()
    run_tree[1].unlink()
    after = _undeclared(run_tree)
    assert after.returncode == 0, after.stderr
    assert "(recorded at promotion in dist/gap-promotion.txt)" in after.stdout


def test_a_promotion_marker_copied_into_a_rehearsal_workspace_never_skips_the_rehearsal_guard(tree):
    """The identity names the bundle, not the workspace: a copied rehearsal workspace is refused
    undeclared, and a declared rehearsal there runs the rehearsal guard, never the marker."""
    live = tree[0]
    (live / "airgap.env").write_text("NAMESPACE='ns'\nINTERNAL_REGISTRY='reg.internal'\n")
    _promoted(tree)
    reh = _copy_workspace(live, live.with_name(live.name + "-rehearsal"))
    on_file = (("NAMESPACE", ""), ("INTERNAL_REGISTRY", ""), ("FAKE_KUBE_CTX", REH_CTX))
    refused = _undeclared(reh, *on_file)
    _refused_before_any_cluster_write(reh, refused, _marker_refused("workspace"))
    assert "-n ns" not in refused.stdout and _helm_log(reh) == ""
    declared = (("GAP_REHEARSAL_INSTALLED_WORKSPACE", str(live)),)
    guarded = _run_gap(reh, *declared)
    _refused_before_any_cluster_write(reh, guarded, "the rehearsal deploy would target the installed release's namespace")
    assert guarded.stderr.rstrip().endswith(_GAP_REFUSED)
    # The next ordinary operation: the rehearsal, fixed in its own airgap.env.
    (reh[0] / "airgap.env").write_text(_REH_ENV)
    _write_pods(reh, _load_all(reh), namespace=REH_NS)
    reh[1].unlink(missing_ok=True)
    ok = _run_gap(reh, *declared)
    assert ok.returncode == 0, ok.stderr
    assert f"==> Gap release rehearsal: namespace={REH_NS}" in ok.stdout
    assert "Gap release promotion" not in ok.stdout
    assert {line for line in _helm_log(reh).split("\n") if line in ("ns", REH_NS)} == {REH_NS}


def test_a_declaration_wins_over_a_valid_promotion_marker(tree):
    """With a valid marker, a wrong promotion identity is still refused and a declared
    rehearsal still runs the rehearsal guard (refusing the live namespace here)."""
    _promoted(tree)
    marker = (tree[0] / _MARKER).read_bytes()
    wrong = _run(tree, *_BOTH_ANCHORS, *_RELEASE_PATH, ("GAP_PROMOTE_IDENTITY", "0" * 64))
    _refused_before_any_cluster_write(tree, wrong, "GAP_PROMOTE_IDENTITY is not this bundle's release identity")
    # The same target from airgap.env, so the marker alone would hold.
    (tree[0] / "airgap.env").write_text("NAMESPACE='ns'\nINTERNAL_REGISTRY='reg.internal'\n")
    installed_workspace(tree[0], "NAMESPACE='ns'\nINTERNAL_REGISTRY='reg.live'\n", f"qdrant_digest: {_FIXED_A}\n")
    rehearsal = _run_gap(tree)
    _refused_before_any_cluster_write(tree, rehearsal,
                                      "the rehearsal deploy would target the installed release's namespace")
    assert "Gap release promotion" not in rehearsal.stdout
    assert (tree[0] / _MARKER).read_bytes() == marker
    # The next ordinary operation, undeclared, runs as the recorded promotion.
    ok = _undeclared(tree, ("NAMESPACE", ""), ("INTERNAL_REGISTRY", ""))
    assert ok.returncode == 0, ok.stderr
    assert "(recorded at promotion in dist/gap-promotion.txt)" in ok.stdout


def test_a_recorded_promotion_needs_the_bundle_signature_at_use(tree):
    """The marker's identity is only as good as the signature check_manifest_chain
    verifies in the same run: a broken signature is refused before the marker is
    consulted and before any client call."""
    _promoted(tree)
    sig = tree[0] / "dist" / "SHA256SUMS.sig"
    good = sig.read_bytes()
    sig.write_bytes(bytes(b ^ 0xFF for b in good))
    refused = _undeclared(tree)
    _refused_before_any_cluster_write(tree, refused, "SHA256SUMS signature verification failed")
    assert "Gap release promotion" not in refused.stdout
    assert _helm_log(tree) == ""
    sig.write_bytes(good)
    ok = _undeclared(tree)
    assert ok.returncode == 0, ok.stderr
    assert "(recorded at promotion in dist/gap-promotion.txt)" in ok.stdout


def test_a_declared_promotion_whose_deploy_fails_records_nothing(tree):
    """Only a promotion deploy that completes its rollout records: a declared deploy failing
    after helm upgrade leaves no marker (next undeclared deploy refused) and never refreshes
    another bundle's earlier marker."""
    _gap_release(tree, namespace="ns")
    digests = _load_all(tree)
    _write_pods(tree, {role: "sha256:" + "9" * 64 for role in digests}, namespace="ns")
    failed = _promote(tree)
    assert failed.returncode != 0, failed.stdout
    assert "upgrade" in _helm_log(tree).split(), "the failure came after the cluster write"
    assert not (tree[0] / _MARKER).exists()
    assert "recorded" not in failed.stdout
    tree[1].unlink()
    (tree[0] / "dist" / "agent-rendered.yaml").unlink(missing_ok=True)
    refused = _undeclared(tree)
    _refused_before_any_cluster_write(tree, refused, "this checkout is a gap release (origin: gap)")
    # An earlier successful promotion of another bundle keeps its own marker.
    _promoted(tree)
    old = (tree[0] / _MARKER).read_bytes()
    _gap_release(tree, namespace="ns", gap_tag="gap-release-2")
    _write_pods(tree, {role: "sha256:" + "9" * 64 for role in digests}, namespace="ns")
    failed_b = _promote(tree)
    assert failed_b.returncode != 0
    assert (tree[0] / _MARKER).read_bytes() == old, "a failed promotion never refreshes the marker"
    tree[1].unlink()
    (tree[0] / "dist" / "agent-rendered.yaml").unlink(missing_ok=True)
    _refused_before_any_cluster_write(tree, _undeclared(tree), _marker_refused("release_identity"))
    # The next ordinary operation: the promotion, rolled out, is recorded.
    _write_pods(tree, _load_all(tree), namespace="ns")
    tree[1].unlink(missing_ok=True)
    ok = _promote(tree)
    assert ok.returncode == 0, ok.stderr
    assert "==> Gap release promotion recorded in dist/gap-promotion.txt" in ok.stdout
    assert f"release_identity: {release_identity(tree[0] / 'dist')}" in (tree[0] / _MARKER).read_text()


def test_a_directory_at_the_marker_path_is_never_reported_as_recorded(tree):
    """mv onto a directory would move the marker into it.
    The completed promotion deploy warns as for any write failure, records
    nothing, and the next undeclared deploy is refused (file differs)."""
    _gap_release(tree, namespace="ns")
    blocker = tree[0] / _MARKER
    blocker.mkdir(parents=True)
    done = _promote(tree)
    assert done.returncode == 0, done.stderr
    assert "upgrade" in _helm_log(tree).split()
    assert "recorded" not in done.stdout
    assert ("WARNING: the promotion deploy completed, but dist/gap-promotion.txt could not be written; "
            "later stages from this workspace still need GAP_PROMOTE_IDENTITY") in done.stderr
    assert blocker.is_dir() and list(blocker.iterdir()) == []
    assert [p.name for p in blocker.parent.iterdir() if ".tmp." in p.name] == []
    tree[1].unlink()
    (tree[0] / "dist" / "agent-rendered.yaml").unlink()
    _refused_before_any_cluster_write(tree, _undeclared(tree), _marker_refused("file"))
    # The next ordinary operation: with the directory gone, the promotion deploy records it.
    blocker.rmdir()
    ok = _promote(tree)
    assert ok.returncode == 0, ok.stderr
    assert "==> Gap release promotion recorded in dist/gap-promotion.txt" in ok.stdout
    assert blocker.is_file()


def test_a_dry_run_promotion_records_nothing_and_a_dry_run_reads_a_recorded_one(tree):
    _gap_release(tree, namespace="ns")
    dry = (("AIRGAP_DRYRUN", "1"),)
    preview = _promote(tree, *dry)
    assert preview.returncode == 0, preview.stderr
    assert not (tree[0] / _MARKER).exists(), "a preview mutates nothing"
    assert "recorded" not in preview.stdout
    still = _undeclared(tree, *dry)
    assert still.returncode == 1 and "this checkout is a gap release (origin: gap)" in still.stderr
    identity = _promoted(tree)
    ok = _undeclared(tree, *dry)
    assert ok.returncode == 0, ok.stderr
    assert (f"==> Gap release promotion: release identity {identity} (recorded at promotion in "
            "dist/gap-promotion.txt)") in ok.stdout
    assert "-n ns" in ok.stdout
    # A declared dry-run of another bundle never refreshes the recorded marker.
    old = (tree[0] / _MARKER).read_bytes()
    _gap_release(tree, namespace="ns", gap_tag="gap-release-2")
    preview_b = _promote(tree, *dry)
    assert preview_b.returncode == 0, preview_b.stderr
    assert (tree[0] / _MARKER).read_bytes() == old


def test_gap_rehearsal_dry_run_refuses_the_live_namespace(tree):
    """A dry-run of a rehearsal workspace whose airgap.env names the live
    namespace is refused and never prints `helm upgrade -n <live>`."""
    _rehearsal(tree, f"NAMESPACE='{LIVE_NS}'\nINTERNAL_REGISTRY='reg.internal'\n")
    dry = (("AIRGAP_DRYRUN", "1"),)
    refused = _run_gap(tree, *dry)
    assert refused.returncode == 1
    assert "the rehearsal deploy would target the installed release's namespace" in refused.stderr
    assert f"-n {LIVE_NS}" not in refused.stdout and "helm upgrade" not in refused.stdout
    undeclared = _run(tree, *dry, ("NAMESPACE", ""), ("INTERNAL_REGISTRY", ""))
    assert undeclared.returncode == 1
    assert "this checkout is a gap release (origin: gap)" in undeclared.stderr
    (tree[0] / "airgap.env").write_text(_REH_ENV)
    ok = _run_gap(tree, *dry)
    assert ok.returncode == 0, ok.stderr
    assert f"-n {REH_NS}" in ok.stdout and f"-n {LIVE_NS}" not in ok.stdout


@pytest.mark.parametrize("path", ["upstream-release", "dry-run-no-manifest"])
def test_ordinary_deploys_never_consult_the_gap_stage(tree, path):
    """Upstream and unpacked deploys are unchanged: stage declarations are ignored,
    no kube context is read and no release tool runs, whatever is exported."""
    marker = tree[0] / "release-tool-ran"
    (tree[0] / "scripts" / "gap").mkdir(parents=True)
    (tree[0] / "scripts" / "gap" / "release.py").write_text(
        f"open({str(marker)!r}, 'w').close()\nraise SystemExit(1)\n")
    stage = (("GAP_PROMOTE_IDENTITY", "0" * 64), ("GAP_REHEARSAL_INSTALLED_WORKSPACE", str(tree[0])),
             ("GAP_REHEARSAL_KUBE_CONTEXT", LIVE_CTX), ("FAKE_KUBE_CTX", REH_CTX))
    if path == "upstream-release":
        _release(tree)
    # A promotion marker is never read, written or reported either.
    (tree[0] / "dist").mkdir(exist_ok=True)
    (tree[0] / _MARKER).write_text("stale\n")
    if path == "upstream-release":
        result = _run(tree, *_RELEASE_PATH, *stage)
    else:
        result = _run(tree, ("AIRGAP_DRYRUN", "1"), *stage)
    assert result.returncode == 0, result.stderr
    assert (tree[0] / _MARKER).read_text() == "stale\n"
    assert "promotion marker" not in result.stdout + result.stderr
    assert not marker.exists()
    assert "current-context" not in _helm_log(tree)
    assert "Gap release" not in result.stdout + result.stderr


def test_manifest_without_config_digests_refuses_before_any_mutation(tree):
    _manifest(tree, sha256_bytes(_chart(tree).read_bytes()), config_digests=False)
    _write_pods(tree, _load_all(tree))
    result = _run(tree)
    assert result.returncode != 0
    assert "has no qdrant_config_digest" in result.stderr
    assert _mutations(tree) == []


def test_swapped_tag_refuses_before_mutation_then_reload_passes_next_run(tree):
    digests = _release(tree)
    _put_registry(tree, "agent", _image_manifest("agent", config=_config_of("someone-else")))
    refused = _run(tree)
    assert refused.returncode != 0
    assert "is not the packed image" in refused.stderr
    assert "nothing was deployed" in refused.stderr
    assert _mutations(tree) == []
    # A reload overwrites the tag with the packed image; the next ordinary run deploys it.
    _load_all(tree)
    result = _run(tree)
    assert result.returncode == 0, result.stderr
    assert f"@{digests['agent']}" in (tree[0] / "dist" / "agent-rendered.yaml").read_text()


def test_running_pod_with_different_digest_fails_after_rollout(tree):
    digests = _release(tree)
    _write_pods(tree, digests, qdrant="sha256:" + "9" * 64)
    result = _run(tree)
    assert result.returncode != 0
    assert "pod qdrant-0 container qdrant runs sha256:" + "9" * 64 in result.stderr
    assert "running pods do not use the verified registry images" in result.stderr
    assert "upgrade" in _helm_log(tree)


def test_missing_running_pod_for_verified_image_fails(tree):
    digests = _release(tree)
    _write_pods(tree, digests, agent=None)
    result = _run(tree)
    assert result.returncode != 0
    assert "Deployment rag-agent has 0 current pods, expected 1" in result.stderr


def test_dry_run_is_tag_only_and_reads_no_registry(tree):
    _release(tree)
    result = _run(tree, ("AIRGAP_DRYRUN", "1"))
    assert result.returncode == 0, result.stderr
    assert "not release-verified" in result.stderr
    assert "skopeo" not in _helm_log(tree)
    values = (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
    assert "digest" not in values


def test_digest_from_caller_environment_is_never_rendered(tree):
    result = _run(tree, ("AIRGAP_DRYRUN", "1"), ("IMAGE_DIGEST_AGENT", "sha256:" + "1" * 64))
    assert result.returncode == 0, result.stderr
    assert "digest" not in (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()


def test_release_identity_ignores_unrelated_retained_jobs(tree):
    digests = _release(tree)
    path = tree[0] / "pods.json"
    document = json.loads(path.read_text())
    extra = next(item for item in document["items"] if item.get("kind") == "Pod" and item["metadata"]["name"] == "agent-0")
    extra = json.loads(json.dumps(extra))
    extra["metadata"].update(name="diagnostic-history", ownerReferences=[
        {"kind": "Job", "uid": "diagnostic-job", "controller": True}])
    extra["status"].update(phase="Failed")
    extra["status"]["containerStatuses"][0]["imageID"] = ROLE_REPOS["agent"] + "@sha256:" + "9" * 64
    document["items"].append(extra)
    path.write_text(json.dumps(document))
    result = _run(tree)
    assert result.returncode == 0, result.stderr
    assert digests["agent"] in result.stdout


def test_release_identity_wrong_target_repository_cannot_use_diagnostic_pod(tree):
    _release(tree)
    path = tree[0] / "pods.json"
    document = json.loads(path.read_text())
    target = next(item for item in document["items"] if item.get("kind") == "Pod" and item["metadata"]["name"] == "agent-0")
    extra = json.loads(json.dumps(target))
    extra["metadata"].update(name="diagnostic", ownerReferences=[
        {"kind": "Job", "uid": "diagnostic-job", "controller": True}])
    document["items"].append(extra)
    target["spec"] = {"containers": [{"name": "agent", "image": "reg.internal/other:tag"}]}
    path.write_text(json.dumps(document))
    result = _run(tree)
    assert result.returncode != 0
    assert "pod agent-0 container agent has an unexpected repository" in result.stderr


def test_release_identity_requires_status_on_each_target_replica(tree):
    _release(tree)
    path = tree[0] / "pods.json"
    document = json.loads(path.read_text())
    target = next(item for item in document["items"] if item.get("kind") == "Pod" and item["metadata"]["name"] == "qdrant-2")
    target["status"]["containerStatuses"] = []
    path.write_text(json.dumps(document))
    result = _run(tree)
    assert result.returncode != 0
    assert "pod qdrant-2 container qdrant runs an unknown digest" in result.stderr


def test_owned_route_removed_before_a_failing_release_stays_gone_and_the_next_run_recovers(tree):
    """The retired Route goes before the first release step, so a failed release
    leaves no agent Route behind; the operator's own Route is never touched."""
    existing = _route(port="http", termination="edge")
    owned_state = tree[0] / "owned-route-state.json"
    owned_state.write_text(json.dumps(existing))
    kubectl = tree[0] / "bin/kubectl.rest"
    kubectl.write_text(kubectl.read_text().replace(
        '[ "${DELETE_FAIL:-}" != 1 ] || exit 1 ;;',
        '[ "${DELETE_FAIL:-}" != 1 ] || exit 1\n'
        '    [ -z "${OWNED_ROUTE_STATE:-}" ] || rm -f "$OWNED_ROUTE_STATE" ;;', 1))
    helm = tree[0] / "bin/helm"
    helm.write_text(helm.read_text().replace('upgrade) exit 0 ;;', '''upgrade)
        case "$*" in
          *'--install mainframe-rag '*) exit 0 ;;
          *) [ "${QDRANT_HELM_FAIL:-}" != 1 ] || exit 1 ;;
        esac
        exit 0 ;;'''))
    operator = _route("operator-docs", to="docs-site")
    result = _run(tree, ("ROUTES_FILE", _route_list(tree, existing, operator)),
                  ("OWNED_ROUTE_STATE", str(owned_state)), ("QDRANT_HELM_FAIL", "1"))
    assert result.returncode != 0
    log = _helm_log(tree)
    assert log.index("delete\nroute.route.openshift.io/rag-agent") < log.index("upgrade")
    assert not owned_state.exists()
    assert "route.route.openshift.io/operator-docs" not in log
    # The next ordinary operation: nothing left to remove, the release proceeds.
    tree[1].write_text("")
    recovered = _run(tree, ("ROUTES_FILE", _route_list(tree, operator)))
    assert recovered.returncode == 0, recovered.stderr
    assert "delete\nroute.route.openshift.io/rag-agent" not in _helm_log(tree)


@pytest.mark.parametrize("meta", [
    {"annotations": {"meta.helm.sh/release-name": "operator-release"}},
    {"ownerReferences": [{"kind": "Operator", "name": "console"}]},
    {"labels": {"app.kubernetes.io/managed-by": "operator"}},
], ids=["release", "controller", "manager"])
def test_named_operator_owned_route_is_not_retired_or_adopted(tree, meta):
    route = _route(port="http", termination="edge")
    route["metadata"].update(meta)
    result = _run(tree, ("ROUTES_FILE", _route_list(tree, route)))
    assert result.returncode != 0
    assert "delete" not in _helm_log(tree) and "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize("malformed", ["layer-digest", "index"])
def test_deploy_registry_structure_is_validated_before_mutation(tree, malformed):
    _release(tree)
    manifest = json.loads(_image_manifest("agent"))
    if malformed == "layer-digest":
        manifest["layers"][0]["digest"] = "not-a-digest"
    else:
        manifest["manifests"] = []
    _put_registry(tree, "agent", json.dumps(manifest).encode())
    result = _run(tree)
    assert result.returncode != 0
    assert "not a single-image manifest" in result.stderr
    assert _mutations(tree) == []


# ------------------------------------------------ feedback service

FEEDBACK_ENV = (("FEEDBACK_ENABLED", "true"), ("FEEDBACK_SECRET", "fb-secret"))
FEEDBACK_OBJECTS = [
    ("apps/v1", "StatefulSet", "rag-feedback"),
    ("v1", "Service", "rag-feedback"),
    ("v1", "PersistentVolumeClaim", "rag-feedback-data"),
    ("networking.k8s.io/v1", "NetworkPolicy", "rag-feedback-ingress"),
    ("monitoring.coreos.com/v1", "ServiceMonitor", "rag-feedback"),
]
HELM_OWNED = {"annotations": {"meta.helm.sh/release-name": "mainframe-rag",
                              "meta.helm.sh/release-namespace": "ns"},
              "labels": {"app.kubernetes.io/managed-by": "Helm"}}


def _live_inventory(tree, objects, **meta_extra):
    path = tree[0] / "existing-feedback.json"
    path.write_text(json.dumps({"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": api, "kind": kind, "metadata": {"name": name, "namespace": "ns", **meta_extra}}
        for api, kind, name in objects]}))
    return str(path)


def test_feedback_is_off_by_default_and_the_deploy_is_unchanged(tree):
    r = _run(tree)
    assert r.returncode == 0, r.stderr
    assert "==> Feedback service off (FEEDBACK_ENABLED=false)" in r.stdout
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "rag-feedback" not in rendered and "FEEDBACK" not in rendered
    assert "rag-feedback" not in _helm_log(tree)
    assert "rag-feedback" not in (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()


def test_feedback_enabled_renders_checks_the_secret_key_and_waits_for_the_statefulset(tree):
    r = _run(tree, *FEEDBACK_ENV, ("METRICS_ENABLED", "true"), ("FEEDBACK_RETENTION_DAYS", "90"),
             ("FEEDBACK_STORAGE_SIZE", "20Gi"))
    assert r.returncode == 0, r.stderr
    assert "==> Feedback service on: StatefulSet rag-feedback (1 replica)" in r.stdout
    assert "token from Secret fb-secret (key service-token)" in r.stdout
    values = (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
    assert 'secretName: "fb-secret"' in values and "retentionDays: 90" in values
    assert 'storageSize: "20Gi"' in values
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    for kind, name in (("StatefulSet", "rag-feedback"), ("Service", "rag-feedback"),
                       ("PersistentVolumeClaim", "rag-feedback-data"),
                       ("NetworkPolicy", "rag-feedback-ingress"), ("ServiceMonitor", "rag-feedback")):
        assert re.search(rf"kind: {kind}\nmetadata:\n  name: {name}\n", rendered), (kind, name)
    assert "FEEDBACK_URL" in rendered and "name: FEEDBACK_API_KEY" in rendered
    log = _helm_log(tree)
    assert "get secret fb-secret" in log.replace("\n", " ")  # key presence only, via go-template
    assert "statefulset/rag-feedback" in log
    # The agent rollout is still waited for and the PVC is never a delete target.
    assert "deploy/rag-agent" in log and "persistentvolumeclaim" not in log.lower()


def test_missing_feedback_service_token_key_blocks_before_mutation(tree):
    r = _run(tree, *FEEDBACK_ENV, ("MISSING_KEY", "service-token"))
    assert r.returncode != 0
    assert "required Secret key is missing or empty: service-token" in r.stderr
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize(("env", "message"), [
    # A bad switch value; the other mapper refusals are test_map_values.py's table.
    pytest.param((("FEEDBACK_ENABLED", "maybe"),), "FEEDBACK_ENABLED must be true/false", id="env1-FEEDBACK_ENABLED must be true/false"),
    # A bad Secret name, refused by the shell's name check.
    pytest.param((("FEEDBACK_ENABLED", "true"), ("FEEDBACK_SECRET", "Bad_Name")), "FEEDBACK_SECRET must be",
                 id="env2-FEEDBACK_SECRET must be"),
    # A cross-key rule the mapper owns, stopping deploy before any mutation.
    pytest.param(FEEDBACK_ENV + (("AGENT_NETWORK_POLICY", "false"),), "requires AGENT_NETWORK_POLICY to be enabled",
                 id="env3-requires AGENT_NETWORK_POLICY to be enabled"),
])
def test_invalid_feedback_selection_fails_before_any_mutation(tree, env, message):
    r = _run(tree, *env)
    assert r.returncode != 0
    assert message in r.stderr
    log = _helm_log(tree)
    assert "upgrade" not in log and "new-project" not in log


OPENOBSERVE_OBJECTS = [
    ("apps/v1", "Deployment", "openobserve"),
    ("v1", "Service", "openobserve"),
    ("v1", "PersistentVolumeClaim", "openobserve-data"),
    ("networking.k8s.io/v1", "NetworkPolicy", "openobserve-egress-deny"),
    ("apps/v1", "Deployment", "otelcol"),
    ("v1", "ConfigMap", "otelcol-config"),
    ("networking.k8s.io/v1", "NetworkPolicy", "otelcol-egress"),
]


@pytest.mark.parametrize("obj", OPENOBSERVE_OBJECTS, ids=[o[2] for o in OPENOBSERVE_OBJECTS])
def test_foreign_openobserve_objects_are_refused_before_any_mutation(tree, obj):
    inventory = _live_inventory(tree, [obj], annotations={"meta.helm.sh/release-name": "other"})
    r = _run(tree, ("METRICS_ENABLED", "true"), ("OWNERSHIP_FILE", inventory))
    assert r.returncode != 0
    assert "ownership preflight refused" in r.stderr
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize("foreign", [
    {"annotations": {"meta.helm.sh/release-name": "other"}},
    {"annotations": {"meta.helm.sh/release-namespace": "elsewhere"}},
    {"ownerReferences": [{"name": "operator"}]},
    {"labels": {"app.kubernetes.io/managed-by": "other"}},
])
@pytest.mark.parametrize("obj", FEEDBACK_OBJECTS, ids=[o[1] for o in FEEDBACK_OBJECTS])
def test_foreign_feedback_objects_are_refused_before_any_mutation(tree, obj, foreign):
    inventory = _live_inventory(tree, [obj], **foreign)
    r = _run(tree, *FEEDBACK_ENV, ("OWNERSHIP_FILE", inventory))
    assert r.returncode != 0
    assert "ownership preflight refused" in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_unlisted_feedback_name_is_not_application_inventory(tree):
    inventory = _live_inventory(tree, [("v1", "PersistentVolumeClaim", "rag-feedback-data-old")])
    r = _run(tree, *FEEDBACK_ENV, ("OWNERSHIP_FILE", inventory))
    assert r.returncode != 0 and "upgrade" not in _helm_log(tree)


def test_disable_keeps_the_claim_and_re_enable_adopts_it(tree):
    """Lifecycle: disabling renders no feedback object and adds no cleanup
    entry (a PVC is never in the cleanup inventory), the claim survives, and the
    next ordinary enabling deploy adopts the retained claim and proceeds."""
    disabled = _run(tree)
    assert disabled.returncode == 0, disabled.stderr
    assert "rag-feedback" not in (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    cleanup = (tree[0] / "dist" / "app-disabled-cleanup.json")
    assert not cleanup.exists() or "rag-feedback" not in cleanup.read_text()
    assert "delete" not in _helm_log(tree).split()
    # Only the retained claim is live (workload, Service and policy were pruned).
    retained = _live_inventory(tree, [('v1', 'PersistentVolumeClaim', 'rag-feedback-data')], **HELM_OWNED)
    enabled = _run(tree, *FEEDBACK_ENV, ("OWNERSHIP_FILE", retained))
    assert enabled.returncode == 0, enabled.stderr
    assert "--take-ownership" in _helm_log(tree)
    assert "kind: PersistentVolumeClaim\nmetadata:\n  name: rag-feedback-data" in (
        tree[0] / "dist" / "agent-rendered.yaml").read_text()


def _write_feedback_pod(tree, digest: str, *, replicas: int = 1) -> None:
    pods = json.loads((tree[0] / "pods.json").read_text())
    repo = ROLE_REPOS["agent"]
    spec = {"containers": [{"name": "feedback", "image": f"{repo}:tag"}]}
    pods["items"].append({
        "kind": "StatefulSet", "metadata": {"name": "rag-feedback", "namespace": "ns", "uid": "fb-sts"},
        "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "rag-feedback"}},
                 "template": {"spec": spec}}, "status": {"updateRevision": "fb-rev"}})
    for n in range(replicas):
        pods["items"].append({
            "kind": "Pod", "metadata": {"name": f"rag-feedback-{n}", "namespace": "ns",
                "labels": {"app": "rag-feedback", "controller-revision-hash": "fb-rev"},
                "ownerReferences": [{"kind": "StatefulSet", "uid": "fb-sts", "controller": True}]},
            "spec": spec, "status": {"phase": "Running", "containerStatuses": [
                {"name": "feedback", "imageID": f"{repo}@{digest}"}]}})
    (tree[0] / "pods.json").write_text(json.dumps(pods))


def test_release_path_verifies_the_feedback_pod_against_the_agent_digest(tree):
    digests = _release(tree)
    _write_feedback_pod(tree, digests["agent"])
    r = _run(tree, *FEEDBACK_ENV)
    assert r.returncode == 0, r.stderr
    assert "running images match the verified registry digests (4 roles)" in r.stdout
    values = (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
    assert f'digest: "{digests["agent"]}"' in values
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert rendered.count(f"image: reg.internal/rosetta-agent@{digests['agent']}") == 2


@pytest.mark.parametrize("problem", ["wrong-digest", "missing-pod"])
def test_feedback_pod_with_another_image_or_no_pod_fails_after_rollout(tree, problem):
    digests = _release(tree)
    if problem == "wrong-digest":
        _write_feedback_pod(tree, "sha256:" + "9" * 64)
    else:
        _write_feedback_pod(tree, digests["agent"], replicas=0)
    r = _run(tree, *FEEDBACK_ENV)
    assert r.returncode != 0
    assert "running pods do not use the verified registry images" in r.stderr
    if problem == "wrong-digest":
        assert "pod rag-feedback-0 container feedback runs sha256:" + "9" * 64 in r.stderr
    else:
        assert "StatefulSet rag-feedback has 0 current pods, expected 1" in r.stderr


TRACE_QUERY = ('. scripts/airgap/common.sh; NAMESPACE=ns; KC=kubectl; FLAGS; resolve_trace_query; '
               'printf "%s|%s|%s" "${TRACE_QUERY_URL-}" "${TRACE_QUERY_USER-}" "${TRACE_QUERY_PASSWORD-}"')
BUNDLED_TRACE = "http://openobserve:5080|test-user|Test-pass1"


def _trace_query(tree, flags, env=None):
    """Run the real common.sh resolver and return its three resolved fields."""
    return subprocess.run(
        ["sh", "-c", TRACE_QUERY.replace("FLAGS", flags)], cwd=tree[0], capture_output=True,
        text=True, check=False,
        env={"PATH": system_path(tree[0] / 'bin'), "HELM_LOG": str(tree[1]), **(env or {})})


def test_default_smoke_gets_trace_query_settings_without_manual_env(tree):
    """With tracing on, airgap smoke needs no TRACE_QUERY_* env: the URL
    is the in-cluster OpenObserve and the credentials come from the Secret."""
    r = _trace_query(tree, "OTEL_TRACING_ENABLED=1")
    assert r.returncode == 0, r.stderr
    assert r.stdout == BUNDLED_TRACE
    assert _trace_query(tree, "OTEL_TRACING_ENABLED=0").stdout == "||"


def test_external_otlp_endpoint_has_no_bundled_trace_query_default(tree):
    """With tracing.endpoint set there is no bundled OpenObserve, so no
    default URL or Secret read is applied; operator values pass through."""
    flags = "OTEL_TRACING_ENABLED=1; OTEL_BUNDLED=0"
    unset = _trace_query(tree, flags)
    assert unset.returncode == 0 and unset.stdout == "||"
    given = _trace_query(tree, flags, {"TRACE_QUERY_URL": "http://oo.platform:5080",
                                       "TRACE_QUERY_USER": "u", "TRACE_QUERY_PASSWORD": "p"})
    assert given.returncode == 0, given.stderr
    assert given.stdout == "http://oo.platform:5080|u|p"


def test_task_runner_empty_trace_query_vars_get_bundled_defaults(tree):
    """The task runner exports every operator key, empty when unset: on the
    bundled path empty means unset (defaults and Secret credentials), while a
    non-empty operator value still wins."""
    flags = "OTEL_TRACING_ENABLED=1; OTEL_BUNDLED=1"
    empty = _trace_query(tree, flags, dict.fromkeys(("TRACE_QUERY_URL", "TRACE_QUERY_USER",
                                                     "TRACE_QUERY_PASSWORD"), ""))
    assert empty.returncode == 0, empty.stderr
    assert empty.stdout == BUNDLED_TRACE
    given = _trace_query(tree, flags, {"TRACE_QUERY_URL": "http://x:1", "TRACE_QUERY_USER": "u",
                                       "TRACE_QUERY_PASSWORD": "p"})
    assert given.stdout == "http://x:1|u|p"


@pytest.mark.parametrize("given", [{}, {"TRACE_QUERY_USER": "operator-user-sentinel"}])
def test_smoke_trace_query_with_bundled_backend_and_absent_secret_fails_fixed(tree, given):
    """Bundled backend without openobserve-credentials: dies with the fixed code and prints no
    credential."""
    r = _trace_query(tree, "OTEL_TRACING_ENABLED=1; OTEL_BUNDLED=1", {"OO_SECRET_ABSENT": "1", **given})
    assert r.returncode != 0
    assert r.stdout == ""
    assert ("E_OPENOBSERVE_CREDENTIALS: cannot read root-user-email and root-user-password "
            "from Secret openobserve-credentials") in r.stderr
    for value in ("test-user", "Test-pass1", "operator-user-sentinel", "NotFound"):
        assert value not in r.stdout + r.stderr


def _pw_run(tree, password):
    return _run(tree, ("OO_PASSWORD_B64", b64(password)))


@pytest.mark.parametrize("password,accepted", [
    ("Aa1!" + "x" * 4, True),      # exactly 8 characters are accepted
    ("Aa1!" + "x" * 124, True),    # exactly 128
    ("Aa1!" + "é" * 3, False),     # 7 chars but 10 bytes
    ("Aa1!" + "é" * 4, True),      # 8 chars, 12 bytes
    ("Aa1!" + "é" * 124, True),    # 128 chars, 252 bytes
    ("Aa1!" + "é" * 125, False),   # 129 chars
], ids=["8-chars", "128-chars", "7-chars-10-bytes", "8-chars-12-bytes",
        "128-chars-252-bytes", "129-chars"])
def test_openobserve_password_length_counts_characters_not_bytes(tree, password, accepted):
    r = _pw_run(tree, password)
    if accepted:
        assert r.returncode == 0, r.stderr
        return
    assert r.returncode != 0
    assert "E_OPENOBSERVE_WEAK_PASSWORD" in r.stderr
    assert password not in r.stdout + r.stderr
    assert _mutations(tree) == []


# --- Stored-layout preflight before any cluster change ----------------------


@pytest.fixture
def qdrant():
    fake = FakeQdrant()
    yield fake
    fake.close()


def _layout_env(qdrant, *extra):
    return (("FAKE_QDRANT_URL", qdrant.url), ("FAKE_READ_KEY", FakeQdrant.READ_KEY), *extra)


def _bound_alias(qdrant, *, bound=True, rules=None, manifest=True, gen="mainframe_manuals__gen1"):
    """A published generation as ingest leaves it: the publication record and the representation
    manifest (built under `rules`, by default this checkout's) in its completions collection."""
    from rosetta.ingest.publish import publication_metadata_point_id
    from rosetta.ingest.representation import manifest_point_id
    from rosetta.ingest.rules_version import extraction_rules_version

    qdrant.add_collection(gen, [{"id": 1, "vector": {"dense": [0.0] * 4}}])
    payload = {"record_type": "publication-metadata", "target_collection": gen + "__completions"}
    if bound:
        payload.update(build_schema=3, build_id="b1", logical_alias="mainframe_manuals", data_collection=gen)
    points = [{"id": publication_metadata_point_id(gen + "__completions"), "vector": {"dense": [0.0] * 4},
               "payload": payload}]
    if manifest:
        points.append({"id": manifest_point_id(gen + "__completions"), "vector": {"dense": [0.0] * 4},
                       "payload": {"record_type": "representation-manifest", "state": "committed",
                                   "manifest": {"extraction_rules": rules or extraction_rules_version()}}})
    qdrant.add_collection(gen + "__completions", points)
    qdrant.aliases["mainframe_manuals"] = gen


def _first_mutation_free(tree):
    log = _helm_log(tree)
    assert "upgrade" not in log.split() and "new-project" not in log
    assert not re.search(r"^(create|delete|apply)$", log, re.MULTILINE), log


def test_legacy_plain_collection_refuses_before_any_mutation(tree, qdrant):
    qdrant.add_collection("mainframe_manuals", [{"id": 1, "vector": {"dense": [0.0] * 4}}])
    qdrant.add_collection("mainframe_manuals__completions", [])
    result = _run(tree, *_layout_env(qdrant))
    assert result.returncode != 0
    assert "E_LEGACY_COLLECTION" in result.stderr
    assert ("(the layout of release d53595e), which this release cannot serve or ingest. Nothing was changed. "
            "This release cannot migrate it: the last release with the flat-collection migration "
            "(airgap:retire-legacy --stage copy, then --stage retire) is 5bdf0ece; run it from that "
            "release's workspace by its runbook, then upgrade from there "
            "(docs/install_and_ops.md#upgrade-from-a-legacy-flat-collection-issue-1070).") in result.stderr
    assert "install_and_ops.md#upgrade-from-a-legacy-flat-collection-issue-1070" in result.stderr
    _first_mutation_free(tree)
    assert _mutations(tree) == []
    # Read-only probe with the pod's serving key; no key in any output.
    assert all(op.split(":")[0] in ("aliases_get", "exists") for op in qdrant.ops), qdrant.ops
    for text in (result.stdout, result.stderr, _helm_log(tree)):
        assert FakeQdrant.READ_KEY not in text


def test_alias_published_layout_passes_and_deploys(tree, qdrant):
    _bound_alias(qdrant)
    result = _run(tree, *_layout_env(qdrant))
    assert result.returncode == 0, result.stderr
    assert "Stored layout: mainframe_manuals is an alias" in result.stdout
    assert "upgrade" in _helm_log(tree)


@pytest.mark.parametrize("build_first", [False, True], ids=["deploy", "the-pipeline-that-builds-first"])
def test_a_generation_built_under_other_rules_refuses_before_any_mutation(tree, qdrant, build_first):
    """This release's agent would refuse the live generation and the rollout would stall while the
    earlier pods answer: deploy refuses first, names the pipeline's build-first order, and records
    the live generation for pipeline.sh. For a pipeline that has all it needs it is a step, not a FAIL."""
    _bound_alias(qdrant, rules="0123456789abcdef", gen="mainframe_manuals__genA")
    result = _run(tree, *_layout_env(qdrant), *([("ROSETTA_BUILD_FIRST", "1")] if build_first else []))
    assert result.returncode != 0
    assert "built under other extraction rules than this release's" in result.stdout
    if build_first:
        assert "FAIL" not in result.stdout + result.stderr
        assert ("==> Not deployed yet, as planned: the live generation mainframe_manuals__genA was built under other "
                "extraction rules, which this release's agent refuses. Nothing was changed.") in result.stdout
    else:
        assert ("FAIL: E_RULES_CHANGED: the live generation mainframe_manuals__genA was built under other "
                "extraction rules") in result.stderr
        assert "INGEST_REINGEST=true, CORPUS_PVC and INGEST_TIMEOUT=86400" in result.stderr
        assert "run-task.sh airgap:pipeline" in result.stderr
    tmp_path, _ = tree
    assert (tmp_path / "dist" / "stored-rules-changed").read_text() == "mainframe_manuals__genA\n"
    _first_mutation_free(tree)
    assert _mutations(tree) == []
    # Read-only, with the pod's serving key.
    assert all(op.split(":")[0] in ("aliases_get", "exists", "retrieve") for op in qdrant.ops), qdrant.ops


@pytest.mark.parametrize("built", [
    {"embed_model": "another"}, {"embed_model_revision": "rev-0"}, {"dense_dim": 128}, {"dense_dim": 64}])
def test_a_generation_built_with_another_embedding_setting_refuses_before_any_mutation(tree, qdrant, built):
    """The same rules, another model, revision or dimension: named by its key, before any change.
    An equal value deploys."""
    _bound_alias(qdrant, gen="mainframe_manuals__genA")
    points = qdrant.collections["mainframe_manuals__genA__completions"]["points"].values()
    next(p["payload"]["manifest"] for p in points if "manifest" in p["payload"]).update(
        {"embed_model": "embed", "embed_model_revision": "rev-1", "dense_dim": 64, **built})
    result = _run(tree, *_layout_env(qdrant))
    recorded = tree[0] / "dist" / "stored-rules-changed"
    if built == {"dense_dim": 64}:
        assert result.returncode == 0, result.stderr
        assert not recorded.exists()
        return
    key = {"embed_model": "EMBED_MODEL", "embed_model_revision": "EMBED_MODEL_REVISION", "dense_dim": "DENSE_DIM"}[
        next(iter(built))]
    assert result.returncode != 0
    assert (f"FAIL: E_EMBEDDING_CHANGED: the live generation mainframe_manuals__genA was built with another value of "
            f"{key} than airgap.env has") in result.stderr
    # The pipeline builds first on this record, as after a rules change.
    assert recorded.read_text() == "mainframe_manuals__genA\n"
    assert _mutations(tree) == []


def _lock_calls(tree):
    log = tree[0] / "bin" / "kubectl.lock"
    return log.read_text().split() if log.exists() else []


@pytest.mark.parametrize(("env", "said"), [
    ({"LOCK_HELD": "airgap:ingest|ann|other-host|7|2026-01-02T03:04:05Z"},
     ("E_CHANGE_RUNNING: airgap:ingest holds namespace ns since 2026-01-02T03:04:05Z (by ann on other-host, process 7). "
      "airgap:deploy changed nothing. Look on that host whether it still runs.")),
    ({"LOCK_HELD": "airgap:deploy|ann|HERE|999999999|2026-01-02T03:04:05Z"}, "That process is gone from this host"),
    ({"LOCK_HELD": "airgap:deploy|ann|HERE|1|2026-01-02T03:04:05Z"}, "That process exists on this host: wait for it."),
    ({"INGEST_JOB": "0a1b-2c||"}, "E_INGEST_RUNNING: job/ingest in namespace ns has not finished"),
    ({"HELM_PENDING": "sh.helm.release.v1.qdrant.v7 "},
     "E_HELM_PENDING: Helm's record sh.helm.release.v1.qdrant.v7 says that an earlier deploy never ended"),
    ({"ROSETTA_CHANGE_LOCK": "mine", "LOCK_UID": "another"}, "E_CHANGE_LOCK_LOST"),
], ids=["held", "stale", "alive", "ingest", "helm-pending", "lost"])
def test_another_change_in_the_namespace_stops_the_deploy_before_any_mutation(tree, env, said):
    env = {key: value.replace("HERE", os.uname().nodename) for key, value in env.items()}
    result = _run(tree, *env.items())
    assert result.returncode == 1
    assert said in result.stderr
    if "LOCK_HELD" in env:
        assert result.stderr.rstrip().endswith("-n ns delete configmap rosetta-change-lock")
    assert _mutations(tree) == []
    # Another's lock is never removed, an own one always.
    assert _lock_calls(tree) == {"INGEST_JOB": ["take", "release"], "LOCK_HELD": ["take"]}.get(next(iter(env)), [])


@pytest.mark.parametrize("fails", [False, True])
def test_the_deploy_gives_its_lock_back(tree, fails):
    result = _run(tree, ("INGEST_JOB", "0a1b-2c||Complete=True,"), *([("ROLLOUT_FAIL", "1")] if fails else []))
    assert (result.returncode != 0) is fails, result.stderr
    assert "upgrade" in _helm_log(tree)
    assert _lock_calls(tree) == ["take", "release"]


def _kept_generation(qdrant, gen, build_id, *, served=True):
    """A generation this checkout published under the alias and then left (going back): its
    publication record with a build identity, its manifest under this checkout's rules, and,
    when it served, the two build aliases its switch created."""
    from rosetta.ingest.build import build_aliases
    from rosetta.ingest.publish import publication_metadata_point_id

    live = qdrant.aliases["mainframe_manuals"]
    _bound_alias(qdrant, gen=gen)
    qdrant.aliases["mainframe_manuals"] = live
    record = qdrant.collections[gen + "__completions"]["points"][publication_metadata_point_id(gen + "__completions")]
    record["payload"]["build_id"] = build_id
    if served:
        data_alias, control_alias = build_aliases("mainframe_manuals", build_id)
        qdrant.aliases[data_alias] = gen
        qdrant.aliases[control_alias] = gen + "__completions"


def test_after_going_back_the_refusal_names_the_forward_re_point_to_the_kept_generation(tree, qdrant):
    """Gone back to the earlier release's generation, with this release's published generation
    kept: deploy still refuses before any change, but names the re-point forward (nothing
    embedded), not the re-embed into a third generation."""
    _bound_alias(qdrant, rules="0123456789abcdef", gen="mainframe_manuals__genA")
    _kept_generation(qdrant, "mainframe_manuals__genB", "6f1d2a54-0b6e-4c1e-9a43-1f2d3c4b5a69")
    result = _run(tree, *_layout_env(qdrant))
    assert result.returncode != 0
    assert result.stderr.strip().splitlines()[-1] == (
        "FAIL: E_RULES_CHANGED: the live generation mainframe_manuals__genA was built under other extraction "
        "rules, which this release's agent refuses, so this deploy would stall at its rollout. Nothing was "
        "changed. This release's generation mainframe_manuals__genB served before and is kept: point the alias "
        "forward to it, with nothing embedded: sh scripts/airgap/retire_legacy.sh --rollback --confirm "
        "mainframe_manuals --to mainframe_manuals__genB, then run sh scripts/tools/run-task.sh airgap:deploy "
        "again. Remove INGEST_REINGEST from airgap.env if it is still set: an ingest with it while this "
        "generation is not live re-embeds the whole corpus into a third generation "
        "(docs/install_and_ops.md#upgrade-across-a-rules-change).")
    tmp_path, _ = tree
    # No build-first record: the pipeline stops with this refusal and builds nothing.
    assert not (tmp_path / "dist" / "stored-rules-changed").exists()
    _first_mutation_free(tree)
    assert _mutations(tree) == []
    assert all(op.split(":")[0] in ("aliases_get", "exists", "retrieve") for op in qdrant.ops), qdrant.ops


def test_after_going_back_with_several_kept_generations_the_refusal_names_each_and_the_listing(tree, qdrant):
    """After a dense quantization change this release has more than one served generation: the
    refusal names them all and the re-point, never the re-embed."""
    _bound_alias(qdrant, rules="0123456789abcdef", gen="mainframe_manuals__genA")
    _kept_generation(qdrant, "mainframe_manuals__genB", "6f1d2a54-0b6e-4c1e-9a43-1f2d3c4b5a69")
    _kept_generation(qdrant, "mainframe_manuals__genB2", "9a8b7c6d-5e4f-4a3b-9c2d-1e0f2a3b4c5d")
    result = _run(tree, *_layout_env(qdrant))
    assert result.returncode != 0
    assert result.stderr.strip().splitlines()[-1] == (
        "FAIL: E_RULES_CHANGED: the live generation mainframe_manuals__genA was built under other extraction "
        "rules, which this release's agent refuses, so this deploy would stall at its rollout. Nothing was "
        "changed. Generations of this release served before and are kept: mainframe_manuals__genB "
        "mainframe_manuals__genB2. Point the alias forward to the one to serve (sh scripts/airgap/generations.sh "
        "list lists them; DENSE_QUANTIZATION must then name the chosen one's form), with nothing embedded: sh scripts/airgap/retire_legacy.sh "
        "--rollback --confirm mainframe_manuals --to <generation>, then run sh scripts/tools/run-task.sh "
        "airgap:deploy again. Remove INGEST_REINGEST from airgap.env if it is still set: an ingest with it "
        "while this generation is not live re-embeds the whole corpus into another generation "
        "(docs/install_and_ops.md#upgrade-across-a-rules-change).")
    assert not (tree[0] / "dist" / "stored-rules-changed").exists()
    _first_mutation_free(tree)
    assert _mutations(tree) == []


@pytest.mark.parametrize("reingest", ["true", ""], ids=["INGEST_REINGEST_still_set", "INGEST_REINGEST_unset"])
def test_after_going_back_the_pipeline_stops_at_deploys_forward_refusal_and_builds_nothing(tree, qdrant, reingest):
    """The whole chain after going back, as an operator runs it: airgap:pipeline with this
    release's real deploy and the store in the gone-back state. Deploy refuses with the forward
    re-point; the pipeline stops there with deploy's exit, before the ingest stage, so nothing
    is embedded and no generation is created, whether or not INGEST_REINGEST is still set; the
    only refusal printed is the forward one."""
    tmp_path, _ = tree
    shutil.copy(REPO / "scripts" / "airgap" / "pipeline.sh", tmp_path / "scripts" / "airgap" / "pipeline.sh")
    stages = tmp_path / "stages.log"
    for stage in ("validate", "load", "ingest", "smoke"):
        write_stub(tmp_path / "scripts" / "airgap" / f"{stage}.sh", f'#!/bin/sh\necho {stage} >> "$STAGE_LOG"\n')
    _bound_alias(qdrant, rules="0123456789abcdef", gen="mainframe_manuals__genA")
    _kept_generation(qdrant, "mainframe_manuals__genB", "6f1d2a54-0b6e-4c1e-9a43-1f2d3c4b5a69")
    collections, aliases = sorted(qdrant.collections), dict(qdrant.aliases)
    result = _run(tree, *_layout_env(qdrant), ("STAGE_LOG", str(stages)), ("CORPUS_PVC", "corpus"),
                  ("INGEST_REINGEST", reingest), ("INGEST_TIMEOUT", "86400"), script="pipeline.sh")
    assert result.returncode == 1
    assert stages.read_text().splitlines() == ["validate", "load"]
    fails = [line for line in result.stderr.splitlines() if line.startswith("FAIL:")]
    assert len(fails) == 1 and fails[0].startswith(
        "FAIL: E_RULES_CHANGED: the live generation mainframe_manuals__genA was built under other extraction rules")
    assert "point the alias forward to it, with nothing embedded" in fails[0]
    assert "CORPUS INGESTION FIRST" not in result.stdout and "INGEST_REINGEST=true;" not in result.stderr
    # The stored-layout line validate and deploy both print (one function) names the
    # forward re-point, not the build.
    assert "airgap:pipeline builds it before the deploy" not in result.stdout
    assert ("This release's generations that served before are kept (mainframe_manuals__genB): point the "
            "alias forward to one, with nothing embedded") in result.stdout
    assert not (tmp_path / "dist" / "stored-rules-changed").exists()
    assert sorted(qdrant.collections) == collections and qdrant.aliases == aliases
    assert all(op.split(":")[0] in ("aliases_get", "exists", "retrieve") for op in qdrant.ops), qdrant.ops
    _first_mutation_free(tree)
    assert _mutations(tree) == []


@pytest.mark.parametrize("kept", ["held", "other_rules"])
def test_without_a_served_generation_of_these_rules_the_refusal_names_the_re_embed(tree, qdrant, kept):
    """A held build that never served, or a kept generation of yet other rules: no forward
    re-point is named; the refusal is the build-first one."""
    _bound_alias(qdrant, rules="0123456789abcdef", gen="mainframe_manuals__genA")
    if kept == "other_rules":
        _bound_alias(qdrant, rules="fedcba9876543210", gen="mainframe_manuals__genC")
        qdrant.aliases["mainframe_manuals"] = "mainframe_manuals__genA"
        record = qdrant.collections["mainframe_manuals__genC__completions"]["points"]
        from rosetta.ingest.build import build_aliases
        from rosetta.ingest.publish import publication_metadata_point_id

        build_id = "0d6c7a1e-5b2f-4e3a-8c9d-7e6f5a4b3c2d"
        record[publication_metadata_point_id("mainframe_manuals__genC__completions")]["payload"]["build_id"] = build_id
        data_alias, control_alias = build_aliases("mainframe_manuals", build_id)
        qdrant.aliases[data_alias] = "mainframe_manuals__genC"
        qdrant.aliases[control_alias] = "mainframe_manuals__genC__completions"
    else:
        _kept_generation(qdrant, "mainframe_manuals__genB", "6f1d2a54-0b6e-4c1e-9a43-1f2d3c4b5a69",
                         served=kept != "held")
    result = _run(tree, *_layout_env(qdrant))
    assert result.returncode != 0
    assert "INGEST_REINGEST=true, CORPUS_PVC and INGEST_TIMEOUT=86400" in result.stderr
    assert "forward" not in result.stderr
    _first_mutation_free(tree)
    assert _mutations(tree) == []


def test_the_same_rules_pass_and_clear_an_earlier_refusal_record(tree, qdrant):
    tmp_path, _ = tree
    (tmp_path / "dist").mkdir(exist_ok=True)
    (tmp_path / "dist" / "stored-rules-changed").write_text("mainframe_manuals__genA\n")
    _bound_alias(qdrant)
    result = _run(tree, *_layout_env(qdrant))
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "dist" / "stored-rules-changed").exists()


def test_a_generation_without_a_readable_manifest_refuses(tree, qdrant):
    _bound_alias(qdrant, manifest=False)
    result = _run(tree, *_layout_env(qdrant))
    assert result.returncode != 0
    assert "E_NO_CONTRACT" in result.stderr
    assert _mutations(tree) == []


def test_the_bastion_rules_version_is_the_packages(tree):
    """The preflight (preflight.sh, after common.sh) computes this checkout's rules version with
    the package's own rule."""
    from rosetta.ingest.rules_version import extraction_rules_version

    tmp_path, _ = tree
    probe = tmp_path / "scripts" / "airgap" / "rules-probe.sh"
    probe.write_text('. "$(dirname -- "$0")/common.sh"\n. "$(dirname -- "$0")/preflight.sh"\nrelease_rules_version\n')
    r = subprocess.run(["sh", str(probe)], capture_output=True, text=True, cwd=tmp_path, check=False,
                       env={"PATH": system_path(tmp_path / "bin")})
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == extraction_rules_version()


def test_the_launcher_wait_bound_is_the_ingest_jobs_deadline():
    text = (REPO / "scripts" / "airgap" / "common.sh").read_text()
    job = (REPO / "charts" / "rosetta" / "templates" / "ingest-job.yaml").read_text()
    # ingest.job_deadline_s of limits.yaml sets both; without it each has its own default.
    deadline = re.search(r"^INGEST_JOB_DEADLINE_S=\$\{INGEST_JOB_DEADLINE_S:-(\d+)\}$", text, re.MULTILINE).group(1)
    assert f'(dig "INGEST_JOB_DEADLINE_S" {deadline} $limits)' in job


def test_unbound_alias_refuses_before_any_mutation(tree, qdrant):
    _bound_alias(qdrant, bound=False)
    result = _run(tree, *_layout_env(qdrant))
    assert result.returncode != 0
    assert "E_UNBOUND_PUBLICATION" in result.stderr
    assert _mutations(tree) == []


def test_fresh_install_and_empty_store_pass(tree, qdrant):
    """Both preflights (stored layout and immutable volume sizes) accept a first
    install; an existing default-sized StatefulSet with no corpus also passes."""
    fresh = _run(tree)
    assert fresh.returncode == 0, fresh.stderr
    assert "no Qdrant release qdrant yet (fresh install)" in fresh.stdout
    assert _run(tree, *_live_statefulset(tree)).returncode == 0
    empty = _run(tree, *_layout_env(qdrant))
    assert empty.returncode == 0, empty.stderr
    assert "no corpus collection yet" in empty.stdout


@pytest.mark.parametrize("failure", ["aliases", "exec", "statefulset"])
def test_unreadable_layout_refuses_rather_than_passes(tree, qdrant, failure):
    qdrant.add_collection("mainframe_manuals", [{"id": 1, "vector": {"dense": [0.0] * 4}}])
    extra = {"aliases": (), "exec": (("EXEC_FAIL", "1"),), "statefulset": (("STS_FAIL", "1"),)}[failure]
    if failure == "aliases":
        qdrant.faults["aliases_get"] = 5
    result = _run(tree, *_layout_env(qdrant, *extra))
    assert result.returncode != 0
    assert "E_LAYOUT_UNVERIFIED" in result.stderr
    assert "i/o timeout" not in result.stderr and "container not found" not in result.stderr
    assert _mutations(tree) == []


def test_rolled_back_layout_refuses_naming_the_last_release_with_the_migration(tree, qdrant):
    qdrant.add_collection("mainframe_manuals_d53595e_keep", [{"id": 1, "vector": {"dense": [0.0] * 4}}])
    qdrant.aliases["mainframe_manuals"] = "mainframe_manuals_d53595e_keep"
    result = _run(tree, *_layout_env(qdrant))
    assert result.returncode != 0
    assert "E_ROLLED_BACK" in result.stderr
    assert ("(a rollback is in place). Nothing was changed. "
            "This release cannot migrate it: the last release with the flat-collection migration "
            "(airgap:retire-legacy --stage copy, then --stage retire) is 5bdf0ece; run it from that "
            "release's workspace by its runbook, then upgrade from there "
            "(docs/install_and_ops.md#upgrade-from-a-legacy-flat-collection-issue-1070).") in result.stderr
    assert _mutations(tree) == []


# --- First-class site sizing for the Qdrant release -------------------------

QDRANT_SIZING = {
    "QDRANT_DATA_SIZE": "40Gi", "QDRANT_SNAPSHOT_SIZE": "60Gi",
    "QDRANT_CPU_REQUEST": "1500m", "QDRANT_MEMORY_REQUEST": "5Gi",
    "QDRANT_CPU_LIMIT": "3", "QDRANT_MEMORY_LIMIT": "7Gi",
}
QDRANT_SIZING_HELM_KEYS = {
    "QDRANT_DATA_SIZE": "persistence.size", "QDRANT_SNAPSHOT_SIZE": "snapshotPersistence.size",
    "QDRANT_CPU_REQUEST": "resources.requests.cpu", "QDRANT_MEMORY_REQUEST": "resources.requests.memory",
    "QDRANT_CPU_LIMIT": "resources.limits.cpu", "QDRANT_MEMORY_LIMIT": "resources.limits.memory",
}


def _upgrade_args(tree):
    args = _helm_log(tree).splitlines()
    return args[args.index("upgrade"):]


def test_default_deploy_passes_no_sizing_values_to_qdrant(tree):
    """Unset sizing keys leave the prod values file in charge: byte-identical render."""
    r = _run(tree)
    assert r.returncode == 0, r.stderr
    upgrade = _upgrade_args(tree)
    for helm_key in QDRANT_SIZING_HELM_KEYS.values():
        assert not any(a.startswith(helm_key + "=") for a in upgrade), helm_key


def test_each_qdrant_sizing_key_reaches_helm_as_a_literal_string(tree):
    r = _run(tree, *QDRANT_SIZING.items())
    assert r.returncode == 0, r.stderr
    upgrade = _upgrade_args(tree)
    for key, helm_key in QDRANT_SIZING_HELM_KEYS.items():
        assignment = f"{helm_key}={QDRANT_SIZING[key]}"
        assert upgrade[upgrade.index(assignment) - 1] == "--set-string", key


@pytest.mark.parametrize("name,value", [
    ("QDRANT_DATA_SIZE", "0Gi"),                             # storage: the zero branch
    ("QDRANT_DATA_SIZE", "40Gi,service.type=LoadBalancer"),  # a --set injection exposing Qdrant
    ("QDRANT_SNAPSHOT_SIZE", "40GB"),                        # storage: a malformed quantity
    ("QDRANT_CPU_REQUEST", "4Gi"),                           # CPU: a malformed quantity
    ("QDRANT_CPU_REQUEST", "0"),                             # CPU: the zero branch
    ("QDRANT_CPU_LIMIT", "x=1"),                             # a second --set injection
    ("QDRANT_MEMORY_REQUEST", "500m"),                       # memory: a malformed quantity
    ("QDRANT_MEMORY_LIMIT", "-1Gi"),                         # a negative
    ("QDRANT_CPU_LIMIT", "3"),          # default request is 4: limit below request
    ("QDRANT_MEMORY_REQUEST", "33Gi"),  # default limit is 32Gi: request above limit
])
def test_invalid_qdrant_sizing_is_refused_before_any_helm_call(tree, name, value):
    r = _run(tree, (name, value))
    assert r.returncode != 0, r.stdout
    assert name in r.stderr
    assert value not in r.stderr
    assert "upgrade" not in _helm_log(tree) and "template" not in _helm_log(tree)


def test_a_limit_below_an_explicit_request_is_refused(tree):
    r = _run(tree, ("QDRANT_CPU_REQUEST", "2"), ("QDRANT_CPU_LIMIT", "1500m"))
    assert r.returncode != 0
    assert "QDRANT_CPU_LIMIT" in r.stderr and "QDRANT_CPU_REQUEST" in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_overlay_outside_ci_names_the_sizing_keys_to_use(tree):
    """The free-form overlay stays CI-only; a site is told which keys replace it."""
    vals = tree[0] / "vals.yaml"
    vals.write_text("resources: {}\n")
    _release(tree)
    r = _run(tree, ("QDRANT_EXTRA_VALUES", str(vals)), *_RELEASE_PATH)
    assert r.returncode != 0
    assert "QDRANT_EXTRA_VALUES is a CI-rehearsal override" in r.stderr
    for key in QDRANT_SIZING:
        assert key in r.stderr, key
    assert "upgrade" not in _helm_log(tree)


def _qdrant_statefulset(rendered: str) -> dict:
    import yaml

    for doc in yaml.safe_load_all(rendered):
        if doc and doc.get("kind") == "StatefulSet":
            return doc
    raise AssertionError("no StatefulSet in the Qdrant render")


def _sizing_projection(rendered: str) -> dict:
    """Only the resources and storage-size fields: never anything else."""
    sts = _qdrant_statefulset(rendered)
    return {
        "resources": {c["name"]: c.get("resources") for c in sts["spec"]["template"]["spec"]["containers"]},
        "claims": {t["metadata"]["name"]: t["spec"]["resources"]["requests"]["storage"]
                   for t in sts["spec"].get("volumeClaimTemplates", [])},
    }


def test_sizing_keys_render_what_the_free_form_overlay_rendered(tmp_path):
    """The key proof: a site's overlay and the new keys give the same sizes."""
    import os

    helm = shutil.which("helm")
    assert helm, "pinned Helm is required"
    chart = next(REPO.glob("charts/qdrant-*.tgz"))
    base = ["template", "q", str(chart), "-n", "ns", "-f", str(REPO / "charts/qdrant-openshift.values.yaml")]
    overlay = tmp_path / "overlay.yaml"
    overlay.write_text(
        "persistence: {size: 40Gi}\nsnapshotPersistence: {size: 60Gi}\n"
        "resources:\n  requests: {cpu: 1500m, memory: 5Gi}\n  limits: {cpu: '3', memory: 7Gi}\n")
    old = subprocess.run([helm, *base, "-f", str(overlay)], capture_output=True, text=True, check=True).stdout
    env = {**os.environ, **QDRANT_SIZING}
    sets = subprocess.run(
        ["python3", "scripts/airgap/model_config.py", "--qdrant-sizing"],
        capture_output=True, text=True, check=True, cwd=REPO, env=env).stdout.split()
    args = [a for s in sets for a in ("--set-string", s)]
    new = subprocess.run([helm, *base, *args], capture_output=True, text=True, check=True).stdout
    default = subprocess.run([helm, *base], capture_output=True, text=True, check=True).stdout
    assert _sizing_projection(new) == _sizing_projection(old)
    assert _sizing_projection(new) != _sizing_projection(default)
    def non_secret(text):  # the chart generates random API keys on every render
        import yaml

        docs = [d for d in yaml.safe_load_all(text) if d and d.get("kind") != "Secret"]
        for d in docs:  # checksum annotations hash the random Secret
            if d["kind"] == "StatefulSet":
                d["spec"]["template"]["metadata"].pop("annotations", None)
        return docs

    assert non_secret(new) == non_secret(old), "every resource is identical, not only the sizing fields"


# --- Agent container sizing keys --------------------------------------------

AGENT_SIZING = {
    "AGENT_CPU_REQUEST": "500m", "AGENT_MEMORY_REQUEST": "1Gi",
    "AGENT_CPU_LIMIT": "3", "AGENT_MEMORY_LIMIT": "3Gi",
}
def _rendered_docs(tree) -> list:
    import yaml

    return [d for d in yaml.safe_load_all((tree[0] / "dist" / "agent-rendered.yaml").read_text()) if d]


def test_agent_sizing_keys_reach_only_the_agent_container(tree):
    """Unset keys render the chart default; set keys change the agent
    container's resources and nothing else."""
    import yaml

    route = (("AIRGAP_DRYRUN", "1"),)
    r = _run(tree, *route)
    assert r.returncode == 0, r.stderr
    default_text = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    chart = yaml.safe_load((REPO / "charts/rosetta/values.yaml").read_text())["resources"]["agent"]
    assert rendered_container(default_text, "agent")["resources"] == chart
    default_docs = _rendered_docs(tree)
    agent_deployment = next(d for d in default_docs if d.get("kind") == "Deployment"
                            and d["metadata"]["name"] == "rag-agent")
    assert agent_deployment["spec"]["replicas"] == 3
    assert rendered_container(default_text, "agent")["livenessProbe"]["timeoutSeconds"] == 3
    assert {k: rendered_env(default_text, "agent")[k] for k in
            ("MALLOC_ARENA_MAX", "MALLOC_TRIM_THRESHOLD_", "MALLOC_MMAP_THRESHOLD_")} == {
        "MALLOC_ARENA_MAX": "2", "MALLOC_TRIM_THRESHOLD_": "131072", "MALLOC_MMAP_THRESHOLD_": "131072"}

    r = _run(tree, *route, *AGENT_SIZING.items())
    assert r.returncode == 0, r.stderr
    sized_text = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert rendered_container(sized_text, "agent")["resources"] == {
        "requests": {"cpu": "500m", "memory": "1Gi"}, "limits": {"cpu": "3", "memory": "3Gi"}}
    # Every other rendered field is unchanged: restore the agent's resources and compare.
    sized_docs = _rendered_docs(tree)
    for doc in sized_docs:
        if doc.get("kind") == "Deployment":
            for container in doc["spec"]["template"]["spec"]["containers"]:
                if container["name"] == "agent":
                    container["resources"] = chart
    assert sized_docs == default_docs


@pytest.mark.parametrize("name,value", [
    # One key through deploy; every key and limit rule is test_map_values.py's sizing table.
    ("AGENT_CPU_REQUEST", "lots"),
])
def test_invalid_agent_sizing_is_refused_before_any_mutation(tree, name, value):
    r = _run(tree, (name, value))
    assert r.returncode != 0, r.stdout
    assert name in r.stderr and value not in r.stderr
    assert _mutations(tree) == []
    assert "template" not in _helm_log(tree).split()
    assert not (tree[0] / "dist" / "agent-rendered.yaml").exists()


# --- StatefulSet volume sizes are immutable ---------------------------------

def _live_statefulset(tree, data="500Gi", snapshots="500Gi", name="qdrant"):
    path = tree[0] / "live-sts.json"
    path.write_text(json.dumps({"spec": {"volumeClaimTemplates": [
        {"metadata": {"name": "qdrant-storage"}, "spec": {"resources": {"requests": {"storage": data}}}},
        {"metadata": {"name": "qdrant-snapshots"}, "spec": {"resources": {"requests": {"storage": snapshots}}}},
    ]}}))
    return ("LIVE_STS_FILE", str(path)), ("LIVE_STS_NAME", name)


def _mutations_before_refusal(tree):
    log = _helm_log(tree)
    return [w for w in ("upgrade", "create", "new-project", "delete") if w in log.split()]


def test_a_changed_qdrant_volume_size_is_refused_before_any_change(tree):
    r = _run(tree, *_live_statefulset(tree, data="40Gi", snapshots="60Gi"), ("QDRANT_DATA_SIZE", "50Gi"),
             ("QDRANT_SNAPSHOT_SIZE", "60Gi"))
    assert r.returncode != 0
    assert "QDRANT_DATA_SIZE" in r.stderr and "immutable" in r.stderr
    assert "QDRANT_SNAPSHOT_SIZE" not in r.stderr, "only the mismatching volume is named"
    assert "50Gi" not in r.stderr and "40Gi" not in r.stderr
    assert _mutations_before_refusal(tree) == []


def test_default_sizes_against_a_site_sized_statefulset_are_refused(tree):
    """Forgetting the keys on a later upgrade must not fall back to 500Gi silently."""
    r = _run(tree, *_live_statefulset(tree, data="40Gi", snapshots="60Gi"))
    assert r.returncode != 0
    assert "QDRANT_DATA_SIZE" in r.stderr and "QDRANT_SNAPSHOT_SIZE" in r.stderr
    assert _mutations_before_refusal(tree) == []


def test_equal_sizes_in_another_unit_pass(tree):
    r = _run(tree, *_live_statefulset(tree, data="40Gi", snapshots="61440Mi"), ("QDRANT_DATA_SIZE", "40960Mi"),
             ("QDRANT_SNAPSHOT_SIZE", "60Gi"))
    assert r.returncode == 0, r.stderr


def _without_release_only_fields(rendered: str) -> list:
    """The Qdrant render less what only the deploy's render sets (image, storage classes, pull
    secret) and the chart's random API keys, which differ between any two renders."""
    import yaml

    def strip(node):
        if isinstance(node, dict):
            return {k: strip(v) for k, v in node.items()
                    if k not in ("image", "imagePullSecrets", "storageClassName", "checksum/secret")}
        return [strip(v) for v in node] if isinstance(node, list) else node

    return [strip(d) for d in yaml.safe_load_all(rendered) if d and d.get("kind") != "Secret"]


def test_the_size_check_renders_what_the_deploy_applies(tree):
    """One list of chart overrides: with every override input set, the volume size check's
    render equals the deploy's, except the fields only the deploy's render sets."""
    vals = tree[0] / "extra.yaml"
    vals.write_text("replicaCount: 1\n")
    sizing = {**QDRANT_SIZING, "QDRANT_DATA_SIZE": "7Gi", "QDRANT_SNAPSHOT_SIZE": "7Gi"}
    r = _run(tree, ("CI_REHEARSAL", "1"), *sizing.items(),
             ("QDRANT_EXTRA_VALUES", str(vals)), ("PULL_SECRET", "ghcr-pull"))
    assert r.returncode == 0, r.stderr
    probe = (tree[0] / "dist" / "qdrant-size-probe.yaml").read_text()
    applied = (tree[0] / "dist" / "qdrant-rendered.yaml").read_text()
    sts = _qdrant_statefulset(applied)
    assert sts["spec"]["replicas"] == 1, "the extra values file reached the render"
    assert _sizing_projection(applied)["claims"] == {"qdrant-storage": "7Gi", "qdrant-snapshots": "7Gi"}
    assert sts["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"] == {"cpu": "3", "memory": "7Gi"}
    assert _without_release_only_fields(probe) == _without_release_only_fields(applied)


def test_an_unreadable_statefulset_is_refused(tree):
    r = _run(tree, ("LIVE_STS_FAIL", "1"))
    assert r.returncode != 0
    assert "cannot read the existing Qdrant StatefulSet" in r.stderr
    assert _mutations_before_refusal(tree) == []


# --- Retired airgap.env keys ---


def test_deploy_refuses_a_d53595e_shaped_env_before_any_cluster_call(tree):
    from tests.helpers_airgap import D53595E_SHAPED_ENV, RETIRED_ENV_KEYS, retired_keys_listed

    env_file = tree[0] / "d53595e.env"
    env_file.write_text(D53595E_SHAPED_ENV)
    r = _run(tree, ("AIRGAP_ENV", str(env_file)))
    assert r.returncode != 0, r.stdout
    assert sorted(retired_keys_listed(r.stderr)) == sorted(RETIRED_ENV_KEYS), r.stderr
    assert "sentinel-" not in r.stdout + r.stderr
    log = tree[1]
    assert not log.exists() or log.read_text() == ""
    assert not ((tree[0]) / "dist").exists() or not list((tree[0] / "dist").glob("*rendered*"))


@pytest.mark.parametrize("value", ["true", "false"])
def test_deploy_refuses_the_retired_console_switch_in_the_env_file_before_any_cluster_call(tree, value):
    """ADR-0018 D4: any non-empty UI_ENABLED in airgap.env, false included, stops the deploy
    with the fixed migration line before any render or cluster call."""
    from tests.helpers_airgap import UI_ENABLED_RETIRED_LINE, retired_keys_listed

    env_file = tree[0] / "console-switch.env"
    env_file.write_text(f"UI_ENABLED={value}\n")
    r = _run(tree, ("AIRGAP_ENV", str(env_file)))
    assert r.returncode != 0, r.stdout
    assert retired_keys_listed(r.stderr) == ["UI_ENABLED"], r.stderr
    assert UI_ENABLED_RETIRED_LINE in r.stderr.splitlines()
    assert not re.search(rf"(?<![A-Z_])UI_ENABLED={value}", r.stdout + r.stderr)
    log = tree[1]
    assert not log.exists() or log.read_text() == ""
    assert not ((tree[0]) / "dist").exists() or not list((tree[0] / "dist").glob("*rendered*"))


@pytest.mark.parametrize(("release", "name"), [("rag-qdrant", "rag-qdrant"), ("vectors", "vectors-qdrant")])
def test_layout_preflight_reads_the_chart_named_statefulset(tree, release, name):
    result = _run(tree, ("QDRANT_RELEASE", release))
    assert f"statefulset/{name}" in _helm_log(tree).split("\n")
    assert result.returncode == 0, result.stderr


def test_a_release_named_qdrant_is_checked_under_the_chart_fullname(tree):
    """d53595e shape: the release name contains "qdrant", so the chart names the
    StatefulSet after the release alone (not `<release>-qdrant`). Sizes differ:
    refuse with zero helm upgrade and no cluster mutation."""
    r = _run(tree, ("QDRANT_RELEASE", "qdrant"), *_live_statefulset(tree, data="40Gi", snapshots="60Gi", name="qdrant"))
    assert r.returncode != 0
    assert "QDRANT_DATA_SIZE" in r.stderr and "immutable" in r.stderr
    assert _mutations_before_refusal(tree) == []
    assert "get namespace" not in _helm_log(tree) or "create" not in _helm_log(tree)


def test_another_release_name_resolves_its_own_statefulset_name(tree):
    r = _run(tree, ("QDRANT_RELEASE", "vec"), *_live_statefulset(tree, data="40Gi", snapshots="60Gi", name="vec-qdrant"))
    assert r.returncode != 0 and "immutable" in r.stderr


def test_layout_preflight_refuses_a_release_without_its_statefulset(tree):
    """Same fresh-install rule as the volume-size check: a Helm release record
    without its StatefulSet is not a fresh install."""
    result = _run(tree, ("HELM_RELEASE_SECRET", "qdrant"))
    assert result.returncode != 0
    assert "E_LAYOUT_UNVERIFIED" in result.stderr and "StatefulSet was not found" in result.stderr
    assert _mutations(tree) == []


# ------------------------------- next-deploy adoption of the whole render

def _rendered_inventory(tree):
    """Every object the last deploy rendered, as the next deploy's Helm-owned
    live inventory (what kubectl get -f returns after the first release)."""
    import yaml

    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    objects = [(d["apiVersion"], d["kind"], d["metadata"]["name"])
               for d in yaml.safe_load_all(rendered) if d]
    return _live_inventory(tree, objects, **HELM_OWNED), objects


def _idp_ca(tree):
    """A real self-signed CA certificate (map_values loads every PEM block)."""
    key, crt = tree[0] / "idp-ca.key", tree[0] / "idp-ca.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=idp-ca", "-keyout", str(key), "-out", str(crt)],
                   check=True, capture_output=True)
    return str(crt)


def test_next_deploy_adopts_every_object_the_full_render_created(tree):
    """With Open WebUI (IdP CA), feedback and metrics on, the preflight must adopt the whole
    render: an object missing from check_app_ownership.ALLOWED refuses every second deploy."""
    extra = (("OPENWEBUI_IDP_CA_FILE", _idp_ca(tree)), *FEEDBACK_ENV, ("METRICS_ENABLED", "true"))
    first = _owui_deploy(tree, *extra)
    assert first.returncode == 0, first.stderr
    inventory, objects = _rendered_inventory(tree)
    for name in ("rag-openwebui-proxy", "rag-openwebui-idp-ca", "rag-openwebui-pipe"):
        assert ("v1", "ConfigMap", name) in objects, name
    second = _owui_deploy(tree, *extra, ("OWNERSHIP_FILE", inventory))
    assert second.returncode == 0, second.stderr
    assert "ownership preflight refused" not in second.stderr
    assert _helm_log(tree).count("upgrade") >= 2


@pytest.mark.parametrize("name", ["rag-openwebui-proxy", "rag-openwebui-idp-ca"])
def test_foreign_open_webui_configmaps_are_refused_and_named(tree, name):
    inventory = _live_inventory(tree, [("v1", "ConfigMap", name)],
                                annotations={"meta.helm.sh/release-name": "other"})
    r = _owui_deploy(tree, ("OWNERSHIP_FILE", inventory))
    assert r.returncode != 0
    assert (f"ownership preflight refused (application resource belongs to another Helm "
            f"release: v1 ConfigMap/{name})") in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_ownership_refusal_names_only_a_valid_identity_and_never_values():
    """The refusal names apiVersion, kind and name when they look like
    Kubernetes identities; anything else prints <invalid>, and annotation,
    label and data values never reach the output."""
    import sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "scripts" / "airgap" / "check_app_ownership.py"

    def refuse(item):
        r = subprocess.run([sys.executable, str(script), "ns"], input=json.dumps(item),
                           capture_output=True, text=True, check=False)
        assert r.returncode != 0
        return r.stderr

    unlisted = refuse({"apiVersion": "v1", "kind": "ConfigMap",
                       "metadata": {"name": "site-config", "namespace": "ns"},
                       "data": {"token": "data-value-xyz"}})
    assert "(unexpected application resource inventory: v1 ConfigMap/site-config)" in unlisted
    assert "data-value-xyz" not in unlisted
    foreign = refuse({"apiVersion": "v1", "kind": "ConfigMap",
                      "metadata": {"name": "rag-openwebui-proxy", "namespace": "ns",
                                   "annotations": {"meta.helm.sh/release-name": "annotation-xyz"}}})
    assert "v1 ConfigMap/rag-openwebui-proxy" in foreign and "annotation-xyz" not in foreign
    forged = refuse({"apiVersion": "v1", "kind": "ConfigMap",
                     "metadata": {"name": "x\nFAIL: forged line", "namespace": "ns"}})
    assert "v1 ConfigMap/<invalid>" in forged and "forged line" not in forged



# ------------------------------------------- Splunk gateway (ADR-0015)

SPLUNK_BEARER = "Zz9_-" * 8  # 40 characters of the allowed set
SPLUNK_OBJECTS = [
    ("apps/v1", "Deployment", "rag-splunk-gateway"),
    ("v1", "Service", "rag-splunk-gateway"),
    ("v1", "ConfigMap", "rag-splunk-gateway"),
    ("networking.k8s.io/v1", "NetworkPolicy", "rag-splunk-gateway"),
]


def _splunk_env(tree, *, auth=None, **env):
    """An enabled bearer-mode Splunk gateway with a Team model, for two groups: the admin role and
    a team that is narrower than the sign-in role."""
    root = tree[0]
    config = root / "site-splunk-gateway.json"
    doc = {"gateway": "splunk", "backend": {
        "ca_file": "/etc/mainframe-rag/splunk-gateway/ca-bundle.crt", "base_url": "https://splunk.example.test:8089",
        "allowed_indexes": ["main"], "templates": [
            {"name": "errors", "description": "Errors.", "indexes": ["main"], "search": "error"}]}}
    if auth is not None:
        doc["auth"] = auth
    config.write_text(json.dumps(doc))
    ca = root / "site-splunk-ca.pem"
    ca.write_text((REPO / "tests" / "fixtures" / "extension-surface-idp-ca.pem").read_text())
    selected = {
        "SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_AUTH_MODE": "bearer", "SPLUNK_GATEWAY_SECRET": "splunk-gw",
        "SPLUNK_GATEWAY_CONFIG_FILE": str(config), "SPLUNK_GATEWAY_CA_FILE": str(ca),
        "SPLUNK_EGRESS_CIDRS": "192.0.2.10/32", "TEAM_MODEL_EGRESS_CIDRS": "198.51.100.0/24",
        "LLM_MODEL_REASONING": "reasoner", "LLM_BASE_URL": "https://llm.example.test/v1",
        "GATEWAY_API_KEY_SECRET": "gw-keys", "SPLUNK_BEARER_B64": b64(SPLUNK_BEARER),
        "SPLUNK_TOOL_GROUPS": "splunk-users,docs-admins", **env,
    }
    return tuple(selected.items())


def _splunk_deploy(tree, *extra, auth=None, **env):
    return _owui_deploy(tree, *_splunk_env(tree, auth=auth, **env), *extra)


def _assert_bearer_never_shown(tree, r, value=SPLUNK_BEARER):
    for text in (r.stdout, r.stderr, _helm_log(tree)):
        assert value not in text


def test_splunk_gateway_is_off_by_default_and_the_deploy_is_unchanged(tree):
    r = _run(tree)
    assert r.returncode == 0, r.stderr
    assert "==> Splunk gateway off (SPLUNK_GATEWAY_ENABLED=false)" in r.stdout
    assert "rag-splunk-gateway" not in (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "teamTools" not in (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
    log = _helm_log(tree)
    assert "rag-splunk-gateway" not in log and "splunk" not in log


def test_splunk_gateway_bearer_deploy_checks_secrets_renders_and_waits(tree):
    r = _splunk_deploy(tree)
    assert r.returncode == 0, r.stderr
    assert "==> Splunk gateway on: Deployment rag-splunk-gateway (1 replica, agent image), bearer mode" in r.stdout
    assert ("Secret splunk-gw; permitted to the groups in SPLUNK_TOOL_GROUPS; Team model on (TEAM_MODEL_EGRESS_CIDRS "
            "set): Open WebUI calls the gateway itself, granted to the same groups; egress only to") in r.stdout
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    for _api, kind, name in SPLUNK_OBJECTS:
        assert re.search(rf"kind: {kind}\nmetadata:\n  name: {name}\n", rendered), kind
    log = _helm_log(tree)
    flat = log.replace("\n", " ")
    # Key presence (go-template) for both keys, Open WebUI's LiteLLM key, then
    # the bearer secret's shape, all before the release.
    for key in ("splunk-mcp-token", "bearer-secret"):
        assert f'get secret splunk-gw -o go-template={{{{if index .data "{key}"}}}}' in flat
    assert 'get secret gw-keys -o go-template={{if index .data "openwebui-llm-api-key"}}' in flat
    assert flat.index("jsonpath={.data['bearer-secret']}") < flat.index("upgrade")
    assert log.index("deploy/rag-splunk-gateway") > log.index("upgrade")
    _assert_bearer_never_shown(tree, r)


@pytest.mark.parametrize(("limits_file", "wait"), [("", 330), ("deploy:\n  rollout_wait_s: 900\n", 900)])
def test_a_gateway_that_is_not_ready_fails_after_the_docs_platform_is_complete(tree, limits_file, wait):
    """A first enable may crash-loop until the site config is right: the docs
    Pipe and prompts are installed first, then the gateway wait fails the
    deploy with a fixed message that names the off switch. deploy.rollout_wait_s of
    limits.yaml is the least time of this and of every other wait."""
    own = ()
    if limits_file:
        (tree[0] / "limits.yaml").write_text(limits_file, encoding="utf-8")
        own = (("LIMITS_FILE", "limits.yaml"),)
    r = _splunk_deploy(tree, ("ROLLOUT_FAIL_TARGET", "deploy/rag-splunk-gateway"), *own)
    assert r.returncode != 0
    assert f"Splunk gateway rag-splunk-gateway is not Ready within {wait}s" in r.stderr
    assert ("deploy/rag-agent\n--timeout=" + ("900s" if own else "300s")) in _helm_log(tree)
    assert "SPLUNK_GATEWAY_ENABLED=false" in r.stderr
    log = _helm_log(tree)
    gateway_wait = log.index(f"deploy/rag-splunk-gateway\n--timeout={wait}s")
    assert log.index("/opt/rosetta/openwebui/provision_pipe.py") < gateway_wait
    assert log.index("/opt/rosetta/openwebui/provision_prompts.py") < gateway_wait
    _assert_bearer_never_shown(tree, r)


def test_splunk_gateway_oidc_mode_reads_no_bearer_secret(tree):
    auth = {"issuer": "https://idp.example.test/adfs", "audience": "urn:splunk", "allowed_groups": ["splunk-users"],
            "jwks_url": "https://idp.example.test/keys"}
    r = _splunk_deploy(tree, auth=auth, SPLUNK_GATEWAY_AUTH_MODE="oidc",
                       SPLUNK_GATEWAY_IDP_EGRESS_CIDRS="203.0.113.0/28", SPLUNK_BEARER_B64="")
    assert r.returncode == 0, r.stderr
    assert "oidc mode" in r.stdout and "SPLUNK_GATEWAY_IDP_EGRESS_CIDRS" in r.stdout
    log = _helm_log(tree)
    assert "splunk-mcp-token" in log and "bearer-secret" not in log
    assert "deploy/rag-splunk-gateway" in log


def test_splunk_gateway_oidc_config_without_auth_refuses_before_mutation(tree):
    r = _splunk_deploy(tree, SPLUNK_GATEWAY_AUTH_MODE="oidc", SPLUNK_GATEWAY_IDP_EGRESS_CIDRS="203.0.113.0/28")
    assert r.returncode != 0
    assert 'must have an "auth" object in oidc mode' in r.stderr
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize("key", ["splunk-mcp-token", "bearer-secret"])
def test_missing_splunk_gateway_secret_key_blocks_before_mutation(tree, key):
    r = _splunk_deploy(tree, ("MISSING_KEY", key))
    assert r.returncode != 0
    assert f"required Secret key is missing or empty: {key}" in r.stderr
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize("shared", [
    "api-key",  # a shared key present: the input a shortcut would wrongly pass
])
def test_the_team_model_needs_open_webuis_own_key_even_with_a_shared_key(tree, shared):
    """ADR-0010 TD3: even with a shared
    GATEWAY_API_KEY_SECRET_KEY (present in the Secret), a missing
    openwebui-llm-api-key refuses before mutation; present, the render reads it."""
    extra = {"GATEWAY_API_KEY_SECRET_KEY": shared}
    r = _splunk_deploy(tree, ("MISSING_KEY", "openwebui-llm-api-key"), **extra)
    assert r.returncode != 0
    assert ("E_TEAM_MODEL_KEY: SPLUNK_GATEWAY_ENABLED=true needs Open WebUI's own LiteLLM key, data key "
            "openwebui-llm-api-key in Secret gw-keys (ADR-0010 TD3)") in r.stderr
    assert "upgrade" not in _helm_log(tree)
    r = _splunk_deploy(tree, **extra)
    assert r.returncode == 0, r.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    owui = next(d for d in yaml.safe_load_all(rendered)
                if d and d["kind"] == "Deployment" and d["metadata"]["name"] == "rag-openwebui")
    env = {e["name"]: e for e in owui["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["OPENAI_API_KEYS"]["valueFrom"]["secretKeyRef"] == {"name": "gw-keys", "key": "openwebui-llm-api-key"}


@pytest.mark.parametrize("raw", [
    b"short-bearer-7731",
    SPLUNK_BEARER.encode() + b"\n",
    SPLUNK_BEARER.encode() + b'","x":"',
    b"",
], ids=["short", "trailing-newline", "json-breaking", "unreadable"])
def test_invalid_bearer_secret_refuses_before_mutation_without_showing_it(tree, raw):
    r = _splunk_deploy(tree, SPLUNK_BEARER_B64=b64(raw.decode()) if raw else "")
    assert r.returncode != 0
    assert ("E_SPLUNK_GATEWAY_BEARER_SECRET: Secret splunk-gw key bearer-secret must be at least 32 characters, "
            "each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown") in r.stderr
    assert "upgrade" not in _helm_log(tree)
    _assert_bearer_never_shown(tree, r)
    assert "short-bearer-7731" not in r.stdout + r.stderr + _helm_log(tree)


@pytest.mark.parametrize(("env", "message"), [
    # The selection's refusals are the mapper's table (test_map_values.py); the link row is the groups
    # row further down. These are the auth mode, switch value and Secret name the shell checks first.
    ({"SPLUNK_GATEWAY_AUTH_MODE": "mtls"}, "SPLUNK_GATEWAY_AUTH_MODE must be oidc or bearer"),
    ({"SPLUNK_GATEWAY_ENABLED": "maybe"}, "SPLUNK_GATEWAY_ENABLED must be true/false"),
    ({"SPLUNK_GATEWAY_SECRET": "Splunk_GW"}, "SPLUNK_GATEWAY_SECRET must be a DNS-subdomain name"),
])
def test_invalid_splunk_gateway_selection_fails_before_any_mutation(tree, env, message):
    r = _splunk_deploy(tree, **env)
    assert r.returncode != 0
    assert message in r.stderr
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize("obj", SPLUNK_OBJECTS, ids=[o[1] for o in SPLUNK_OBJECTS])
def test_foreign_splunk_gateway_objects_are_refused_before_any_mutation(tree, obj):
    inventory = _live_inventory(tree, [obj], annotations={"meta.helm.sh/release-name": "other"})
    r = _splunk_deploy(tree, ("OWNERSHIP_FILE", inventory))
    assert r.returncode != 0
    assert "ownership preflight refused" in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_disabling_the_splunk_gateway_leaves_removal_to_the_release(tree):
    """Rollback is SPLUNK_GATEWAY_ENABLED=false: nothing of the gateway renders
    and nothing joins the disabled-cleanup inventory (Helm prunes the four
    objects; none holds data)."""
    r = _run(tree, ("SPLUNK_GATEWAY_ENABLED", "false"))
    assert r.returncode == 0, r.stderr
    assert "rag-splunk-gateway" not in (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    cleanup = tree[0] / "dist" / "app-disabled-cleanup.json"
    assert not cleanup.exists() or "rag-splunk-gateway" not in cleanup.read_text()
    assert "delete" not in _helm_log(tree).split()



def _gateway_pods(tree, digest: str, name: str = "rag-splunk-gateway", container: str = "gateway") -> None:
    repo = ROLE_REPOS["agent"]
    spec = {"containers": [{"name": container, "image": f"{repo}:tag"}]}
    meta = {"namespace": "ns", "annotations": {"deployment.kubernetes.io/revision": "1"}}
    (tree[0] / "pods.json").write_text(json.dumps({"items": [
        {"kind": "Deployment", "metadata": {"name": name, "uid": "sg", **meta},
         "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}},
                  "template": {"spec": spec}}},
        {"kind": "ReplicaSet", "metadata": {"name": "sg-rs", "uid": "sg-rs", **meta,
         "ownerReferences": [{"kind": "Deployment", "uid": "sg", "controller": True}]}},
        {"kind": "Pod", "metadata": {"name": f"{name}-0", "namespace": "ns",
         "labels": {"app": name},
         "ownerReferences": [{"kind": "ReplicaSet", "uid": "sg-rs", "controller": True}]},
         "spec": spec, "status": {"phase": "Running", "containerStatuses": [
             {"name": container, "imageID": f"{repo}@{digest}"}]}},
    ]}))


@pytest.mark.parametrize(("role", "name", "container"), [
    ("splunk_gateway", "rag-splunk-gateway", "gateway"),
    ("gitlab_gateway", "rag-gitlab-gateway", "gateway"),
    ("zos_bridge", "rag-mcp-ftp", "bridge"),  # the z/OS bridge runs the agent image too
], ids=["splunk_gateway", "gitlab_gateway", "zos_bridge"])
@pytest.mark.parametrize("running", ["agent", "other"])
def test_release_running_image_check_binds_the_gateway_to_the_agent_digest(tree, running, role, name, container):
    """image_identity.sh maps the role deploy.sh adds after rollout to the verified agent digest."""
    agent, other = "sha256:" + "c" * 64, "sha256:" + "9" * 64
    _gateway_pods(tree, agent if running == "agent" else other, name, container)
    script = (". scripts/airgap/common.sh; . scripts/airgap/image_identity.sh; MANIFEST=dist/MANIFEST.txt; "
              f"KC=kubectl; NAMESPACE=ns; QDRANT_RELEASE=qdrant; INTERNAL_REGISTRY=reg.internal; IMAGE_SHA={IMAGE_SHA}; "
              f"IMAGE_DIGEST_AGENT={agent}; verify_running_images {role}")
    # $0 inside the tree: common.sh changes to the tree root it derives from $0.
    r = subprocess.run(["sh", "-c", script, str(tree[0] / "scripts" / "airgap" / "probe.sh")], cwd=tree[0],
                       capture_output=True, text=True, check=False,
                       env={"PATH": system_path(tree[0] / "bin"), "HELM_LOG": str(tree[1]),
                            "PODS_FILE": str(tree[0] / "pods.json")})
    if running == "agent":
        assert r.returncode == 0, r.stderr
        assert "running images match the verified registry digests (1 roles)" in r.stdout
    else:
        assert r.returncode != 0
        assert f"pod {name}-0 container {container} runs {other}, expected {agent}" in r.stderr


# Who may use a live source is its *_TOOL_GROUPS key (docs/deploy.md#tool-groups): refused before any
# change without the key, or while an Open WebUI admin role is not among its groups.
def _groups_unset(switch, key):
    return (f"{switch}=true refused without {key}: a live source is permitted only to the Open WebUI groups the "
            f"operator names, and to nobody by default. Set {key} to those groups, or keep {switch}=false")


def _admin_outside(switch, key):
    return (f"{switch}=true refused: every role in OPENWEBUI_OIDC_ADMIN_ROLES must be listed in {key}, because an "
            "Open WebUI admin can install code in that pod and reach the source whatever is granted; names are not "
            f"shown. List the admin role, or keep {switch}=false")


# People outside the team sign in, and an admin role is not a team role.
_WIDER_SIGN_IN = {"OPENWEBUI_OIDC_ALLOWED_ROLES": "zq-all-employees", "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-it-admins"}
# People outside the team sign in for Docs, and the one admin role is a team role.
_TEAM_ADMINS = {"OPENWEBUI_OIDC_ALLOWED_ROLES": "zq-all-employees", "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-team-leads"}
_MUTATING_VERBS = ("upgrade", "install", "create", "new-project", "delete", "apply", "patch", "replace",
                   "annotate", "label", "scale", "rollout", "set")


def _assert_nothing_changed(tree):
    log = _helm_log(tree).split()
    for verb in _MUTATING_VERBS:
        assert verb not in log, verb
    for name in ("agent-rendered.yaml", "rosetta-release-values.yaml"):
        assert not (tree[0] / "dist" / name).exists(), name


def _assert_refused_before_the_first_write(tree, r):
    """A link row's check: the refusal stops deploy before its namespace step, the first that
    can change the cluster, so the owner check cannot move behind a write or lose its exit."""
    _assert_nothing_changed(tree)
    assert "==> Namespace:" not in r.stdout


def _granted_groups(tree):
    """The groups the Open WebUI pod grants each Team model's tool server to, at its start."""
    return json.loads(_deployment_env(tree, "rag-openwebui", "openwebui")["ROSETTA_TOOL_GROUPS"])


def test_a_splunk_gateway_without_its_groups_key_fails_before_any_mutation(tree):
    """No key means nobody was named: refused before the release changes, showing no role. One row
    links the script to the mapper's table (test_map_values.py)."""
    r = _splunk_deploy(tree, SPLUNK_TOOL_GROUPS="")
    assert r.returncode != 0
    assert _groups_unset("SPLUNK_GATEWAY_ENABLED", "SPLUNK_TOOL_GROUPS") in r.stderr
    for shown in ("staff", "docs-admins"):
        assert shown not in r.stderr
    _assert_refused_before_the_first_write(tree, r)


def test_a_splunk_deploy_refused_for_an_admin_role_changes_nothing_and_the_next_accepted_deploy_upgrades(tree):
    """Lifecycle: after an accepted deploy whose sign-in is wider than the groups, the refused one
    leaves the release and its files alone, and the next ordinary deploy with the admin role among
    the groups upgrades again."""
    first = _splunk_deploy(tree, **_TEAM_ADMINS, SPLUNK_TOOL_GROUPS="zq-team,zq-team-leads")
    assert first.returncode == 0, first.stderr
    assert _granted_groups(tree) == {"splunk": ["zq-team", "zq-team-leads"]}
    upgrades = _helm_log(tree).split().count("upgrade")
    assert upgrades
    files = {name: (tree[0] / "dist" / name).read_bytes()
             for name in ("agent-rendered.yaml", "rosetta-release-values.yaml")}
    refused = _splunk_deploy(tree, **_WIDER_SIGN_IN, SPLUNK_TOOL_GROUPS="zq-team,zq-team-leads")
    assert refused.returncode != 0
    assert _admin_outside("SPLUNK_GATEWAY_ENABLED", "SPLUNK_TOOL_GROUPS") in refused.stderr
    assert _helm_log(tree).split().count("upgrade") == upgrades
    for name, content in files.items():
        assert (tree[0] / "dist" / name).read_bytes() == content, name
    again = _splunk_deploy(tree, **_WIDER_SIGN_IN, SPLUNK_TOOL_GROUPS="zq-team,zq-it-admins")
    assert again.returncode == 0, again.stderr
    assert _helm_log(tree).split().count("upgrade") > upgrades


# ------------------------------------------- GitLab gateway (ADR-0014)

GITLAB_OBJECTS = [
    ("apps/v1", "Deployment", "rag-gitlab-gateway"),
    ("v1", "Service", "rag-gitlab-gateway"),
    ("v1", "ConfigMap", "rag-gitlab-gateway"),
    ("networking.k8s.io/v1", "NetworkPolicy", "rag-gitlab-gateway"),
]


def _gitlab_env(tree, *, auth=None, splunk=False, **env):
    """An enabled bearer-mode GitLab gateway with a Team model, for the admin role and a team (the
    fake cluster answers every bearer-secret read with SPLUNK_BEARER_B64); with `splunk`, the
    Splunk gateway is on too, with its own groups."""
    root = tree[0]
    config = root / "site-gitlab-gateway.json"
    doc = {"gateway": "gitlab", "backend": {
        "ca_file": "/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt", "base_url": "https://gitlab.example.test",
        "allowed_groups": ["team-example"]}}
    if auth is not None:
        doc["auth"] = auth
    config.write_text(json.dumps(doc))
    ca = root / "site-gitlab-ca.pem"
    ca.write_text((REPO / "tests" / "fixtures" / "extension-surface-idp-ca.pem").read_text())
    selected = dict(_splunk_env(tree)) if splunk else {
        "TEAM_MODEL_EGRESS_CIDRS": "198.51.100.0/24", "LLM_MODEL_REASONING": "reasoner",
        "LLM_BASE_URL": "https://llm.example.test/v1", "GATEWAY_API_KEY_SECRET": "gw-keys",
        "SPLUNK_BEARER_B64": b64(SPLUNK_BEARER)}
    selected.update({
        "GITLAB_GATEWAY_ENABLED": "true", "GITLAB_GATEWAY_AUTH_MODE": "bearer", "GITLAB_GATEWAY_SECRET": "gitlab-gw",
        "GITLAB_GATEWAY_CONFIG_FILE": str(config), "GITLAB_GATEWAY_CA_FILE": str(ca),
        "GITLAB_GATEWAY_EGRESS_CIDRS": "192.0.2.30/32", "GITLAB_TOOL_GROUPS": "gitlab-users,docs-admins", **env,
    })
    return tuple(selected.items())


def _gitlab_deploy(tree, *extra, auth=None, splunk=False, **env):
    return _owui_deploy(tree, *_gitlab_env(tree, auth=auth, splunk=splunk, **env), *extra)


def test_gitlab_gateway_is_off_by_default_and_the_deploy_is_unchanged(tree):
    r = _run(tree)
    assert r.returncode == 0, r.stderr
    assert "==> GitLab gateway off (GITLAB_GATEWAY_ENABLED=false)" in r.stdout
    assert "rag-gitlab-gateway" not in (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "gitlab" not in _helm_log(tree)


def test_gitlab_gateway_bearer_deploy_checks_secrets_renders_and_waits(tree):
    r = _gitlab_deploy(tree)
    assert r.returncode == 0, r.stderr
    assert "==> GitLab gateway on: Deployment rag-gitlab-gateway (1 replica, agent image), bearer mode" in r.stdout
    assert "==> Splunk gateway off (SPLUNK_GATEWAY_ENABLED=false)" in r.stdout
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    for _api, kind, name in GITLAB_OBJECTS:
        assert re.search(rf"kind: {kind}\nmetadata:\n  name: {name}\n", rendered), kind
    assert "rag-splunk-gateway" not in rendered
    log = _helm_log(tree)
    flat = log.replace("\n", " ")
    for key in ("gitlab-token", "bearer-secret"):
        assert f'get secret gitlab-gw -o go-template={{{{if index .data "{key}"}}}}' in flat
    assert 'get secret gw-keys -o go-template={{if index .data "openwebui-llm-api-key"}}' in flat
    assert flat.index("get secret gitlab-gw -o jsonpath={.data['bearer-secret']}") < flat.index("upgrade")
    assert log.index("deploy/rag-gitlab-gateway") > log.index("upgrade")
    assert "deploy/rag-splunk-gateway" not in log
    _assert_bearer_never_shown(tree, r)


def test_both_gateways_deploy_check_both_secrets_and_wait_for_both(tree):
    r = _gitlab_deploy(tree, splunk=True)
    assert r.returncode == 0, r.stderr
    assert "==> Splunk gateway on:" in r.stdout and "==> GitLab gateway on:" in r.stdout
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    for _api, kind, name in SPLUNK_OBJECTS + GITLAB_OBJECTS:
        assert re.search(rf"kind: {kind}\nmetadata:\n  name: {name}\n", rendered), (kind, name)
    log = _helm_log(tree)
    flat = log.replace("\n", " ")
    upgrade = flat.index("upgrade")
    for secret in ("splunk-gw", "gitlab-gw"):
        assert flat.index(f"get secret {secret} -o jsonpath={{.data['bearer-secret']}}") < upgrade, secret
    for name in ("deploy/rag-splunk-gateway", "deploy/rag-gitlab-gateway"):
        assert log.index(name) > log.index("upgrade"), name
    _assert_bearer_never_shown(tree, r)


TEAM_MODELS_NOTICE = (
    "==> Notice: both team gateways are on, so each tool set has its own Team model: "
    "team-splunk.<LLM_MODEL_REASONING> and team-gitlab.<LLM_MODEL_REASONING>. An admin edits each once, with "
    "its one tool server and Builtin Tools off (docs/deploy.md#team-models-both-gateways); deploy does not see "
    "model rows, so this line prints every time")


def test_both_gateways_deploy_names_the_two_team_models_and_the_admin_step_in_one_fixed_line(tree):
    """Deploy cannot see Open WebUI's model rows, so with both gateways on it names the admin step at
    every deploy: one fixed line, before any cluster change, whose two ids are the chart's own."""
    r = _gitlab_deploy(tree, splunk=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.count(TEAM_MODELS_NOTICE + "\n") == 1
    # Beside it, only each gateway's own line speaks of a Team model.
    named = [line for line in (r.stdout + r.stderr).splitlines() if "Team model" in line]
    assert [line.split(" on: ")[0] for line in named] == ["==> Splunk gateway", "==> GitLab gateway", TEAM_MODELS_NOTICE]
    assert r.stdout.index("==> GitLab gateway on:") < r.stdout.index(TEAM_MODELS_NOTICE) < r.stdout.index(
        "==> z/OS reads ")
    # The ids are the rendered connection entries' prefixes over the reasoning model, nothing else.
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    value = re.search(r"- name: OPENAI_API_CONFIGS\n\s+value: (.+)\n", rendered)
    assert value, "no OPENAI_API_CONFIGS in the render"
    configs = json.loads(json.loads(value.group(1)))
    assert sorted(c["prefix_id"] for c in configs.values()) == ["team-gitlab", "team-splunk"]
    reasoning = dict(_gitlab_env(tree, splunk=True))["LLM_MODEL_REASONING"]
    assert reasoning not in TEAM_MODELS_NOTICE
    for config in configs.values():
        assert config["model_ids"] == [reasoning]
        assert f"{config['prefix_id']}.<LLM_MODEL_REASONING>" in TEAM_MODELS_NOTICE
    assert re.findall(r"team[a-z-]*\.<[A-Z_]+>", TEAM_MODELS_NOTICE) == [
        "team-splunk.<LLM_MODEL_REASONING>", "team-gitlab.<LLM_MODEL_REASONING>"]
    # The next ordinary deploy prints it again: nothing records that the step was done.
    again = _gitlab_deploy(tree, splunk=True)
    assert again.returncode == 0, again.stderr
    assert again.stdout.count(TEAM_MODELS_NOTICE + "\n") == 1


@pytest.mark.parametrize("gateways", [
    "splunk",  # one gateway: its single Team model line only
    "gitlab",  # the other gateway alone
])
def test_one_team_gateway_or_none_prints_no_team_models_line(tree, gateways):
    """With one gateway the Team model id is the single `team.<model>` as before, and the deploy's
    output keeps its lines: the both-gateways line is for both gateways only."""
    r = {"splunk": lambda: _splunk_deploy(tree), "gitlab": lambda: _gitlab_deploy(tree)}[gateways]()
    assert r.returncode == 0, r.stderr
    assert "both team gateways" not in r.stdout + r.stderr
    assert "team-splunk." not in r.stdout + r.stderr and "team-gitlab." not in r.stdout + r.stderr
    assert not [line for line in r.stdout.splitlines() if line.startswith("==> Notice:") and "Team model" in line]


def test_a_gitlab_gateway_that_is_not_ready_fails_after_the_docs_platform_is_complete(tree):
    r = _gitlab_deploy(tree, ("ROLLOUT_FAIL_TARGET", "deploy/rag-gitlab-gateway"))
    assert r.returncode != 0
    assert ("GitLab gateway rag-gitlab-gateway is not Ready within 330s; the rest of the release, the docs front "
            "end included, is deployed.") in r.stderr
    assert "GITLAB_GATEWAY_ENABLED=false" in r.stderr
    log = _helm_log(tree)
    gateway_wait = log.index("deploy/rag-gitlab-gateway\n--timeout=330s")
    assert log.index("/opt/rosetta/openwebui/provision_pipe.py") < gateway_wait
    _assert_bearer_never_shown(tree, r)


def test_gitlab_gateway_oidc_mode_reads_no_bearer_secret(tree):
    r = _gitlab_deploy(tree, auth={"allowed_groups": ["gitlab-users"]}, GITLAB_GATEWAY_AUTH_MODE="oidc",
                       GITLAB_GATEWAY_IDP_EGRESS_CIDRS="203.0.113.0/28", SPLUNK_BEARER_B64="")
    assert r.returncode == 0, r.stderr
    assert "oidc mode" in r.stdout and "GITLAB_GATEWAY_IDP_EGRESS_CIDRS" in r.stdout
    log = _helm_log(tree)
    assert "gitlab-token" in log and "bearer-secret" not in log


@pytest.mark.parametrize("key", ["gitlab-token", "bearer-secret", "openwebui-llm-api-key"])
def test_missing_gitlab_gateway_secret_key_blocks_before_mutation(tree, key):
    r = _gitlab_deploy(tree, ("MISSING_KEY", key))
    assert r.returncode != 0
    if key == "openwebui-llm-api-key":
        assert ("E_TEAM_MODEL_KEY: GITLAB_GATEWAY_ENABLED=true needs Open WebUI's own LiteLLM key, data key "
                "openwebui-llm-api-key in Secret gw-keys (ADR-0010 TD3)") in r.stderr
    else:
        assert f"required Secret key is missing or empty: {key}" in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_invalid_gitlab_bearer_secret_refuses_before_mutation_without_showing_it(tree):
    r = _gitlab_deploy(tree, SPLUNK_BEARER_B64=b64("short-bearer-7731"))
    assert r.returncode != 0
    assert ("E_GITLAB_GATEWAY_BEARER_SECRET: Secret gitlab-gw key bearer-secret must be at least 32 characters, "
            "each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown") in r.stderr
    assert "upgrade" not in _helm_log(tree)
    assert "short-bearer-7731" not in r.stdout + r.stderr + _helm_log(tree)


@pytest.mark.parametrize(("env", "message"), [
    # The selection's refusals are the mapper's table (test_map_values.py); the link row is the groups
    # row further down. These are the auth mode, switch value and Secret name the shell checks first.
    ({"GITLAB_GATEWAY_AUTH_MODE": "token"}, "GITLAB_GATEWAY_AUTH_MODE must be oidc or bearer"),
    ({"GITLAB_GATEWAY_ENABLED": "maybe"}, "GITLAB_GATEWAY_ENABLED must be true/false"),
    ({"GITLAB_GATEWAY_SECRET": "GitLab_GW"}, "GITLAB_GATEWAY_SECRET must be a DNS-subdomain name"),
])
def test_invalid_gitlab_gateway_selection_fails_before_any_mutation(tree, env, message):
    r = _gitlab_deploy(tree, **env)
    assert r.returncode != 0
    assert message in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_a_gitlab_gateway_with_an_admin_role_outside_its_groups_fails_before_any_mutation(tree):
    """An Open WebUI admin reaches the tools without a grant: refused before the release changes,
    alone and beside the Splunk gateway, showing no role and no group. One row links the script to
    the mapper's table (test_map_values.py)."""
    for splunk in (False, True):
        r = _gitlab_deploy(tree, splunk=splunk, GITLAB_TOOL_GROUPS="gitlab-users")
        assert r.returncode != 0
        assert _admin_outside("GITLAB_GATEWAY_ENABLED", "GITLAB_TOOL_GROUPS") in r.stderr
        for shown in ("staff", "docs-admins", "gitlab-users"):
            assert shown not in r.stderr
        _assert_refused_before_the_first_write(tree, r)


def test_a_deploy_refused_for_an_admin_role_changes_nothing_and_the_next_accepted_deploy_upgrades(tree):
    """Lifecycle: after an accepted deploy whose sign-in is wider than the groups, the refused one
    leaves the release alone, and the next ordinary deploy with the admin role among the groups
    upgrades again."""
    first = _gitlab_deploy(tree, **_TEAM_ADMINS, GITLAB_TOOL_GROUPS="zq-team-leads")
    assert first.returncode == 0, first.stderr
    assert _granted_groups(tree) == {"gitlab": ["zq-team-leads"]}
    upgrades = _helm_log(tree).split().count("upgrade")
    assert upgrades
    refused = _gitlab_deploy(tree, **_WIDER_SIGN_IN, GITLAB_TOOL_GROUPS="zq-team-leads")
    assert refused.returncode != 0
    assert _admin_outside("GITLAB_GATEWAY_ENABLED", "GITLAB_TOOL_GROUPS") in refused.stderr
    assert _helm_log(tree).split().count("upgrade") == upgrades
    again = _gitlab_deploy(tree, **_WIDER_SIGN_IN, GITLAB_TOOL_GROUPS="zq-it-admins")
    assert again.returncode == 0, again.stderr
    assert _helm_log(tree).split().count("upgrade") > upgrades


def test_next_ordinary_deploy_adopts_every_owned_gitlab_gateway_object(tree):
    """Lifecycle: the deploy after the one that created both gateways finds their eight
    objects live and proceeds."""
    inventory = _live_inventory(tree, SPLUNK_OBJECTS + GITLAB_OBJECTS, **HELM_OWNED)
    r = _gitlab_deploy(tree, ("OWNERSHIP_FILE", inventory), splunk=True)
    assert r.returncode == 0, r.stderr
    assert "ownership preflight refused" not in r.stderr
    assert "upgrade" in _helm_log(tree)


@pytest.mark.parametrize("obj", GITLAB_OBJECTS, ids=[o[1] for o in GITLAB_OBJECTS])
def test_foreign_gitlab_gateway_objects_are_refused_before_any_mutation(tree, obj):
    inventory = _live_inventory(tree, [obj], annotations={"meta.helm.sh/release-name": "other"})
    r = _gitlab_deploy(tree, ("OWNERSHIP_FILE", inventory))
    assert r.returncode != 0
    assert "ownership preflight refused" in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_disabling_the_gitlab_gateway_leaves_removal_to_the_release(tree):
    r = _run(tree, ("GITLAB_GATEWAY_ENABLED", "false"))
    assert r.returncode == 0, r.stderr
    assert "rag-gitlab-gateway" not in (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    cleanup = tree[0] / "dist" / "app-disabled-cleanup.json"
    assert not cleanup.exists() or "rag-gitlab-gateway" not in cleanup.read_text()
    assert "delete" not in _helm_log(tree).split()


# ------------------------------------------- read-only z/OS bridge (ADR-0012)

ZOS_TOKEN = "Zq7_-" * 8  # 40 characters of the allowed set
ZOS_PIPE_SECRET = "Pq4-_" * 9  # 45 characters of the allowed set
TOOLS_ENTRY_SECRET = "Te9_-" * 9  # the tool-research entry's own secret (Secret tools-pipe): another 45
ZOS_OBJECTS = [
    ("apps/v1", "Deployment", "rag-mcp-ftp"),
    ("v1", "Service", "rag-mcp-ftp"),
    ("networking.k8s.io/v1", "NetworkPolicy", "rag-mcp-ftp"),
]


# A Pipe stand-in carrying the audit-tag marker: the chart refuses reads
# unless its shipped Pipe does (ADR-0012 D3(d)).
ZOS_PIPE = OWUI_PIPE + 'ZOS_AUDIT_ENV = "RAG_ZOS_AUDIT_TAG"\n'


def _zos_deploy(tree, *extra, pipe_text=ZOS_PIPE, **env):
    """Open WebUI on (roles staff, docs-admins) plus accepted z/OS reads (plain FTP, owner-accepted)."""
    selected = {
        "ZOS_READ_ENABLED": "true", "ZOS_READ_SECRET": "zos-read", "ZOS_TOOL_GROUPS": "zos-readers,docs-admins",
        "ZOS_READ_AUDIT_SECRET": "zos-audit", "ZOS_BRIDGE_TOKEN_SECRET": "zos-bridge",
        "ZOS_READ_PIPE_SECRET": "zos-pipe",
        "ZOS_READ_DATASET_ALLOWLIST": "SYS1.PARMLIB(IEASYS00)", "ZOS_FTP_HOST": "192.0.2.44",
        "ZOS_FTP_PASSIVE_PORTS": "50000-50100", "ZOS_FTP_TRANSPORT_MODE": "plain", "ZOS_FTP_PLAIN_ACCEPTED": "true",
        "FAKE_BRIDGE_TOKEN_B64": b64(ZOS_TOKEN), "FAKE_PIPE_SECRET_B64": b64(ZOS_PIPE_SECRET),
        "FAKE_ENTRY_SECRET_B64": b64(TOOLS_ENTRY_SECRET), **env,
    }
    return _owui_deploy(tree, *selected.items(), *extra, pipe_text=pipe_text)


def _assert_token_never_shown(tree, r, value=ZOS_TOKEN):
    for text in (r.stdout, r.stderr, _helm_log(tree)):
        assert value not in text and ZOS_PIPE_SECRET not in text


def test_the_operator_lanes_tool_research_airgap_env_deploys_reads_and_both_switches(tree, tmp_path_factory):
    """The Open WebUI operator lane's airgap.env as its last step leaves it (the example, the
    lane's model lines from the workflow, `acceptance.sh operator site-env`, then
    `tools-env`), read from the file by the real common.sh, mapper and Helm: the deploy
    passes every guard of z/OS reads and tool research at the chart's request deadline and
    renders the bridge with the lane's member, both tools and research mode, and gives the
    agent and Open WebUI the lane's two Pipe Secrets, each by reference. The agent's own
    start-up rules accept the environment the pod is given."""
    from rosetta.config import Settings

    root, _log = tree
    # The cluster stand-in answers for tool research's Secret under the lane's name for it.
    kubectl = root / "bin" / "kubectl.rest"
    assert "'get secret tools-pipe '" in kubectl.read_text()
    kubectl.write_text(kubectl.read_text().replace("'get secret tools-pipe '", "'get secret rag-tools-pipe '"))
    text, site = operator_lane_tool_env(tmp_path_factory.mktemp("owui-state"), {
        "INTERNAL_REGISTRY": "reg.internal", "NAMESPACE": "ns", "STORAGE_CLASS": "standard", "IMAGE_SHA": IMAGE_SHA,
        "EMBED_MODEL": "mock-embed", "EMBED_MODEL_REVISION": "mock-embed@ci", "DENSE_DIM": "1024",
        "CORPUS_PVC": "corpus"})
    env_file = root / "airgap.env"
    env_file.write_text(text)
    set_openwebui_pin(root, GOOD_PIN)
    env = {
        "PATH": system_path(root / "bin"), "HELM_LOG": str(root / "helm-args.log"),
        "SKOPEO_REGISTRY": str(root / "registry"), "PODS_FILE": str(root / "pods.json"),
        "SNEAKERNET_TRUSTED_PUB": str(release_anchor()), "AIRGAP_ENV": str(env_file),
        "SERVICE_CA": SERVICE_CA, "OWUI_EXEC_STDIN": str(root / "exec-stdin.txt"),
        "OWUI_ROUTE_LIVE_FILE": _write_json(tree, "owui-route.json", _owui_route(host=site["OPENWEBUI_HOST"])),
        "OWUI_ADMIN_KEY_B64": b64(OWUI_ADMIN_KEY),
        "FAKE_BRIDGE_TOKEN_B64": b64(ZOS_TOKEN), "FAKE_PIPE_SECRET_B64": b64(ZOS_PIPE_SECRET),
        "FAKE_ENTRY_SECRET_B64": b64(TOOLS_ENTRY_SECRET), "FAKE_STATEMENT_B64": b64(GROUP_STATEMENT),
    }
    connected_checkout(env)
    r = run_sh(root / "scripts" / "airgap" / "deploy.sh", env, root)
    assert r.returncode == 0, r.stderr
    assert "==> z/OS reads on: Deployment rag-mcp-ftp (1 replica, agent image), plain transport, tools dataset_read" in r.stdout
    rendered = (root / "dist" / "agent-rendered.yaml").read_text()
    for _api, kind, name in ZOS_OBJECTS:
        assert re.search(rf"kind: {kind}\nmetadata:\n  name: {name}\n", rendered), kind
    agent = rendered_env(rendered, "agent")
    assert (agent["TOOL_RESEARCH_ENABLED"], agent["TOOL_RESEARCH_TOOLS"]) == ("true", "dataset_read,manuals_search")
    assert agent["RESEARCH_MODE_ENABLED"] == "true" and agent["REQUEST_DEADLINE_S"] == "270"
    assert "LANEZOS.NOTES(OPSNOTE)" in rendered and "docs Pipe installed" in r.stdout
    _assert_token_never_shown(tree, r)
    assert TOOLS_ENTRY_SECRET not in r.stdout + r.stderr + _helm_log(tree)
    # Each side holds both Pipe secrets, each from the lane's own Secret for it.
    tools_ref = {"secretKeyRef": {"name": "rag-tools-pipe", "key": "pipe-secret"}}
    read_ref = {"secretKeyRef": {"name": "rag-zos-pipe", "key": "pipe-secret"}}
    agent_refs = _deployment_secret_refs(tree, "rag-agent", "agent")
    owui_refs = _deployment_secret_refs(tree, "rag-openwebui", "openwebui")
    assert (agent_refs["TOOL_RESEARCH_ENTRY_SECRET"], agent_refs["ZOWE_MCP_PIPE_SECRET"]) == (tools_ref, read_ref)
    assert (owui_refs["RAG_TOOL_RESEARCH_ENTRY_SECRET"], owui_refs["RAG_ZOS_PIPE_SECRET"]) == (tools_ref, read_ref)
    # The pod's environment through the agent's own Settings: every literal value as rendered,
    # a stand-in of its own for each Secret reference. Both modes together start at the chart's deadline.
    given = {name.lower(): value if isinstance(value, str) else f"{name}-{'S' * 44}" for name, value in agent.items()}
    settings = Settings(_env_file=None, **{name: value for name, value in given.items() if name in Settings.model_fields})
    assert settings.tool_research_enabled and settings.research_mode_enabled and settings.zowe_mcp_enabled
    assert settings.tool_research_tool_names() == ("dataset_read", "manuals_search")
    assert settings.request_deadline_s == 270 and settings.tool_research_deadline_s == 0
    with pytest.raises(ValueError, match="strictly below REQUEST_DEADLINE_S"):
        Settings(_env_file=None, **{**{n: v for n, v in given.items() if n in Settings.model_fields},
                                    "request_deadline_s": "252"})


def test_zos_reads_are_off_by_default_and_the_deploy_is_unchanged(tree):
    r = _owui_deploy(tree)
    assert r.returncode == 0, r.stderr
    assert "==> z/OS reads off (ZOS_READ_ENABLED=false)" in r.stdout
    assert "rag-mcp-ftp" not in (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "zosRead" not in (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
    # One question alone: whether a bridge that runs from before had its logon refused.
    log = _helm_log(tree)
    assert log.count("app=rag-mcp-ftp") == 1
    log = log.replace("app=rag-mcp-ftp", "")
    assert "rag-mcp-ftp" not in log and "bridge-token" not in log and "pipe-secret" not in log
    assert "rag-group-statement" not in log  # with every live source off its Secret is not asked for


def test_zos_reads_deploy_checks_the_secret_renders_and_waits(tree):
    r = _zos_deploy(tree)
    assert r.returncode == 0, r.stderr
    assert ("==> z/OS reads on: Deployment rag-mcp-ftp (1 replica, agent image), plain transport, tools "
            "dataset_read, Secret zos-read; permitted to the groups in ZOS_TOOL_GROUPS; reached only from agent pods") in r.stdout
    assert ". Data sets: only the names in ZOS_READ_DATASET_ALLOWLIST and ZOS_READ_LIBRARY_ALLOWLIST" in r.stdout
    assert "Jobs:" not in r.stdout and "JOBS:" not in r.stdout  # no job tool is on
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    for _api, kind, name in ZOS_OBJECTS:
        assert re.search(rf"kind: {kind}\nmetadata:\n  name: {name}\n", rendered), kind
    log = _helm_log(tree)
    flat = log.replace("\n", " ")
    # Key presence: the ID in its Secret, the bearer in its own; then the bearer's shape, all before the release.
    for secret, key in (("zos-read", "ftp-user"), ("zos-read", "ftp-password"), ("zos-bridge", "bridge-token")):
        assert f'get secret {secret} -o go-template={{{{if index .data "{key}"}}}}' in flat
        assert flat.index(f'"{key}"') < flat.index("upgrade")
    assert 'get secret zos-read -o go-template={{if index .data "bridge-token"}}' not in flat
    agent = next(d for d in yaml.safe_load_all(rendered)
                 if d and d["kind"] == "Deployment" and d["metadata"]["name"] == "rag-agent")
    agent_env = {e["name"]: e for e in agent["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert agent_env["ZOWE_MCP_AUTH_TOKEN"]["valueFrom"]["secretKeyRef"] == {"name": "zos-bridge",
                                                                              "key": "bridge-token"}
    # The docs Pipe's audit key, in its own Secret, also before the release.
    assert 'get secret zos-audit -o go-template={{if index .data "audit-key"}}' in flat
    assert flat.index('"audit-key"') < flat.index("upgrade")
    owui = next(d for d in yaml.safe_load_all(rendered)
                if d and d["kind"] == "Deployment" and d["metadata"]["name"] == "rag-openwebui")
    env = {e["name"]: e for e in owui["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["RAG_ZOS_AUDIT_TAG"]["value"] == "true"
    assert env["RAG_ZOS_AUDIT_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "zos-audit", "key": "audit-key"}
    assert flat.index("jsonpath={.data['bridge-token']}") < flat.index("upgrade")
    # The Pipe secret, in its own Secret: key and shape before the release; both pods reference it.
    assert 'get secret zos-pipe -o go-template={{if index .data "pipe-secret"}}' in flat
    assert flat.index('"pipe-secret"') < flat.index("upgrade")
    assert "get secret zos-pipe -o jsonpath={.data['pipe-secret']}" in flat
    assert flat.index("jsonpath={.data['pipe-secret']}") < flat.index("upgrade")
    pipe_ref = {"name": "zos-pipe", "key": "pipe-secret"}
    assert env["RAG_ZOS_PIPE_SECRET"]["valueFrom"]["secretKeyRef"] == pipe_ref
    assert agent_env["ZOWE_MCP_PIPE_SECRET"]["valueFrom"]["secretKeyRef"] == pipe_ref
    # The key both pods state and check a user's groups with: presence and shape, also before the release.
    assert 'get secret rag-group-statement -o go-template={{if index .data "statement-key"}}' in flat
    assert flat.index("get secret rag-group-statement -o jsonpath={.data['statement-key']}") < flat.index("upgrade")
    assert GROUP_STATEMENT not in r.stdout + r.stderr + log + rendered
    # The bridge is waited for after the release, at most 180 s.
    assert log.index("deploy/rag-mcp-ftp\n--timeout=180s") > log.index("upgrade")
    _assert_token_never_shown(tree, r)


@pytest.mark.parametrize(("env", "shown"), [
    # The word with a blank at its end, as the mapper reads it; the jobs keep their prefixes.
    ({"ZOS_READ_DATASET_ALLOWLIST": "security-product ", "ZOS_READ_JES_JOBNAME_PREFIXES": "PAY"},
     (". DATA SETS: no list, the z/OS security product alone decides what the z/OS user reads. Jobs: only the "
      "prefixes in ZOS_READ_JES_JOBNAME_PREFIXES and ZOS_READ_JES_OWNER_PREFIXES\n")),
    ({"ZOS_READ_JES_JOBNAME_PREFIXES": "security-product"},
     (". Data sets: only the names in ZOS_READ_DATASET_ALLOWLIST and ZOS_READ_LIBRARY_ALLOWLIST. JOBS: no list, the "
      "z/OS security product alone decides which job output the z/OS user reads\n")),
], ids=["datasets", "jobs"])
def test_a_zos_deploy_says_for_data_sets_and_for_jobs_whether_a_list_is_in_force(tree, env, shown):
    r = _zos_deploy(tree, ZOS_READ_ENABLED_TOOLS="dataset_read,job_status", **env)
    assert r.returncode == 0, r.stderr
    assert shown in r.stdout


def test_zos_reads_with_metrics_deploy_no_platform_scrape_and_say_so(tree):
    """ADR-0012 D3(c): with z/OS reads on, metrics stay on but the platform scrape
    (ServiceMonitor, monitoring ingress) is not rendered, and the deploy says so."""
    r = _zos_deploy(tree, ("METRICS_ENABLED", "true"))
    assert r.returncode == 0, r.stderr
    assert ("Notice: the platform (UWM) scrape of the agent is disabled while z/OS reads are on: no "
            "ServiceMonitor rag-agent and no monitoring-namespace ingress to the agent port") in r.stdout
    assert not (tree[0] / "dist" / "servicemonitor-rendered.yaml").exists()
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "openshift-user-workload-monitoring" not in rendered and "policy-group: monitoring" not in rendered
    assert re.search(r'METRICS_ENABLED\n\s+value: "true"', rendered, re.MULTILINE)


def test_a_bridge_that_is_not_ready_fails_with_the_off_switch_named(tree):
    r = _zos_deploy(tree, ("ROLLOUT_FAIL_TARGET", "deploy/rag-mcp-ftp"))
    assert r.returncode != 0
    assert "z/OS bridge rag-mcp-ftp is not Ready within 180s" in r.stderr
    assert "ZOS_READ_ENABLED=false" in r.stderr
    _assert_token_never_shown(tree, r)


@pytest.mark.parametrize("key", ["ftp-user", "ftp-password", "bridge-token", "audit-key", "pipe-secret"])
def test_missing_zos_read_secret_key_blocks_before_mutation(tree, key):
    r = _zos_deploy(tree, ("MISSING_KEY", key))
    assert r.returncode != 0
    assert f"required Secret key is missing or empty: {key}" in r.stderr
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize("raw", [
    b"short-token-7731",
    ZOS_TOKEN.encode() + b"\n",
    ZOS_TOKEN.encode() + b" x",
    b"",
], ids=["short", "trailing-newline", "blank-inside", "unreadable"])
def test_invalid_bridge_token_refuses_before_mutation_without_showing_it(tree, raw):
    r = _zos_deploy(tree, FAKE_BRIDGE_TOKEN_B64=b64(raw.decode()) if raw else "")
    assert r.returncode != 0
    assert ("E_ZOS_BRIDGE_TOKEN: Secret zos-bridge key bridge-token must be at least 32 characters, each A-Z, "
            "a-z, 0-9, '_' or '-' (no newline); the value is not shown") in r.stderr
    assert "upgrade" not in _helm_log(tree)
    _assert_token_never_shown(tree, r)
    assert "short-token-7731" not in r.stdout + r.stderr + _helm_log(tree)


@pytest.mark.parametrize("raw", [
    b"short-pipe-7731",
    ZOS_PIPE_SECRET.encode() + b"\n",
    ZOS_PIPE_SECRET.encode() + b" x",
    b"",
], ids=["short", "trailing-newline", "blank-inside", "unreadable"])
def test_invalid_pipe_secret_refuses_before_mutation_without_showing_it(tree, raw):
    """The docs Pipe's secret is shaped like the bearer, checked on a pipe, never shown."""
    r = _zos_deploy(tree, FAKE_PIPE_SECRET_B64=b64(raw.decode()) if raw else "")
    assert r.returncode != 0
    assert ("E_ZOS_PIPE_SECRET: Secret zos-pipe key pipe-secret must be at least 32 characters, each A-Z, "
            "a-z, 0-9, '_' or '-' (no newline); the value is not shown") in r.stderr
    assert "upgrade" not in _helm_log(tree)
    _assert_token_never_shown(tree, r)
    assert "short-pipe-7731" not in r.stdout + r.stderr + _helm_log(tree)


def test_zos_reads_refuse_a_release_whose_pipe_has_no_audit_tag(tree):
    """Until the shipped docs Pipe carries the audit tag (ADR-0012 D3(d)), the
    chart refuses reads and the deploy stops before the release."""
    r = _zos_deploy(tree, pipe_text=OWUI_PIPE)
    assert r.returncode != 0
    assert ("zosRead.enabled=true refused: the docs Pipe this chart ships has no z/OS audit tag "
            "(ADR-0012 D3(d)), so reads would be unattributed") in r.stderr
    assert "upgrade" not in _helm_log(tree)
    _assert_token_never_shown(tree, r)


def test_zos_key_check_with_reads_off(tree):
    """Reads off: another tool's ZOS_* variable in the shell is not ours and
    passes; a misspelt key family name, or any unknown ZOS_* in airgap.env, refuses."""
    r = _owui_deploy(tree, ("ZOS_HOME", "/opt/zq"))
    assert r.returncode == 0, r.stderr
    upgrades = _helm_log(tree).count("upgrade")
    r = _owui_deploy(tree, ("ZOS_FTP_HOSTIP", "192.0.2.44"))
    assert r.returncode != 0
    assert "E_ZOS_UNKNOWN_KEY: unknown key ZOS_FTP_HOSTIP (did you mean ZOS_FTP_HOST_IP?)" in r.stderr
    assert _helm_log(tree).count("upgrade") == upgrades  # refused before any release


@pytest.mark.parametrize("source", ["file", "environment"])
def test_a_misspelt_zos_key_refuses_the_deploy(tree, source):
    """ZOS_READ_DRYRUN=true must not deploy live reads."""
    if source == "file":
        env_file = tree[0] / "airgap.env"
        env_file.write_text("ZOS_READ_DRYRUN=true\n")
        r = _zos_deploy(tree, ("AIRGAP_ENV", str(env_file)))
    else:
        r = _zos_deploy(tree, ZOS_READ_DRYRUN="true")
    assert r.returncode != 0
    # The file is checked for every key first; the environment only for the z/OS ones.
    assert {"file": "E_UNKNOWN_KEY: unknown key ZOS_READ_DRYRUN (did you mean ZOS_READ_DRY_RUN",
            "environment": "E_ZOS_UNKNOWN_KEY: unknown key ZOS_READ_DRYRUN (did you mean ZOS_READ_DRY_RUN?): z/OS read keys "
                           "must be exact"}[source] in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_an_unknown_key_in_airgap_env_stops_the_deploy_before_any_change(tree):
    """A file with a variable of its own and a retired key left empty still deploys."""
    env_file = tree[0] / "airgap.env"
    env_file.write_text("REQUEST_DEADLINE=canary-value\n")
    refused = _run(tree, ("AIRGAP_ENV", str(env_file)))
    assert refused.returncode != 0 and _mutations(tree) == []
    assert "FAIL: E_UNKNOWN_KEY: unknown key REQUEST_DEADLINE (did you mean REQUEST_DEADLINE_S" in refused.stderr
    assert ("It is used nowhere in this file, so the setting would have no effect. Correct it or take it out."
            in refused.stderr) and "canary-value" not in refused.stdout + refused.stderr
    env_file.write_text("UI_ENABLED=\nHELM_CACHE_HOME=/var/tmp/helm\nWAIT_MIN=60\n"
                        'SKOPEO_ARGS="--retry-times 3 \\\n  --dest-authfile /run/auth.json"\n')
    passed = _run(tree, ("AIRGAP_ENV", str(env_file)))
    assert passed.returncode == 0, passed.stderr
    assert "    Notice: WAIT_MIN is no key of this release; ignored unless something else reads it." in passed.stdout
    assert "HELM_CACHE_HOME" not in passed.stdout + passed.stderr


_ZOS_GUARD_C = "z/OS reads are limited to signed-in team members (ADR-0012 D3 guard (c))"


@pytest.mark.parametrize(("env", "message"), [
    # The selection's refusals are the mapper's table (test_map_values.py): one row (an admin
    # role outside the groups) links deploy to it; the switch value and the Secret name are the shell's own checks.
    ({"ZOS_TOOL_GROUPS": "zos-readers"}, _admin_outside("ZOS_READ_ENABLED", "ZOS_TOOL_GROUPS")),
    ({"ZOS_READ_ENABLED": "maybe"}, "ZOS_READ_ENABLED must be true/false"),
    ({"ZOS_READ_SECRET": "Zos_Read"}, "ZOS_READ_SECRET must be a DNS-subdomain name"),
])
def test_unsafe_or_invalid_zos_read_selection_fails_before_any_mutation(tree, env, message):
    r = _zos_deploy(tree, **env)
    assert r.returncode != 0
    assert message in r.stderr
    _assert_refused_before_the_first_write(tree, r)
    _assert_token_never_shown(tree, r)


def test_the_next_ordinary_deploy_after_a_refused_one_is_accepted(tree):
    """A refusal leaves nothing behind: the same tree deploys once the unsafe
    setting is gone."""
    refused = _zos_deploy(tree, AGENT_NETWORK_POLICY="false")
    assert refused.returncode != 0
    assert "ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY=false: " + _ZOS_GUARD_C in refused.stderr
    assert "upgrade" not in _helm_log(tree)
    r = _zos_deploy(tree)
    assert r.returncode == 0, r.stderr
    assert "upgrade" in _helm_log(tree)


def test_next_ordinary_deploy_adopts_every_owned_zos_bridge_object(tree):
    inventory = _live_inventory(tree, ZOS_OBJECTS, **HELM_OWNED)
    r = _zos_deploy(tree, ("OWNERSHIP_FILE", inventory))
    assert r.returncode == 0, r.stderr
    assert "ownership preflight refused" not in r.stderr
    assert "upgrade" in _helm_log(tree)


@pytest.mark.parametrize("obj", [*ZOS_OBJECTS, ("v1", "ConfigMap", "rag-mcp-ftp")],
                         ids=["Deployment", "Service", "NetworkPolicy", "ConfigMap"])
def test_foreign_zos_bridge_objects_are_refused_before_any_mutation(tree, obj):
    inventory = _live_inventory(tree, [obj], annotations={"meta.helm.sh/release-name": "other"})
    r = _zos_deploy(tree, ("OWNERSHIP_FILE", inventory))
    assert r.returncode != 0
    assert "ownership preflight refused" in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_disabling_zos_reads_leaves_removal_to_the_release(tree):
    r = _owui_deploy(tree, ("ZOS_READ_ENABLED", "false"), ("ZOS_READ_SECRET", "zos-read"))
    assert r.returncode == 0, r.stderr
    assert "rag-mcp-ftp" not in (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    cleanup = tree[0] / "dist" / "app-disabled-cleanup.json"
    assert not cleanup.exists() or "rag-mcp-ftp" not in cleanup.read_text()
    assert "delete" not in _helm_log(tree).split()


# --- airgap:validate refuses what deploy's preflight refuses ----------------
# Same operator input to both against the fake cluster: validate refuses first with deploy's
# refusal and leaves no trace (no dist/, no temp file, no cluster or Helm write).

# A client argument that writes (kubectl, oc and Helm verbs).
_WRITE_VERBS = {"upgrade", "install", "uninstall", "rollback", "apply", "create", "delete", "patch",
                "replace", "edit", "new-project", "scale", "label", "annotate", "cp", "rollout"}
# The explicit single-node collection policy validate requires.
_VALIDATE_ENV = (("QDRANT_SHARD_NUMBER", "1"), ("QDRANT_REPLICATION_FACTOR", "1"),
                 ("QDRANT_WRITE_CONSISTENCY_FACTOR", "1"))


def _validate(tree, *extra_env):
    root = tree[0]
    shutil.copy(REPO / "scripts" / "airgap" / "validate.sh", root / "scripts" / "airgap" / "validate.sh")
    (root / "tmp").mkdir(exist_ok=True)
    return _run(tree, *_VALIDATE_ENV, ("HELM_LOG", str(root / "validate-calls.log")),
                ("TMPDIR", str(root / "tmp")), *extra_env, script="validate.sh")


def _assert_validate_left_no_trace(tree):
    root = tree[0]
    assert not (root / "dist").exists(), sorted(p.name for p in (root / "dist").iterdir())
    assert list((root / "tmp").iterdir()) == []
    log = root / "validate-calls.log"
    calls = log.read_text().splitlines() if log.exists() else []
    assert not set(calls) & _WRITE_VERBS, sorted(set(calls) & _WRITE_VERBS)


def _refusal(text):
    """The refusal lines a run prints (its FAIL: lines and the line it ends on)."""
    lines = [line for line in text.splitlines() if line.strip()]
    return [line for line in lines if line.startswith("FAIL:")] + lines[-1:]


def _owui(tree, *extra):
    set_openwebui_pin(tree[0], GOOD_PIN)
    return (*OWUI_ENV, *extra)


def _foreign_owner(tree):
    inventory = tree[0] / "existing.json"
    inventory.write_text(json.dumps({"apiVersion": "v1", "kind": "List", "items": [
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {
            "name": "rag-agent", "namespace": "ns",
            "annotations": {"meta.helm.sh/release-name": "other", "meta.helm.sh/release-namespace": "ns"}}},
    ]}))
    return (("OWNERSHIP_FILE", str(inventory)),)


def _idp_ca_with_a_key(tree):
    path = tree[0] / "idp-ca.pem"
    path.write_text("-----BEGIN PRIVATE KEY-----\nU1lOVEhFVElD\n-----END PRIVATE KEY-----\n")
    return _owui(tree, ("OPENWEBUI_IDP_CA_FILE", str(path)))


def _second_chart(tree):
    shutil.copy(_chart(tree), tree[0] / "charts" / "qdrant-0.0.1.tgz")
    return ()


# case -> (operator input for both scripts, the refusal both print)
_PARITY_CASES = {
    "openobserve-weak-password": (lambda t: (("OO_PASSWORD_B64", b64("Short1!")),), "E_OPENOBSERVE_WEAK_PASSWORD"),
    "openobserve-missing-key": (lambda t: (("MISSING_KEY", "otlp-headers"),), "E_OPENOBSERVE_CREDENTIALS"),
    "pull-secret-key": (lambda t: (("PULL_SECRET", "registry-pull"), ("MISSING_KEY", ".dockerconfigjson")),
                        "required Secret key is missing or empty: .dockerconfigjson"),
    "gateway-leg-key": (lambda t: (("GATEWAY_API_KEY_SECRET", "gateway-keys"), ("MISSING_KEY", "embed-api-key")),
                        "required Secret key is missing or empty: embed-api-key"),
    "openwebui-secret-key": (lambda t: _owui(t, ("MISSING_KEY", "oidc-client-secret")),
                             "required Secret key is missing or empty: oidc-client-secret"),
    "openwebui-service-ca": (lambda t: _owui(t, ("SERVICE_CA", "not a certificate")),
                             "is empty or not a PEM certificate bundle"),
    "openwebui-idp-ca-not-pem": (_idp_ca_with_a_key, "OPENWEBUI_IDP_CA_FILE must hold only PEM certificates"),
    "route-to-openwebui": (lambda t: _owui(t, ("ROUTES_FILE", _route_list(t, _route("shortcut", to="rag-openwebui",
                                                                                   port="https")))),
                           "Route shortcut exposes a protected Service"),
    "app-ownership": (_foreign_owner, "ownership preflight refused"),
    "disabled-servicemonitor-unreadable": (lambda t: (("SM_READ", "fail"),),
                                           "cannot read disabled ServiceMonitor rag-agent (unexpected client error)"),
    "qdrant-volume-size": (lambda t: _live_statefulset(t, data="40Gi", snapshots="60Gi"), "QDRANT_DATA_SIZE"),
    "two-qdrant-charts": (_second_chart, "exactly one vendored Qdrant chart is required"),
    # A live source needs the group statement's own Secret: there, well formed, and no value of it
    # (a rotation's previous key included) held by another Secret the deployment names.
    "group-statement-missing": (lambda t: _owui(t, *_splunk_env(t), ("STATEMENT_ABSENT", "1")),
                                ("E_GROUP_STATEMENT_SECRET: SPLUNK_GATEWAY_ENABLED is set and Secret "
                                 "rag-group-statement (key statement-key) cannot be read in namespace 'ns'")),
    "group-statement-malformed": (lambda t: _owui(t, *_gitlab_env(t, FAKE_STATEMENT_B64=b64("short-statement-7731"))),
                                  ("E_GROUP_STATEMENT_SECRET: Secret rag-group-statement key statement-key must be "
                                   "at least 32 characters")),
    "group-statement-reused": (lambda t: _owui(t, *_splunk_env(t, FAKE_STATEMENT_B64=b64(SPLUNK_BEARER))),
                               ("E_GROUP_STATEMENT_SECRET_REUSED: Secret rag-group-statement holds a value that "
                                "another Secret of this deployment holds")),
    "group-statement-previous-reused": (lambda t: _owui(t, *_gitlab_env(
        t, FAKE_STATEMENT_B64=b64(GROUP_STATEMENT), FAKE_STATEMENT_PREVIOUS_B64=b64(GITLAB_TOKEN),
        FAKE_GITLAB_TOKEN_B64=b64(GITLAB_TOKEN))), "E_GROUP_STATEMENT_SECRET_REUSED: "),
    # Dry-run: the registry read-back that precedes the render reads no registry.
    "image-sha-not-full": (lambda t: (("AIRGAP_DRYRUN", "1"), ("IMAGE_SHA", "abc1234")),
                           "IMAGE_SHA must be a full git SHA"),
}


@pytest.mark.parametrize("case", list(_PARITY_CASES))
def test_validate_refuses_what_the_deploy_preflight_refuses(tree, case):
    build, refusal = _PARITY_CASES[case]
    env = build(tree)
    validated = _validate(tree, *env)
    assert validated.returncode != 0, validated.stdout
    assert refusal in validated.stderr, validated.stderr
    assert "SUCCESS" not in validated.stdout
    _assert_validate_left_no_trace(tree)
    deployed = _run(tree, *env)
    assert deployed.returncode != 0, deployed.stdout
    assert _refusal(deployed.stderr) == _refusal(validated.stderr)
    assert _mutations(tree) == [] and "new-project" not in _helm_log(tree).split()
    for secret in ("Short1!", b64("Short1!"), "U1lOVEhFVElD", GROUP_STATEMENT, SPLUNK_BEARER, GITLAB_TOKEN,
                   "short-statement-7731"):
        assert secret not in validated.stdout + validated.stderr + deployed.stdout + deployed.stderr


def test_validate_passes_what_deploy_accepts_and_never_touches_dist(tree):
    validated = _validate(tree)
    assert validated.returncode == 0, validated.stderr
    assert "airgap:deploy's preflight passes (read-only; nothing was changed)" in validated.stdout
    _assert_validate_left_no_trace(tree)
    assert _run(tree).returncode == 0
    # The next ordinary validate, after a deploy left its evidence in dist/,
    # neither rewrites nor removes any of it.
    dist = tree[0] / "dist"
    before = {p: p.read_bytes() for p in dist.rglob("*") if p.is_file()}
    again = _validate(tree)
    assert again.returncode == 0, again.stderr
    assert {p: p.read_bytes() for p in dist.rglob("*") if p.is_file()} == before
    assert list((tree[0] / "tmp").iterdir()) == []


def test_validate_dry_run_and_deploy_refuse_an_arm_before_any_render(tree):
    """SITE_EVAL_ARMS from the operator file, set to a serving value the same file sets: both
    print the arms check's fixed refusal before the release values are mapped (no Helm lint or
    template, no values file) and never echo the value."""
    env_file = tree[0] / "site.env"
    env_file.write_text("SITE_EVAL_ARMS=ANSWER_HIT_LIMIT:20\nANSWER_HIT_LIMIT=20\n")
    refusal = ("FAIL: SITE_EVAL_ARMS arm 1: ANSWER_HIT_LIMIT is set to the serving value; "
               "an arm must change what it names")
    validated = _validate(tree, ("AIRGAP_ENV", str(env_file)), ("AIRGAP_DRYRUN", "1"))
    log = tree[0] / "validate-calls.log"
    validate_calls = log.read_text().split() if log.exists() else []
    deployed = _run(tree, ("AIRGAP_ENV", str(env_file)))
    for result, calls in ((validated, validate_calls), (deployed, _helm_log(tree).split())):
        assert result.returncode != 0, result.stdout
        assert result.stderr.rstrip().endswith(refusal), result.stderr
        assert "Gateway keys" not in result.stdout          # the values mapper never ran
        assert not {"lint", "template"} & set(calls)
        assert "ANSWER_HIT_LIMIT:20" not in result.stdout + result.stderr
    assert not (tree[0] / "dist" / "rosetta-release-values.yaml").exists()


def test_validate_live_open_webui_reads_the_service_ca_like_deploy(tree):
    """The default-on front end needs the namespace service CA with the console
    Route off: validate reads it (deploy renders both reencrypt Routes with it)."""
    validated = _validate(tree, *_owui(tree))
    assert validated.returncode == 0, validated.stderr
    calls = (tree[0] / "validate-calls.log").read_text().splitlines()
    assert "openshift-service-ca.crt" in calls
    assert "Namespace service CA readable (PEM bundle)" in validated.stdout
    _assert_validate_left_no_trace(tree)


# --- Tool-directed research (ADR-0017 D10): default off ---

def _deployment_env(tree, name, container):
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    doc = next(d for d in yaml.safe_load_all(rendered)
               if d and d["kind"] == "Deployment" and d["metadata"]["name"] == name)
    containers = doc["spec"]["template"]["spec"]["containers"]
    return {e["name"]: e.get("value") for e in next(c for c in containers if c["name"] == container)["env"]}


# The mode with one tool listed, as an operator selects it: the entry has its own Secret.
_TOOLS_ON = {"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "dataset_read",
             "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe"}
_TOOLS_PIPE_REF = {"secretKeyRef": {"name": "tools-pipe", "key": "pipe-secret"}}


def _tools_alone_deploy(tree, *extra, **env):
    """Open WebUI on, z/OS reads off and no z/OS key set, the manuals search listed."""
    selected = {**_TOOLS_ON, "TOOL_RESEARCH_TOOLS": "manuals_search", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit",
                "FAKE_ENTRY_SECRET_B64": b64(TOOLS_ENTRY_SECRET), **env}
    return _owui_deploy(tree, *selected.items(), *extra)


def _deployment_secret_refs(tree, name, container):
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    doc = next(d for d in yaml.safe_load_all(rendered)
               if d and d["kind"] == "Deployment" and d["metadata"]["name"] == name)
    containers = doc["spec"]["template"]["spec"]["containers"]
    return {e["name"]: e["valueFrom"] for e in next(c for c in containers if c["name"] == container)["env"]
            if "valueFrom" in e}


def test_tool_research_is_off_by_default_and_the_deploy_says_nothing(tree):
    """Off, the deploy renders and says what it did before the mode existed, also with the
    entry's Secret references kept in airgap.env, each named as without effect: no Secret of the entry
    is asked for a key. Only the group statement's reuse check looks at the values of every Secret a key names."""
    kept = {"TOOL_RESEARCH_PIPE_SECRET": "tools-pipe", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit",
            "TOOL_RESEARCH_AUDIT_SECRET_KEY": "tag-key"}
    idle = "".join(f"==> Notice: {key} has no effect on the service: TOOL_RESEARCH_ENABLED is off\n" for key in kept)
    shown = []
    for r in (_zos_deploy(tree), _zos_deploy(tree, TOOL_RESEARCH_ENABLED="false"), _zos_deploy(tree, **kept)):
        assert r.returncode == 0, r.stderr
        assert "ool research" not in r.stdout + r.stderr
        rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
        values = (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
        assert "TOOL_RESEARCH" not in rendered and "toolResearch" not in values
        reads = re.findall(r"get secret tools-(?:pipe|audit) -o (\S+ \S+)", _helm_log(tree).replace("\n", " "))
        assert set(reads) <= {"go-template={{range .data}}{{.}}{{\"\\n\"}}{{end}}"}, reads
        shown.append((r.stdout, r.stderr, rendered, values))
    assert shown[2][0].count(idle) == 1
    assert shown[0] == shown[1] == (shown[2][0].replace(idle, ""), *shown[2][1:])


def test_tool_research_deploy_sets_both_pods_and_the_next_deploy_takes_it_off(tree):
    """One selection sets the agent's mode and tool list and the docs Pipe's entry switch;
    the next ordinary deploy without it renders neither."""
    off = _zos_deploy(tree)
    assert off.returncode == 0, off.stderr
    logged = len(_helm_log(tree))
    r = _zos_deploy(tree, **_TOOLS_ON)
    assert r.returncode == 0, r.stderr
    (summary,) = [line for line in r.stdout.splitlines() if "Tool research" in line]
    assert summary.startswith("==> Tool research on (TOOL_RESEARCH_ENABLED=true), tools dataset_read; ")
    # With the read listed the deploy says what the reads-on deploy says, plus that one line.
    assert (r.stdout.replace(summary + "\n", ""), r.stderr) == (off.stdout, off.stderr)
    agent = _deployment_env(tree, "rag-agent", "agent")
    assert (agent["TOOL_RESEARCH_ENABLED"], agent["TOOL_RESEARCH_TOOLS"]) == ("true", "dataset_read")
    assert _deployment_env(tree, "rag-openwebui", "openwebui")["RAG_TOOL_RESEARCH"] == "true"
    values = yaml.safe_load((tree[0] / "dist" / "rosetta-release-values.yaml").read_text())
    assert values["toolResearch"] == {
        "enabled": True, "tools": ["dataset_read"], "pipeSecret": {"secretName": "tools-pipe"}}
    # The entry's own Secret: key and shape read before the release; both pods reference it,
    # beside the read's own, and the audit-tag key stays the read's.
    flat = _helm_log(tree)[logged:].replace("\n", " ")
    assert 'get secret tools-pipe -o go-template={{if index .data "pipe-secret"}}' in flat
    assert "get secret tools-pipe -o jsonpath={.data['pipe-secret']}" in flat
    assert flat.index("get secret tools-pipe -o jsonpath") < flat.index("upgrade")
    agent_refs = _deployment_secret_refs(tree, "rag-agent", "agent")
    owui_refs = _deployment_secret_refs(tree, "rag-openwebui", "openwebui")
    assert agent_refs["TOOL_RESEARCH_ENTRY_SECRET"] == owui_refs["RAG_TOOL_RESEARCH_ENTRY_SECRET"] == _TOOLS_PIPE_REF
    assert agent_refs["ZOWE_MCP_PIPE_SECRET"] == owui_refs["RAG_ZOS_PIPE_SECRET"] == {
        "secretKeyRef": {"name": "zos-pipe", "key": "pipe-secret"}}
    assert owui_refs["RAG_ZOS_AUDIT_KEY"] == {"secretKeyRef": {"name": "zos-audit", "key": "audit-key"}}
    assert "RAG_TOOL_RESEARCH_AUDIT_KEY" not in owui_refs
    _assert_token_never_shown(tree, r)
    assert TOOLS_ENTRY_SECRET not in r.stdout + r.stderr + _helm_log(tree)
    off = _zos_deploy(tree)
    assert off.returncode == 0, off.stderr
    assert "TOOL_RESEARCH" not in (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "ool research" not in off.stdout


@pytest.mark.parametrize(("env", "message"), [
    # The selection's refusals are the mapper's table (test_map_values.py): one row links deploy to
    # it, and the switch value is the shell's own check.
    ({"TOOL_RESEARCH_PIPE_SECRET": "zos-pipe"},
     ("TOOL_RESEARCH_PIPE_SECRET must differ from ZOS_READ_SECRET, ZOS_BRIDGE_TOKEN_SECRET, ZOS_READ_PIPE_SECRET, "
      "ZOS_READ_AUDIT_SECRET and TOOL_RESEARCH_AUDIT_SECRET")),
    ({"TOOL_RESEARCH_ENABLED": "maybe"}, "TOOL_RESEARCH_ENABLED must be true/false"),
])
def test_invalid_tool_research_selection_fails_before_any_mutation(tree, env, message):
    r = _zos_deploy(tree, **{**_TOOLS_ON, **env})
    assert r.returncode != 0
    assert message in r.stderr
    assert "zq_write" not in r.stderr
    _assert_refused_before_the_first_write(tree, r)
    # The next ordinary deploy after the refusal is accepted.
    r = _zos_deploy(tree, **_TOOLS_ON)
    assert r.returncode == 0, r.stderr
    assert "upgrade" in _helm_log(tree)


# read_file and read_job_log (ADR-0017 D4): the agent's own bearer at the GitLab gateway.
TOOLS_GITLAB_AGENT = "Ga7_-" * 8
GITLAB_TOKEN = "glpat-Gt4_" * 4


def _gitlab_tools_deploy(tree, **env):
    """The GitLab gateway in bearer mode with both GitLab tools listed beside the manuals search,
    z/OS reads off, the agent's own gateway bearer in Secret tools-gitlab."""
    return _gitlab_deploy(tree, **{
        **_TOOLS_ON, "TOOL_RESEARCH_TOOLS": "manuals_search,read_file,read_job_log",
        "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit", "TOOL_RESEARCH_GITLAB_SECRET": "tools-gitlab",
        "FAKE_ENTRY_SECRET_B64": b64(TOOLS_ENTRY_SECRET), "FAKE_AGENT_SECRET_B64": b64(TOOLS_GITLAB_AGENT),
        "FAKE_GITLAB_TOKEN_B64": b64(GITLAB_TOKEN), **env})


def test_the_gitlab_tools_deploy_checks_the_agents_secret_and_pass_it_by_reference(tree):
    """The agent's GitLab gateway Secret is read before the release, and the agent is given it
    by Secret reference only: no value is rendered, logged or printed."""
    r = _gitlab_tools_deploy(tree)
    assert r.returncode == 0, r.stderr
    flat = _helm_log(tree).replace("\n", " ")
    upgrade = flat.index("upgrade")
    assert flat.index('get secret tools-gitlab -o go-template={{if index .data "agent-secret"}}') < upgrade
    assert flat.index("get secret tools-gitlab -o jsonpath={.data['agent-secret']}") < upgrade
    agent_refs = _deployment_secret_refs(tree, "rag-agent", "agent")
    assert agent_refs["TOOL_RESEARCH_GITLAB_SECRET"] == {"secretKeyRef": {"name": "tools-gitlab", "key": "agent-secret"}}
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    for value in (TOOLS_GITLAB_AGENT, GITLAB_TOKEN, b64(TOOLS_GITLAB_AGENT)):
        assert value not in rendered + r.stdout + r.stderr + _helm_log(tree), value


def test_gateways_only_the_agent_calls_need_no_own_litellm_key(tree):
    """TEAM_MODEL_EGRESS_CIDRS empty, with a tool of each gateway listed, turns the Team models off:
    the deploy says so, does not ask for Open WebUI's own LiteLLM key, and gives that pod no tool
    server."""
    r = _gitlab_tools_deploy(
        tree, splunk=True, TEAM_MODEL_EGRESS_CIDRS="", MISSING_KEY="openwebui-llm-api-key",
        TOOL_RESEARCH_TOOLS="splunk_search,read_file", TOOL_RESEARCH_SPLUNK_SECRET="tools-splunk",
        TOOL_RESEARCH_SPLUNK_SMF30=("index=main,sourcetype=st:a,retention_days=30,job=F2,step=F2,procstep=F2,"
                                    "program=F2,completion=F2,abend=F2,subtype=F2"),
        TOOL_RESEARCH_SPLUNK_PACED_CHECK="true", TOOL_RESEARCH_DEADLINE_S="500", ROUTE_TIMEOUT_S="600")
    assert r.returncode == 0, r.stderr
    for source in ("SPLUNK", "GITLAB"):
        assert (f"permitted to the groups in {source}_TOOL_GROUPS; Team model off (TEAM_MODEL_EGRESS_CIDRS empty): "
                "only the agent calls the gateway; ") in r.stdout, source
    assert "each tool set has its own Team model" not in r.stdout
    assert "openwebui-llm-api-key" not in _helm_log(tree)
    assert "TOOL_SERVER_CONNECTIONS" not in _deployment_env(tree, "rag-openwebui", "openwebui")


@pytest.mark.parametrize(("env", "message"), [
    ({"MISSING_KEY": "agent-secret"}, "required Secret key is missing or empty: agent-secret"),
    ({"FAKE_AGENT_SECRET_B64": b64("short-agent-7731")},
     ("E_TOOL_RESEARCH_GITLAB_SECRET: Secret tools-gitlab key agent-secret must be at least 32 characters, each "
      "A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown")),
    ({"FAKE_AGENT_SECRET_B64": b64(SPLUNK_BEARER)}, ("E_TOOL_RESEARCH_GITLAB_SECRET_REUSED: Secret tools-gitlab key "
                                                     "agent-secret holds the value of Secret gitlab-gw key bearer-secret")),
    ({"FAKE_AGENT_SECRET_B64": b64(GITLAB_TOKEN)}, ("E_TOOL_RESEARCH_GITLAB_SECRET_REUSED: Secret tools-gitlab key "
                                                    "agent-secret holds the value of Secret gitlab-gw key gitlab-token")),
])
def test_a_bad_gitlab_tools_secret_refuses_before_any_release(tree, env, message):
    r = _gitlab_tools_deploy(tree, **env)
    assert r.returncode != 0
    assert message in r.stderr
    assert "upgrade" not in _helm_log(tree)
    for value in (TOOLS_GITLAB_AGENT, GITLAB_TOKEN, SPLUNK_BEARER, "short-agent-7731"):
        assert value not in r.stdout + r.stderr, value
    # The next ordinary deploy after the refusal is accepted.
    r = _gitlab_tools_deploy(tree)
    assert r.returncode == 0, r.stderr
    assert "upgrade" in _helm_log(tree)


@pytest.mark.parametrize("raw", [
    "zq_write", "dataset_read,zq_write", "manuals_search,ZqSecretShaped0123456789abcdefABCDEF", "zq write; $(id)",
])
def test_a_refused_tool_research_selection_is_printed_nowhere(tree, raw):
    """The refusal says tool names are not shown. A value the mapper refuses, which may be a
    pasted secret, appears in no output of the deploy: the summary line that shows the tool
    list is printed only for a selection the mapper accepted."""
    r = _zos_deploy(tree, **{**_TOOLS_ON, "TOOL_RESEARCH_TOOLS": raw})
    assert r.returncode != 0
    assert "tool names are not shown" in r.stderr
    shown = r.stdout + r.stderr + _helm_log(tree)
    for part in ("zq_write", "ZqSecretShaped0123456789abcdefABCDEF", "zq write", "$(id)", raw):
        assert part not in shown, part
    assert "Tool research" not in r.stdout
    assert "upgrade" not in _helm_log(tree)
    # An accepted selection is still summarised, tool list included.
    r = _zos_deploy(tree, **_TOOLS_ON)
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("==> Tool research on (TOOL_RESEARCH_ENABLED=true), tools dataset_read; every answer "
                          "level may use a listed tool that its source registers, for the users its source permits") == 1


@pytest.mark.parametrize("env", [
    # The exact bound, through deploy; other deadlines and tool lists are the mapper's table.
    pytest.param({"REQUEST_DEADLINE_S": "252"}, id="env1"),
])
def test_a_request_deadline_the_agent_would_not_start_with_fails_before_any_mutation(tree, env):
    """ADR-0017 D2, D6: the agent refuses to start with the mode on unless its stage budget
    and its answer reserve fit strictly below the request deadline, whatever tools are listed.
    The deploy stops before the release, so no rollout waits for a pod that exits and no Open
    WebUI pod gets the entry switch while the serving agent refuses the mode."""
    r = _zos_deploy(tree, **{**_TOOLS_ON, **env})
    assert r.returncode != 0
    assert ("TOOL_RESEARCH_ENABLED=true needs REQUEST_DEADLINE_S above 252: the agent refuses to start unless "
            "its stage budget (20 s) plus its answer reserve (232 s) is strictly below the request deadline "
            "(ADR-0017 D2, D6), and REQUEST_DEADLINE_S stays below 300. Set REQUEST_DEADLINE_S, or set "
            "TOOL_RESEARCH_ENABLED=false") in r.stderr
    assert "upgrade" not in _helm_log(tree)
    assert not (tree[0] / "dist" / "rosetta-release-values.yaml").exists()
    _assert_token_never_shown(tree, r)
    # The next deploy inside the bound is accepted and both pods get the switch.
    r = _zos_deploy(tree, **_TOOLS_ON, REQUEST_DEADLINE_S="253")
    assert r.returncode == 0, r.stderr
    assert "upgrade" in _helm_log(tree)
    assert _deployment_env(tree, "rag-agent", "agent")["REQUEST_DEADLINE_S"] == "253"
    assert _deployment_env(tree, "rag-openwebui", "openwebui")["RAG_TOOL_RESEARCH"] == "true"


@pytest.mark.parametrize(("tools", "deadline"), [
    ("manuals_search", "299"),                # the upper deadline edge
    ("manuals_search,dataset_read", "253"),  # the lower edge, both tools, reversed order
])
def test_a_deploy_with_the_manuals_search_listed_gives_both_pods_the_switch(tree, tools, deadline):
    """The manuals search is switched on with the two keys, alone or beside the read, at the
    chart's request deadline or one the operator sets below the route timeout: the agent gets
    the list and the deadline it starts with, and the Open WebUI pod gets the entry switch."""
    r = _zos_deploy(tree, **{**_TOOLS_ON, "TOOL_RESEARCH_TOOLS": tools, "REQUEST_DEADLINE_S": deadline})
    assert r.returncode == 0, r.stderr
    assert "upgrade" in _helm_log(tree)
    assert r.stdout.count(f"==> Tool research on (TOOL_RESEARCH_ENABLED=true), tools {tools}; every answer "
                          "level may use a listed tool that its source registers, for the users its source permits") == 1
    agent = _deployment_env(tree, "rag-agent", "agent")
    assert (agent["TOOL_RESEARCH_ENABLED"], agent["TOOL_RESEARCH_TOOLS"]) == ("true", tools)
    assert agent["REQUEST_DEADLINE_S"] == deadline
    assert _deployment_env(tree, "rag-openwebui", "openwebui")["RAG_TOOL_RESEARCH"] == "true"


def test_the_manuals_search_alone_deploys_with_zos_reads_off_and_the_next_deploy_takes_it_off(tree):
    """ADR-0017 D4: the manuals search needs nothing of the z/OS read. With no z/OS key set the
    deploy reads the entry's two Secrets before the release and no other, renders no bridge and
    no z/OS variable, and gives both pods the entry's secret and the Pipe the entry's own
    audit-tag key. The next ordinary deploy without the selection renders none of it."""
    r = _tools_alone_deploy(tree)
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("==> Tool research on (TOOL_RESEARCH_ENABLED=true), tools manuals_search; ") == 1
    flat = _helm_log(tree).replace("\n", " ")
    assert 'get secret tools-pipe -o go-template={{if index .data "pipe-secret"}}' in flat
    assert 'get secret tools-audit -o go-template={{if index .data "audit-key"}}' in flat
    assert flat.index("get secret tools-pipe -o jsonpath={.data['pipe-secret']}") < flat.index("upgrade")
    assert "zos-" not in flat and "bridge-token" not in flat and "ftp-user" not in flat
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "rag-mcp-ftp" not in rendered and "ZOWE_MCP" not in rendered
    values = yaml.safe_load((tree[0] / "dist" / "rosetta-release-values.yaml").read_text())
    assert "zosRead" not in values and values["toolResearch"] == {
        "enabled": True, "tools": ["manuals_search"], "pipeSecret": {"secretName": "tools-pipe"},
        "auditKey": {"secretName": "tools-audit", "key": "audit-key"}}
    agent = _deployment_env(tree, "rag-agent", "agent")
    assert (agent["TOOL_RESEARCH_ENABLED"], agent["TOOL_RESEARCH_TOOLS"]) == ("true", "manuals_search")
    assert _deployment_secret_refs(tree, "rag-agent", "agent")["TOOL_RESEARCH_ENTRY_SECRET"] == _TOOLS_PIPE_REF
    owui = _deployment_env(tree, "rag-openwebui", "openwebui")
    assert owui["RAG_TOOL_RESEARCH"] == "true" and not [name for name in owui if name.startswith("RAG_ZOS")]
    refs = _deployment_secret_refs(tree, "rag-openwebui", "openwebui")
    assert refs["RAG_TOOL_RESEARCH_ENTRY_SECRET"] == _TOOLS_PIPE_REF
    assert refs["RAG_TOOL_RESEARCH_AUDIT_KEY"] == {"secretKeyRef": {"name": "tools-audit", "key": "audit-key"}}
    assert TOOLS_ENTRY_SECRET not in r.stdout + r.stderr + _helm_log(tree)
    off = _owui_deploy(tree)
    assert off.returncode == 0, off.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "TOOL_RESEARCH" not in rendered and "ool research" not in off.stdout


@pytest.mark.parametrize(("env", "message"), [
    ({"MISSING_KEY": "pipe-secret"}, "required Secret key is missing or empty: pipe-secret"),
    ({"MISSING_KEY": "audit-key"}, "required Secret key is missing or empty: audit-key"),
    ({"FAKE_ENTRY_SECRET_B64": b64("short-entry-7731")},
     ("E_TOOL_RESEARCH_PIPE_SECRET: Secret tools-pipe key pipe-secret must be at least 32 characters, each A-Z, "
      "a-z, 0-9, '_' or '-' (no newline); the value is not shown")),
    ({"FAKE_ENTRY_SECRET_B64": b64(TOOLS_ENTRY_SECRET + "\n")}, "E_TOOL_RESEARCH_PIPE_SECRET: "),
    ({"FAKE_ENTRY_SECRET_B64": b64(TOOLS_ENTRY_SECRET + " x")}, "E_TOOL_RESEARCH_PIPE_SECRET: "),
    ({"FAKE_ENTRY_SECRET_B64": ""}, "E_TOOL_RESEARCH_PIPE_SECRET: "),
])
def test_an_unusable_entry_secret_refuses_before_any_mutation_without_showing_it(tree, env, message):
    """With z/OS reads off: the entry's Secret is checked like the read's Pipe secret. The next
    deploy with the Secret in place runs."""
    r = _tools_alone_deploy(tree, **env)
    assert r.returncode != 0
    assert message in r.stderr
    assert "upgrade" not in _helm_log(tree)
    shown = r.stdout + r.stderr + _helm_log(tree)
    assert TOOLS_ENTRY_SECRET not in shown and "short-entry-7731" not in shown
    r = _tools_alone_deploy(tree)
    assert r.returncode == 0, r.stderr
    assert "upgrade" in _helm_log(tree)


def test_one_value_in_both_pipe_secrets_refuses_before_any_mutation(tree):
    """The entry's secret is never the z/OS read's: one value in both Secrets stops the deploy
    before the release, and neither is shown."""
    r = _zos_deploy(tree, **_TOOLS_ON, FAKE_ENTRY_SECRET_B64=b64(ZOS_PIPE_SECRET))
    assert r.returncode != 0
    assert ("E_TOOL_RESEARCH_PIPE_SECRET_REUSED: Secret tools-pipe key pipe-secret holds the value of Secret "
            "zos-pipe key pipe-secret: the tool-research entry has a secret of its own, rotated apart from the "
            "z/OS read's (ADR-0017 D4); neither value is shown") in r.stderr
    assert "upgrade" not in _helm_log(tree)
    _assert_token_never_shown(tree, r)


def test_one_value_in_both_pipe_secrets_refuses_with_zos_reads_off_then_on(tree):
    """The two secrets travel in one header, so they are compared whenever both Secrets are
    named: with z/OS reads off one value in both stops the deploy before the release; two
    values deploy; and the deploy that switches reads on with one value is refused then."""
    reused = "E_TOOL_RESEARCH_PIPE_SECRET_REUSED: Secret tools-pipe key pipe-secret holds the value of Secret zos-pipe"
    r = _tools_alone_deploy(tree, ZOS_READ_PIPE_SECRET="zos-pipe", FAKE_PIPE_SECRET_B64=b64(TOOLS_ENTRY_SECRET))
    assert r.returncode != 0
    assert reused in r.stderr
    assert "upgrade" not in _helm_log(tree)
    assert TOOLS_ENTRY_SECRET not in r.stdout + r.stderr + _helm_log(tree)
    # The read's Secret not named while reads are off: nothing to compare, the deploy runs.
    r = _tools_alone_deploy(tree, FAKE_PIPE_SECRET_B64=b64(TOOLS_ENTRY_SECRET))
    assert r.returncode == 0, r.stderr
    upgrades = _helm_log(tree).count("upgrade")
    assert upgrades
    # Reads switched on with the entry's value in the read's Secret: refused, nothing released.
    r = _zos_deploy(tree, **_TOOLS_ON, FAKE_PIPE_SECRET_B64=b64(TOOLS_ENTRY_SECRET))
    assert r.returncode != 0
    assert reused in r.stderr
    assert _helm_log(tree).count("upgrade") == upgrades
    assert TOOLS_ENTRY_SECRET not in r.stdout + r.stderr + _helm_log(tree)
    # Two values with reads off and the read's Secret named: deploys.
    r = _tools_alone_deploy(tree, ZOS_READ_PIPE_SECRET="zos-pipe", FAKE_PIPE_SECRET_B64=b64(ZOS_PIPE_SECRET))
    assert r.returncode == 0, r.stderr
    assert _helm_log(tree).count("upgrade") > upgrades


def _two_site_tunables() -> tuple[dict[str, str], list[str], object]:
    """(an operational and a measured tunable set away from their defaults, the block the
    scripts print for them, the operational entry), from the registry."""
    from scripts.airgap import tunables

    chosen = {}
    for klass in tunables.CLASSES:
        entry = next(item for item in tunables.TUNABLES if item.klass == klass and item.kind == "int")
        chosen[entry.name] = str(entry.minimum if entry.default != entry.minimum else entry.maximum)
    block = tunables.describe(chosen)
    assert len(block) == 2
    return chosen, block, next(tunables.BY_NAME[name] for name in chosen)


def test_deploy_names_the_site_tunables_that_are_set_and_says_nothing_when_none_is(tree):
    """One block from the registry (scripts/airgap/tunables.py), printed only after the
    mapper has accepted every value: the set keys, then the measured ones away from their
    default. A refused value stops before any change and is printed nowhere."""
    from scripts.airgap.operator_keys import keys_without_effect

    chosen, block, entry = _two_site_tunables()
    bad = _run(tree, *{**chosen, entry.name: "zz-supplied-zz"}.items())
    assert bad.returncode != 0 and f"FAIL: {entry.message()}\n" in bad.stderr
    assert "zz-supplied-zz" not in bad.stdout + bad.stderr and "ite tunables" not in bad.stdout
    assert "upgrade" not in _helm_log(tree)
    plain = _run(tree)
    assert plain.returncode == 0, plain.stderr
    assert "tunables" not in (plain.stdout + plain.stderr).lower() and " has no effect " not in plain.stdout
    assert "tunables" not in (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
    # The keys that are set and change nothing follow, as airgap:config check names them; none stops the deploy.
    r = _run(tree, *chosen.items(), ("RERANK_MODEL", "m"))
    assert r.returncode == 0, r.stderr
    idle = keys_without_effect({**chosen, "RERANK_MODEL": "m"})
    assert "RERANK_MODEL has no effect on the service: RERANK_ENABLED is off" in idle
    shown = "".join([*(f"==> {line}\n" for line in block), *(f"==> Notice: {line}\n" for line in idle)])
    assert r.stdout.count(shown) == 1 and r.stdout.replace(shown, "") == plain.stdout
    agent = rendered_env((tree[0] / "dist" / "agent-rendered.yaml").read_text(), "agent")
    assert {name: agent[name] for name in chosen} == chosen
    # The next ordinary deploy without the keys renders none of them.
    off = _run(tree)
    assert off.returncode == 0 and off.stdout == plain.stdout
    assert not set(chosen) & set(rendered_env((tree[0] / "dist" / "agent-rendered.yaml").read_text(), "agent"))


def test_a_research_stage_budget_the_agent_would_not_start_with_fails_before_any_mutation(tree):
    """ADR-0013 D4: with research mode on the agent refuses to start unless its stage budget
    plus the timeouts of one search is strictly below the request deadline. The deploy stops
    before the release, so no rollout waits for a pod that exits; the next deploy inside the
    bound is accepted and the pod gets the three values."""
    keys = {"RESEARCH_MODE_ENABLED": "true", "RESEARCH_STAGE_BUDGET_S": "120"}
    r = _run(tree, *keys.items(), ("REQUEST_DEADLINE_S", "210"))
    assert r.returncode != 0
    assert ("FAIL: RESEARCH_MODE_ENABLED=true needs REQUEST_DEADLINE_S above 210: the agent refuses to start unless "
            "its research stage budget (120 s) plus the timeouts of one search (90 s) is strictly below the request "
            "deadline (ADR-0013 D4), and REQUEST_DEADLINE_S stays below 300. Set REQUEST_DEADLINE_S, or set "
            "RESEARCH_MODE_ENABLED=false\n") in r.stderr
    assert "upgrade" not in _helm_log(tree)
    assert not (tree[0] / "dist" / "rosetta-release-values.yaml").exists()
    r = _run(tree, *keys.items(), ("REQUEST_DEADLINE_S", "211"))
    assert r.returncode == 0, r.stderr
    assert "upgrade" in _helm_log(tree)
    agent = rendered_env((tree[0] / "dist" / "agent-rendered.yaml").read_text(), "agent")
    assert {name: agent[name] for name in (*keys, "REQUEST_DEADLINE_S")} == {**keys, "REQUEST_DEADLINE_S": "211"}



# ------------------------------------------- retired console Route (ADR-0018)


@pytest.mark.parametrize("source", ["file", "environment"])
@pytest.mark.parametrize("value", ["true", "false"])
def test_retired_agent_route_key_refuses_deploy_before_any_delete_or_apply(tree, value, source):
    """A site that still sets the key (the old example set false) is stopped before any
    client call, so a live Route, its Secrets and the release stay untouched."""
    from tests.helpers_airgap import retired_keys_listed

    env_file = tree[0] / "site.env"
    env_file.write_text(f"AGENT_ROUTE={value}\n")
    selected = (("AIRGAP_ENV", str(env_file)),) if source == "file" else (("AGENT_ROUTE", value),)
    r = _run(tree, ("ROUTES_FILE", _route_list(tree, _route())), ("COOKIE_PRESENT", "1"), *selected)
    assert r.returncode != 0
    assert retired_keys_listed(r.stderr) == ["AGENT_ROUTE"], r.stderr
    assert ": remove it" in r.stderr
    assert _helm_log(tree) == ""  # no get, delete, apply or upgrade


def test_next_deploy_without_the_key_removes_an_owned_route_before_the_release(tree):
    r = _run(tree, ("ROUTES_FILE", _route_list(tree, _route())))
    assert r.returncode == 0, r.stderr
    log = _helm_log(tree)
    assert log.index("delete\nroute.route.openshift.io/rag-agent") < log.index("upgrade")
    assert "Route rag-agent verified" not in r.stdout


def test_first_upgrade_keeps_the_mounted_cookie_secret_and_names_its_delete_after_rollout(tree):
    """The running Route-on release still mounts it, and a rollback needs it: deploy never
    deletes it and prints the one command once the release is out."""
    r = _run(tree, ("COOKIE_PRESENT", "1"), ("LIVE_AGENT_SECRETS", "rag-agent-tls rag-agent-oauth-cookie"))
    assert r.returncode == 0, r.stderr
    assert "delete\nsecret\nrag-agent-oauth-cookie" not in _helm_log(tree)
    assert "delete secret rag-agent-oauth-cookie" in r.stdout
    # Only a successful rollout names it: a failed one leaves the old release's Secret alone.
    tree[1].write_text("")
    failed = _run(tree, ("COOKIE_PRESENT", "1"), ("LIVE_AGENT_SECRETS", "rag-agent-tls rag-agent-oauth-cookie"),
                  ("ROLLOUT_FAIL", "1"))
    assert failed.returncode != 0
    assert "rag-agent-oauth-cookie" not in failed.stdout
    assert "rag-agent-oauth-cookie" not in _helm_log(tree).replace("get\nsecret\nrag-agent-oauth-cookie", "")


def test_unused_cookie_secret_refuses_the_next_deploy_before_any_change(tree):
    r = _run(tree, ("COOKIE_PRESENT", "1"), ("LIVE_AGENT_SECRETS", "rag-agent-tls"))
    assert r.returncode != 0
    assert "delete secret rag-agent-oauth-cookie" in r.stderr
    assert _mutations(tree) == []
    # Next ordinary run once the operator deleted it.
    tree[1].write_text("")
    again = _run(tree, ("LIVE_AGENT_SECRETS", "rag-agent-tls"))
    assert again.returncode == 0, again.stderr


def test_a_retry_after_a_failed_first_rollout_keeps_the_cookie_secret_the_old_pods_mount(tree):
    """The failed upgrade already replaced the Deployment spec, but the previous release's
    pods still run with the Secret and a rollback needs it: the retry is not refused."""
    retry = _run(tree, ("COOKIE_PRESENT", "1"), ("LIVE_AGENT_SECRETS", "rag-agent-tls"),
                 ("LIVE_POD_SECRETS", "rag-agent-tls rag-agent-oauth-cookie"))
    assert retry.returncode == 0, retry.stderr
    assert "delete secret rag-agent-oauth-cookie" in retry.stdout
    assert "delete\nsecret\nrag-agent-oauth-cookie" not in _helm_log(tree)
    # Once no pod mounts it, the next run refuses until the operator deletes it.
    tree[1].write_text("")
    after = _run(tree, ("COOKIE_PRESENT", "1"), ("LIVE_AGENT_SECRETS", "rag-agent-tls"), ("LIVE_POD_SECRETS", "rag-agent-tls"))
    assert after.returncode != 0
    assert "delete secret rag-agent-oauth-cookie" in after.stderr
    assert _mutations(tree) == []


def test_unreadable_cookie_secret_refuses_before_any_change(tree):
    r = _run(tree, ("COOKIE_READ_FAIL", "1"))
    assert r.returncode != 0
    assert "rag-agent-oauth-cookie" in r.stderr and "secrets is forbidden" not in r.stderr
    assert _mutations(tree) == []


def test_service_ca_serving_secret_is_deleted_after_the_release(tree):
    r = _run(tree, ("TLS_SECRET", "rag-agent-tls/rag-agent"))
    assert r.returncode == 0, r.stderr
    log = _helm_log(tree)
    delete = log.index("delete\nsecret\nrag-agent-tls")
    assert delete > log.index("upgrade") and delete > log.rindex("rollout")
    # Next ordinary run: nothing left to delete.
    tree[1].write_text("")
    again = _run(tree)
    assert again.returncode == 0, again.stderr
    assert "rag-agent-tls" not in _helm_log(tree).replace("get\nsecret\nrag-agent-tls", "")


def test_serving_secret_not_issued_for_the_agent_is_left_in_place(tree):
    r = _run(tree, ("TLS_SECRET", "rag-agent-tls/"))
    assert r.returncode == 0, r.stderr
    assert "delete\nsecret\nrag-agent-tls" not in _helm_log(tree)
    assert "rag-agent-tls" in r.stdout


def test_serving_secret_that_cannot_be_deleted_fails_with_the_command(tree):
    r = _run(tree, ("TLS_SECRET", "rag-agent-tls/rag-agent"), ("TLS_DELETE_FAIL", "1"))
    assert r.returncode != 0
    assert "delete secret rag-agent-tls" in r.stderr


def test_serving_secret_still_requested_by_the_service_is_not_deleted(tree):
    r = _run(tree, ("TLS_SECRET", "rag-agent-tls/rag-agent"), ("LIVE_SERVING_CERT", "rag-agent-tls"))
    assert r.returncode != 0
    assert "delete\nsecret\nrag-agent-tls" not in _helm_log(tree)
    assert "still requests" in r.stderr
