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
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
import yaml
from scripts.airgap import (
    check_app_ownership,
    check_qdrant_render,
    check_route_exposure,
    quota_room,
)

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
    copy_repo_files,
    gap_release_anchor,
    gap_release_key,
    install_rendering_helm,
    installed_workspace,
    make_bin_tree,
    operator_lane_tool_env,
    record_gap_promotion,
    release_anchor,
    release_identity,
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
    # Nor does a workload become ready with a pod in back-off, or while the verdict below stands.
    for word; do case "$word" in deploy/*|statefulset/*)
      [ ! -s "${{VERDICTS:-}}/${{word#*/}}" ] || {{ echo 'error: exceeded its progress deadline' >&2; exit 1; }}
      ! grep -qs '"holds up": "'"${{word#*/}}"'"' "$PODS_FILE" || exit 1 ;; esac; done
    [ "${{ROLLOUT_FAIL:-}}" != 1 ] || exit 1
    case "$*" in *"${{ROLLOUT_FAIL_TARGET:-@none@}}"*) exit 1 ;; esac ;;
  *'"Progressing"'*)
    # Kubernetes' verdict on the deploy before this one. It stands for one read for each line of VERDICTS/<workload>.
    for word; do case "$word" in deploy/*) f="${{VERDICTS:-}}/${{word#*/}}"
      if [ -s "$f" ]; then sed -n 1p "$f"; sed -i 1d "$f"; fi ;; esac; done ;;
  *'delete --raw '*'/namespaces/ns/pods/'*)
    # As the API server: the pod goes only as the caller read it. "then" is what it turned into meanwhile.
    exec python3 -I -c '
import json, sys
path, uri, options = sys.argv[1:]
pods = json.load(open(path))
pod = next(one for one in pods["items"] if one["kind"] == "Pod" and one["metadata"]["name"] == uri.rpartition("/")[2])
if "then" in pod:
    pod["status"] = pod.pop("then")
    pod["metadata"]["resourceVersion"] = "8"
refused = json.load(open(options))["preconditions"]["resourceVersion"] != pod["metadata"]["resourceVersion"]
if not refused:
    pods["items"].remove(pod)
json.dump(pods, open(path, "w"))
sys.exit(refused)' "$PODS_FILE" "$3" "$5" ;;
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
  *'get secret owui-secrets '*'range .data'*) printf '%s\\n' "${{OWUI_DATA_B64:-}}" ;;
  *'get secret splunk-gw '*'range .data'*)
    printf '%s\\n' "${{FAKE_SPLUNK_TOKEN_B64:-}}" ;;
  *'get secret gitlab-gw '*'range .data'*)
    printf '%s\\n' "${{FAKE_GITLAB_TOKEN_B64:-}}" ;;
  *'get secret '*"jsonpath={{.data['agent-secret']}}"*)
    printf '%s' "${{FAKE_AGENT_SECRET_B64:-}}" ;;
  *'get secret '*"jsonpath={{.data['gitlab-token']}}"*)
    printf '%s' "${{FAKE_GITLAB_TOKEN_B64:-}}" ;;
  *'get secret '*"jsonpath={{.data['ftp-user']}} {{.data['ftp-password']}} "*) printf 'dQ== cA== ' ;;
  *'get secret '*"jsonpath={{.data['goals-token']}}"*)
    printf '%s' "${{FAKE_GOALS_TOKEN_B64:-}}" ;;
  *'get secret '*"jsonpath={{.data['ftp-user']}}"*) printf 'dQ== cGFzcw== ' ;;
  *'get secret '*"jsonpath={{.data['bridge-token']}}"* | *'get secret '*"jsonpath={{.data['decompiler-token']}}"*)
    printf '%s' "${{FAKE_BRIDGE_TOKEN_B64:-}}" ;;
  *'get secret tools-pipe '*"jsonpath={{.data['pipe-secret']}}"*)
    printf '%s' "${{FAKE_ENTRY_SECRET_B64:-}}" ;;
  *'get secret '*"jsonpath={{.data['pipe-secret']}}"*)
    printf '%s' "${{FAKE_PIPE_SECRET_B64:-}}" ;;
  *'get pods -l app=rag-openwebui '*'deletionGracePeriodSeconds'*)
    printf '%s\\n' "${{OWUI_OLD_POD_S:-}}" ;;
  *'exec deploy/rag-openwebui '*' /app/backend/data/webui.db')
    while [ "$1" != "--" ]; do shift; done
    exec python3 -I -c "$5" "${{OWUI_DB:-/nonexistent}}" ;;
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
    code=$4; shift 5
    exec python3 -I -c "$code" "$dir" "$@" ;;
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

  *'get deployments,statefulsets,replicasets,pods '*'-o json'*)
    [ ! -e "${{PODS_FILE:-}}" ] || cat "$PODS_FILE" ;;
  # A z/OS bridge that stopped its logons, and the time its Secret was written.
  *'get pods -l app=rag-mcp-ftp '*) [ -z "${{ZOS_PODS_FILE:-}}" ] || cat "$ZOS_PODS_FILE" ;;
  *' exec pod/rag-mcp-ftp-'*) echo True ;;
  *' --show-managed-fields '*) echo 2026-12-24T09:00:00Z ;;
  *' apply -f -') cat > "${{APPLIED:-/dev/null}}" ;;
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


def _deploy_tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "deploy.sh", "dashboard.sh", "map_values.py", "logon_stops.py"])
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


@pytest.fixture
def tree(tmp_path):
    return _deploy_tree(tmp_path)


def _env(tree, *extra_env):
    env = {
        "PATH": system_path(tree[0] / 'bin'),
        "HELM_LOG": str(tree[0] / "helm-args.log"),
        "IMAGE_SHA": IMAGE_SHA,
        "INTERNAL_REGISTRY": "reg.internal",
        "NAMESPACE": "ns",
        "STORAGE_CLASS": "standard",
        "EMBED_MODEL": "embed",
        "DENSE_DIM": "64",
        "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "OPENWEBUI_ENABLED": "false",  # default-on (ADR-0008): fixtures opt out explicitly
        "SKOPEO_REGISTRY": str(tree[0] / "registry"),
        "PODS_FILE": str(tree[0] / "pods.json"),
        # The release trust anchor of write_signed_manifest's key.
        "SNEAKERNET_TRUSTED_PUB": str(release_anchor()),
    }
    for k, v in extra_env:
        env[k] = v
    return connected_checkout(env, {k for k, _ in extra_env})


def _run(tree, *extra_env, script="deploy.sh"):
    return run_sh(tree[0] / "scripts" / "airgap" / script, _env(tree, *extra_env), tree[0])


def _part(tree, part, *extra_env):
    """The shell lines `part` after the files that deploy.sh sources, in _run's environment: what one function of
    the preflight decides, for the inputs that differ only there. Another test shows that deploy.sh asks it, and when."""
    scripts = tree[0] / "scripts" / "airgap"
    sources = [line for line in (scripts / "deploy.sh").read_text().splitlines() if line.startswith(". ")]
    (scripts / "part.sh").write_text("\n".join(["#!/bin/sh", *sources, part, ""]))
    return run_sh(scripts / "part.sh", _env(tree, *extra_env), tree[0])


def _rendered(tree, *extra_env, then=""):
    """The application release that a deploy with these settings would install, accepted by the mapper, rendered and checked, and
    nothing of the rest of a deploy. test_a_deploy_with_nothing_optional_on shows that deploy.sh installs what was rendered so."""
    return _part(tree, "resolve_deploy_inputs\nKC=kubectl\npreflight_cluster_inputs dist\npreflight_render dist\n" + then, *extra_env)


def _cluster_state(tree, *extra_env):
    """What the preflight asks the cluster after the render. The rows of _PARITY_CASES on a Secret's key, on ownership and on
    Routes show that validate and deploy ask it, and that a refusal stops the deploy before any change."""
    return _part(tree, "resolve_deploy_inputs\nresolve_qdrant_release_inputs\nKC=kubectl\nmkdir -p dist\npreflight_cluster_state dist",
                 *extra_env)


def _helm_log(tree):
    # A refusal before any client call leaves no log at all.
    return tree[1].read_text() if tree[1].exists() else ""


def test_a_deploy_with_nothing_optional_on(tree):
    """One deploy with _run's settings and nothing more: what each optional part leaves out, and what stays."""
    r = _run(tree)
    assert r.returncode == 0, r.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    values = (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
    pod = rendered_env(rendered, "agent")
    log = _helm_log(tree)
    # The release is installed from the values that the preflight rendered and judged (_rendered).
    assert ("upgrade\n--install\nmainframe-rag\ncharts/rosetta\n--namespace\nns\n-f\ndist/rosetta-release-values.yaml\n"
            "--take-ownership\n--server-side=false\n") in log
    assert log.index("statefulset/qdrant\n--timeout=600s") < log.index("deploy/rag-agent\n--timeout=300s")
    assert "no Qdrant release qdrant yet (fresh install)" in r.stdout
    assert "reg.internal/rosetta-agent" in rendered
    assert re.search(r"(?m)^\s*- name: EMBED_MODEL_REVISION$", rendered)
    assert pod["EMBED_MODEL_REVISION"] == "rev-1"
    assert_no_placeholders(rendered)
    assert "imagePullSecrets=null" in log
    assert "PLACEHOLDER" not in log
    block = _qdrant_block(rendered)
    assert re.search(r"(?m)^\s*key: read-only-api-key$", block)
    assert not re.search(r"(?m)^\s*key: api-key$", block)
    assert "not release-verified" in r.stdout
    assert pod["IMAGE_SHA"] == IMAGE_SHA
    assert pod["OTEL_DEPLOYMENT_ENVIRONMENT"] == ""
    assert "OTEL_SERVICE_NAME" not in rendered
    assert pod["RERANK_ENDPOINT_ORDER"] == "score_first"
    assert "QDRANT_API_KEY" in rendered
    assert "RERANK_MODEL" in rendered
    # Keyless gateways.
    for env_name in ("LLM_API_KEY", "EMBED_API_KEY", "RERANK_API_KEY"):
        assert env_name not in rendered
    assert "Gateway keys off" in r.stdout
    # Unset answer and chat settings give no variable, so the shipped defaults apply.
    assert not {*_CHAT_FOLLOWUP_SELECTED, "LLM_TOKEN_COUNT_SOURCE", "ANSWER_CODING_MODE_ENABLED",
                "ANSWER_SPL_MODE_ENABLED", "CHAT_IMAGES_ENABLED"} & set(pod)
    # Tracing is on, with the bundled OpenObserve and its dashboard.
    assert "Tracing off" not in r.stdout
    oo = (tree[0] / "dist" / "openobserve-rendered.yaml").read_text()
    assert "reg.internal/openobserve/openobserve:v1.2.0" in oo
    assert "namespace: ns" in oo
    assert_no_placeholders(oo)
    assert "deploy/openobserve" in log
    assert "\n==> OpenObserve dashboard: stub\n" in r.stdout
    # Metrics are off: no ServiceMonitor, and no collector to scrape /metrics or to wait for.
    assert not (tree[0] / "dist" / "servicemonitor-rendered.yaml").exists()
    assert pod["METRICS_ENABLED"] == "false"
    assert "Metrics off" in r.stdout
    assert "deploy/otelcol" not in log and "name: otelcol" not in rendered
    # The network policies are on, in the one rendered application manifest.
    assert "kind: NetworkPolicy" in rendered and "name: rag-agent-ingress" in rendered
    assert "==> NetworkPolicy rag-agent-ingress: agent HTTP 8080 only from this namespace" in r.stdout
    assert "name: rag-qdrant-ingress" in rendered
    assert "==> Qdrant NetworkPolicy rag-qdrant-ingress: Qdrant 6333 and 6334 only from" in r.stdout
    # The sizes of Qdrant stay with the values file of the release.
    assert not [arg for arg in _upgrade_args(tree) if arg.partition("=")[0] in QDRANT_SIZING_HELM_KEYS.values()]
    # Nothing of the front end, the feedback service, the gateways and the z/OS reads.
    assert "Open WebUI front end off" in r.stdout
    assert "rag-openwebui" not in rendered and "rag-openwebui" not in log
    assert "==> Feedback service off (FEEDBACK_ENABLED=false)" in r.stdout
    assert "rag-feedback" not in rendered + log + values and "FEEDBACK" not in rendered
    assert "==> Splunk gateway off (SPLUNK_GATEWAY_ENABLED=false)" in r.stdout
    assert "rag-splunk-gateway" not in rendered + log and "teamTools" not in values and "splunk" not in log
    assert "==> GitLab gateway off (GITLAB_GATEWAY_ENABLED=false)" in r.stdout
    assert "rag-gitlab-gateway" not in rendered and "gitlab" not in log
    assert "==> z/OS reads off (ZOS_READ_ENABLED=false)" in r.stdout
    # The claim of a feedback service that was on before survives; the test of every object shows that it is taken over.
    assert "rag-feedback" not in (tree[0] / "dist" / "app-disabled-cleanup.json").read_text()
    assert "delete" not in log.split()


def test_a_deploy_brings_each_setting_of_a_site_to_its_place(tree):
    """One deploy with settings that do not touch each other."""
    revision = 'release: #tag | a & b "quoted"\nsecond line'
    vals = _values(tree, "replicaCount: 1\n")
    research = {"RESEARCH_MODE_ENABLED": "true", "RESEARCH_STAGE_BUDGET_S": "120", "REQUEST_DEADLINE_S": "211"}
    sizing = {**QDRANT_SIZING, "QDRANT_DATA_SIZE": "1.5Gi"}
    r = _run(tree, ("INTERNAL_REGISTRY", "reg.internal:5000/team"), ("PULL_SECRET", "ghcr-pull"),
             ("STORAGE_CLASS", "gp3-csi"), ("SNAPSHOT_STORAGE_CLASS", "snap.class-1"), *sizing.items(),
             ("QDRANT_EXTRA_VALUES", vals), ("CI_REHEARSAL", "1"),
             ("EMBED_MODEL_REVISION", revision), ("EMBED_MODEL", "true"), ("GATEWAY_API_KEY_SECRET", "gateway-api-keys"),
             ("AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES", "mcp,tools-1"), ("METRICS_ENABLED", "true"),
             ("OPENOBSERVE_RETENTION_DAYS", "30"), *FEEDBACK_ENV, ("FEEDBACK_RETENTION_DAYS", "90"),
             ("FEEDBACK_STORAGE_SIZE", "20Gi"), ("SITE_EVAL_ENABLED", "true"), *research.items(),
             ("ROUTES_FILE", _route_list(tree, _route("docs", to="docs-site"))), ("TLS_SECRET", "rag-agent-tls/"))
    assert r.returncode == 0, r.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    values = (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
    pod = rendered_env(rendered, "agent")
    log = _helm_log(tree)
    assert_no_placeholders(rendered)
    # The pull secret must reuse the pod-spec indent: a fixed 2-space insert breaks out of the mapping and kubectl
    # rejects agent-rendered.yaml.
    assert_pull_secret_wired(rendered, "ghcr-pull")
    assert "imagePullSecrets[0].name=ghcr-pull" in log
    assert "imagePullSecrets=null" not in log
    # YAML characters and words stay the strings that they are.
    assert (pod["EMBED_MODEL_REVISION"], pod["EMBED_MODEL"]) == (revision, "true")
    assert {name: pod[name] for name in research} == research
    # Exercises key-before-name ordering in the Secret reference.
    assert {name: pod[name] for name in ("LLM_API_KEY", "EMBED_API_KEY", "RERANK_API_KEY")} == {
        name: {"secretKeyRef": {"key": key, "name": "gateway-api-keys"}} for name, key in (
            ("LLM_API_KEY", "llm-api-key"), ("EMBED_API_KEY", "embed-api-key"), ("RERANK_API_KEY", "rerank-api-key"))}
    assert "Gateway keys wired" in r.stdout
    assert 'kubernetes.io/metadata.name: "mcp"' in rendered
    assert 'kubernetes.io/metadata.name: "tools-1"' in rendered
    assert "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES (mcp,tools-1)" in r.stdout
    # Qdrant: each value as a literal string, and the values of a rehearsal after those of the release.
    upgrade = _upgrade_args(tree)
    for assignment in ("image.repository=reg.internal:5000/team/qdrant/qdrant", "image.tag=v1.19.2",
                       "persistence.storageClassName=gp3-csi", "snapshotPersistence.storageClassName=snap.class-1",
                       *(f"{helm_key}={sizing[key]}" for key, helm_key in QDRANT_SIZING_HELM_KEYS.items())):
        assert upgrade[upgrade.index(assignment) - 1] == "--set-string", assignment
    assert upgrade[upgrade.index(vals) - 1] == "-f"
    assert upgrade.index("charts/qdrant-openshift.values.yaml") < upgrade.index(vals)
    # One list of chart overrides: the volume size check's render equals the deploy's, but for what only the deploy's sets.
    probe = (tree[0] / "dist" / "qdrant-size-probe.yaml").read_text()
    applied = (tree[0] / "dist" / "qdrant-rendered.yaml").read_text()
    sts = _qdrant_statefulset(applied)
    assert sts["spec"]["replicas"] == 1, "the extra values file reached the render"
    assert _sizing_projection(applied)["claims"] == {"qdrant-storage": "1.5Gi", "qdrant-snapshots": "60Gi"}
    assert sts["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"] == {"cpu": "3", "memory": "7Gi"}
    assert _without_release_only_fields(probe) == _without_release_only_fields(applied)
    # Metrics: the platform's scrape, and the collector, which is waited for.
    sm = (tree[0] / "dist" / "servicemonitor-rendered.yaml").read_text()
    assert "kind: ServiceMonitor" in sm
    assert "path: /metrics" in sm
    assert "namespace: ns" in sm
    assert_no_placeholders(sm)
    assert pod["METRICS_ENABLED"] == "true"
    assert "deploy/otelcol" in log and "name: otelcol" in rendered
    assert "OpenObserve keeps traces and metrics for 30 days (OPENOBSERVE_RETENTION_DAYS); older data is deleted" in r.stdout
    # The feedback service: its objects, its settings, its Secret's key, asked for by presence only, and the wait for it.
    assert "==> Feedback service on: StatefulSet rag-feedback (1 replica)" in r.stdout
    assert "token from Secret fb-secret (key service-token)" in r.stdout
    assert 'secretName: "fb-secret"' in values and "retentionDays: 90" in values
    assert 'storageSize: "20Gi"' in values
    for _api, kind, name in FEEDBACK_OBJECTS:
        assert re.search(rf"kind: {kind}\nmetadata:\n  name: {name}\n", rendered), (kind, name)
    assert "FEEDBACK_URL" in rendered and "name: FEEDBACK_API_KEY" in rendered
    assert "get secret fb-secret -o go-template=" in log.replace("\n", " ")
    assert "statefulset/rag-feedback" in log and "deploy/rag-agent" in log
    # The site evaluation installs its CronJob through Helm and starts no run (that is site_eval.sh rehearse alone).
    assert re.search(r"(?m)^kind: CronJob\nmetadata:\n  name: rag-site-eval$", rendered)
    args = log.splitlines()
    created = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "create"]
    assert not {"job", "jobs", "job.batch", "jobs.batch"} & set(created), created
    assert not any(arg.startswith(("--from=cronjob", "job/")) for arg in args)
    # A Route of the site to its own service stays, as does a serving Secret that was not issued for the agent.
    assert "delete" not in log and "persistentvolumeclaim" not in log.lower()
    assert "rag-agent-tls was not issued by the service CA" in r.stdout


def test_a_deploy_with_parts_switched_off_leaves_their_removal_to_the_release(tree):
    """Helm owns what it created: the render omits it, the upgrade prunes it, and the inventory of objects from before Helm
    stays as it is. The names of Secrets that stay in airgap.env are each said to be without effect.

    OpenShift's namespace admin role cannot read monitoring.coreos.com: the check for a leftover ServiceMonitor becomes a
    notice, without the client's text, which names the user."""
    kept = {"TOOL_RESEARCH_PIPE_SECRET": "tools-pipe", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit"}
    r = _run(tree, ("AGENT_NETWORK_POLICY", "false"), ("SPLUNK_GATEWAY_ENABLED", "false"), ("GITLAB_GATEWAY_ENABLED", "false"),
             ("ZOS_READ_ENABLED", "false"), ("ZOS_READ_SECRET", "zos-read"), ("TOOL_RESEARCH_ENABLED", "false"), *kept.items(),
             ("SM_READ", "forbidden"))
    assert r.returncode == 0, r.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    cleanup = (tree[0] / "dist" / "app-disabled-cleanup.json").read_text()
    for name in ("rag-splunk-gateway", "rag-gitlab-gateway", "rag-mcp-ftp"):
        assert name not in rendered and name not in cleanup, name
    # AGENT_NETWORK_POLICY governs the ingress of the agent and of Qdrant (docs/deploy.md#agent-networkpolicy); the policy
    # of OpenObserve stays, without its ingress half.
    assert "name: rag-agent-ingress" not in rendered and "name: rag-qdrant-ingress" not in rendered
    assert "name: openobserve-egress-deny" in rendered and "NetworkPolicy" not in cleanup
    assert "==> NetworkPolicy off (AGENT_NETWORK_POLICY=false)" in r.stdout
    assert "==> Qdrant NetworkPolicy off (AGENT_NETWORK_POLICY=false)" in r.stdout
    assert "ool research" not in r.stdout + r.stderr
    for key in kept:
        assert r.stdout.count(f"==> Notice: {key} has no effect on the service: TOOL_RESEARCH_ENABLED is off\n") == 1
    assert "may not read ServiceMonitors (Forbidden)" in r.stdout
    assert "site-user" not in r.stdout + r.stderr
    log = _helm_log(tree)
    assert "upgrade" in log and "delete" not in log


@pytest.mark.parametrize("source", [
    "environment",  # an explicit environment value beats the file
    "task",         # a Task variable beats the file through the Task bridge
])
def test_model_budget_operator_precedence_reaches_rendered_pod(tree, source):
    """Through real common.sh, mapper and Helm plus the Task bridge: unexported file values
    lose to explicit env/Task settings, and the winner reaches the final Deployment. Through Task and a whole
    dry run also the front end's roles with a backslash (QUALIFIED_ROLES), as they were given."""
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
    if source == "task":
        front_end = {key: value for key, value in OWUI_ENV if key not in (*QUALIFIED_ROLES, "SERVICE_CA")}
        env_file.write_text("".join(f"{key}={value}\n" for key, value in {**file_values, **front_end}.items()))
        set_openwebui_pin(root, GOOD_PIN)
        shutil.copyfile(REPO / "Taskfile.yml", root / "Taskfile.yml")
        shutil.copytree(REPO / "taskfiles", root / "taskfiles")
        tools = root / "scripts/tools"
        tools.mkdir()
        for name in ("run-task.sh", "task-pin.txt"):
            shutil.copyfile(REPO / "scripts/tools" / name, tools / name)
        task_bin = root / ".tools/bin"
        task_bin.mkdir(parents=True)
        (task_bin / "task").symlink_to(REPO / ".tools/bin/task")
        # Task CLI variables (no shell between the caller and Task).
        given = {**selected, **QUALIFIED_ROLES, **QUALIFIED_CLAIMS}
        result = subprocess.run(
            ["sh", str(tools / "run-task.sh"), "airgap:deploy", *[f"{key}={value}" for key, value in given.items()]],
            capture_output=True, text=True, check=False, cwd=root,
            env={"PATH": system_path(root / 'bin'), "HELM_LOG": str(log),
                 "AIRGAP_ENV": str(env_file), "AIRGAP_DRYRUN": "1", **alternate,
                 "ROUTE_DESTINATION_CA_FILE": str(REPO / "charts/rosetta/ci/openwebui-route-ca.pem")},
        )
    else:
        env_file.write_text("".join(f"{key}={value}\n" for key, value in file_values.items()))
        result = _rendered(tree, ("AIRGAP_ENV", str(env_file)), *selected.items())
    assert result.returncode == 0, result.stderr
    rendered = (root / "dist/agent-rendered.yaml").read_text()
    pod = rendered_env(rendered, "agent")
    assert {name: pod.get(name) for name in selected} == selected
    if source == "task":
        _assert_the_front_end_has_the_qualified_roles(rendered)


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
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", seen
    finally:
        server.shutdown()
        server.server_close()


MODEL_B = ("models: {b: {label: Small, model: model-b, window: 262144, evidence: {hits: 12},"
           " request: {extra_body: {top_k: 20, user: free-text}}}}\n")


def _window(tree, *env):
    """The preflight's question about the served window, without the rest of a deploy."""
    return _part(tree, "resolve_deploy_inputs\nKC=kubectl\ncheck_served_window", *env)


def _models_run(tree, card, *extra, running=True, models=MODEL_B, live_models=(), run=_run):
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
        done = run(tree, named, ("LLM_BASE_URL", url), ("POD_LLM_BASE_URL", url),
                   *([("LIVE_AGENT_FILE", str(live))] if running else []), *extra)
    return done, seen


@pytest.mark.parametrize(("preset", "source", "given"), [
    ("", "", {}),
    # The values that a preset gives the model count, and are not passed off as the file's.
    ("recommended", ", and from preset recommended what it leaves out",
     {"RETRIEVE_MAX_CHUNKS_PER_DOC": "10", "ANSWER_SELECT_CANDIDATES": "80", "ANSWER_NEAR_TOKENS": "6000"}),
], ids=["no preset", "preset"])
def test_a_deploy_shows_what_a_models_file_changes_and_leaves_nothing_of_the_former(tree, preset, source, given):
    """With the preset through deploy.sh, without it the preflight alone."""
    run = _run if preset else lambda tree, *env: _rendered(
        tree, *env, then="resolve_qdrant_release_inputs\npreflight_cluster_state dist")
    done, seen = _models_run(tree, {"max_model_len": 262144}, ("SETTINGS_PRESET", preset), run=run)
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


def test_a_deploy_says_what_each_effort_of_the_menu_comes_to(monkeypatch):
    from scripts.airgap import models_report

    settings = {"LLM_MODEL_REASONING": "m", "LLM_MAX_MODEL_LEN": "4096"}
    models = [{"id": "a", "label": "Alpha", "settings": settings},
              {"id": "b", "label": "Beta", "settings": {**settings, "LLM_EFFORT_TRANSPORT": "none"}}]
    monkeypatch.setenv("AIRGAP_MODELS", json.dumps({
        "file": "models.yaml", "digest": "0", "models": models, "levels": {}, "unreached": [],
        "menu": {"b": {"medium": None}, "a": {"low": {"plan_steps": 6}, "medium": None, "high": None}}}))
    lines = models_report.settings_lines({"LLM_MODEL_ID": "a", **settings, "LLM_MODELS": json.dumps({"models": models[1:]})}, None)
    at = lines.index("Menu: Rosetta – Beta (b), for new chats")
    assert lines[at + 1:at + 6] == [
        "    /effort medium: no reasoning effort sent, the site's number of planning steps",
        "Menu: Rosetta – Alpha (a)",
        "    /effort low: reasoning effort low, at most 6 planning steps",
        "    /effort medium: reasoning effort medium, the site's number of planning steps",
        "    /effort high: reasoning effort xhigh, the site's number of planning steps"]


@pytest.mark.parametrize(("card", "models", "run", "says"), [
    ({"max_model_len": 262143}, MODEL_B, _window, "LLM_MAX_MODEL_LEN is 262144, above the 262143 tokens"),
    ([{"max_model_len": 262144}, {"max_model_len": 2048}], MODEL_B, _window,
     "LLM_MAX_MODEL_LEN is 262144, above the 2048 tokens"),
    # Without a models file, the key unset: its default is what the agent runs with. Through deploy.sh.
    ({"max_model_len": 262143}, None, _run,
     ("LLM_MAX_MODEL_LEN is 262144, above the 262143 tokens the endpoint serves for this model: the longest prompts "
      "would be refused. Set it to 262143 or less in the operator file")),
], ids=["one-below", "the-smallest-of-two", "no-models-file"])
def test_a_window_above_the_served_one_is_refused_before_any_change(tree, card, models, run, says):
    done, _ = _models_run(tree, card, models=models, run=run)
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
    """Never a pass, and so asked again from the new pod (the test below)."""
    done, _ = _models_run(tree, card, *extra, run=_window)
    assert done.returncode == 0, done.stderr
    assert done.stdout.count(f"Served window: NOT verified, {says} (configured 262144)") == 1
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
    result = _rendered(tree, ("AIRGAP_ENV", str(env_file)))
    assert result.returncode == 0, result.stderr
    pod = rendered_env((root / "dist/agent-rendered.yaml").read_text(), "agent")
    assert json.loads(pod["LLM_EXTRA_BODY"]) == json.loads(selected["LLM_EXTRA_BODY"])
    assert pod["LLM_EFFORT_TRANSPORT"] == "chat_template"
    assert pod["LLM_TOKEN_COUNT_SOURCE"] == "completion_usage"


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
    """A render wiring any key but the read-only one must stop the deploy before apply."""
    _stub_with_qdrant_key(tree, "key: other")
    r = _run(tree)
    assert r.returncode != 0
    assert "read-only-api-key" in r.stderr
    # The variable twice, first with the right key: the pod would take the second.
    (tree[0] / "twice.yaml").write_text("".join(
        f"- name: QDRANT_API_KEY\n  valueFrom:\n    secretKeyRef:\n      key: {key}\n" for key in ("read-only-api-key", "api-key")))
    twice = _part(tree, "check_agent_qdrant_key twice.yaml agent")
    assert twice.returncode == 1 and "wires QDRANT_API_KEY to the full-access key" in twice.stderr


ROLE_REFS = {
    "qdrant": "reg.internal/qdrant/qdrant:v1.19.2-unprivileged",
    "agent": f"reg.internal/rosetta-agent:{IMAGE_SHA}",
    "openobserve": "reg.internal/openobserve/openobserve:v1.2.0",
    "otelcol": "reg.internal/otel/opentelemetry-collector-contrib:0.160.0",
    "openwebui": "reg.internal/rosetta-openwebui:v0.13.4-slim",
    "openwebui_proxy": "reg.internal/nginxinc/nginx-unprivileged:1.30.6-alpine",
    "decompiler": "reg.internal/rosetta-decompiler:src-e3b0c44298fc1c14",  # of no sources: the tree here has none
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


def _runs_as_rendered(tree, digests: dict[str, str]) -> Path:
    """From here on the cluster runs what the deploy renders, from the first look at it after the render; the file then holds its list."""
    root, listed = tree[0], tree[0] / "as-rendered.json"
    (root / "digests.json").write_text(json.dumps({ref.rpartition(":")[0]: digests[role] for role, ref in ROLE_REFS.items()}))
    kubectl, look = root / "bin/kubectl.rest", "*'get deployments,statefulsets,replicasets,pods '*'-o json'*)\n"
    assert kubectl.read_text().count(look) == 1
    rendered = [str(root / f"dist/{part}-rendered.yaml") for part in ("agent", "qdrant")]
    run = shlex.join([sys.executable, str(REPO / "tests/helpers_as_rendered.py"), str(root / "digests.json"), str(listed), *rendered])
    kubectl.write_text(kubectl.read_text().replace(look, f"{look}    [ -e {listed} ] || {run} || exit 1\n    cat {listed}; exit 0 ;;\n  @never@)\n"))
    return listed


def _front_end_facts(tree) -> list[str]:
    """What a packed MANIFEST says of the front end's two images, whose pins _owui_deploy sets."""
    set_openwebui_pin(tree[0], GOOD_PIN)
    pins = dict(line.split() for line in (tree[0] / "images.txt").read_text().splitlines() if line and not line.startswith("#"))
    return [f"{role}: {ref.rpartition(':')[0]}@{pin}" for role, name in (("openwebui", "/rosetta-openwebui:"), ("openwebui_proxy", "/nginx-unprivileged:"))
            for ref, pin in pins.items() if name in ref]


def _manifest(tree, chart_sha=None, sha=IMAGE_SHA, config_digests=True, origin="upstream", key=None, facts=()):
    dist = tree[0] / "dist"
    dist.mkdir(exist_ok=True)
    write_git_identity_stub(tree[0], sha)  # a claimed release needs a resolvable checkout
    lines = [f"sha: {sha}", *facts]
    if chart_sha is not None:
        lines.append(f"chart_sha256: {chart_sha}")
    if config_digests:
        lines += [f"{role}_config_digest: {_config_of(role)}" for role in ROLE_REFS]
    write_signed_manifest(dist, "\n".join(lines) + "\n", origin=origin, key=key)


def _chart(tree):
    return next((tree[0] / "charts").glob("qdrant-*.tgz"))


@pytest.mark.parametrize(("packed", "messages"), [
    (None, ("exactly one vendored Qdrant chart is required", "found 2")),
    (lambda right: "0" * 64, ("does not match the packed MANIFEST chart_sha256",)),
    (lambda right: None, ("has no chart_sha256",)),
    # Read through the release reader: more text after the checksum is part of the value, and a key named twice is no fact.
    (lambda right: right + " x", ("does not match the packed MANIFEST chart_sha256",)),
    (lambda right: right + "\nchart_sha256: " + right, ("has no chart_sha256",)),
], ids=["two-charts", "chart-sha-mismatch", "no-chart-sha", "checksum-then-a-word", "named-twice"])
def test_a_chart_that_is_not_the_packed_one_is_refused(tree, packed, messages):
    if packed:
        _manifest(tree, packed(sha256_bytes(_chart(tree).read_bytes())))
    else:
        shutil.copy(_chart(tree), tree[0] / "charts" / "qdrant-9.9.9.tgz")
    result = _part(tree, "resolve_deploy_inputs")
    assert result.returncode == 1
    for message in messages:
        assert message in result.stderr


def test_a_release_deploys_by_verified_digest_after_two_refusals_that_changed_nothing(tree):
    """A bundle whose chart is not the packed one, then a registry whose agent tag holds another image, each refused
    before any change; with both put right, the next ordinary run deploys and compares what runs."""
    _manifest(tree, "0" * 64)
    other_chart = _run(tree)
    assert other_chart.returncode != 0 and "does not match the packed MANIFEST chart_sha256" in other_chart.stderr
    digests = _release(tree)
    _put_registry(tree, "agent", _image_manifest("agent", config=_config_of("someone-else")))
    swapped = _run(tree)
    assert swapped.returncode != 0
    assert "is not the packed image" in swapped.stderr
    assert "nothing was deployed" in swapped.stderr
    assert _mutations(tree) == []
    # A reload overwrites the tag with the packed image. The feedback service runs the agent image.
    _load_all(tree)
    _write_feedback_pod(tree, digests["agent"])
    # A finished pod of a Job kept for diagnosis, of another image, is no workload of the release.
    path = tree[0] / "pods.json"
    document = json.loads(path.read_text())
    extra = json.loads(json.dumps(_agent_pod(document)))
    extra["metadata"].update(name="diagnostic-history", ownerReferences=[
        {"kind": "Job", "uid": "diagnostic-job", "controller": True}])
    extra["status"].update(phase="Failed")
    extra["status"]["containerStatuses"][0]["imageID"] = ROLE_REPOS["agent"] + "@sha256:" + "9" * 64
    document["items"].append(extra)
    path.write_text(json.dumps(document))
    result = _run(tree, *FEEDBACK_ENV)
    assert result.returncode == 0, result.stderr
    assert "verified against packed MANIFEST" in result.stdout
    assert str(_chart(tree).relative_to(tree[0])) in _helm_log(tree)
    assert "running images match the verified registry digests (4 roles)" in result.stdout
    assert digests["agent"] in result.stdout
    values = (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
    assert f'digest: "{digests["agent"]}"' in values
    # Chart values carry repository and tag only; the digests are enforced at
    # pack/load and by the registry and running-pod checks.
    assert 'repository: "reg.internal/openobserve/openobserve"' in values
    assert 'tag: "v1.2.0"' in values
    assert digests["openobserve"] not in values and digests["otelcol"] not in values
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert rendered.count(f"image: reg.internal/rosetta-agent@{digests['agent']}") == 2
    assert f"reg.internal/rosetta-agent:{IMAGE_SHA}" not in rendered
    # The vendored Qdrant chart cannot render a digest: its tag stays, the pods are compared.
    assert "image.tag=v1.19.2" in _helm_log(tree)


def test_a_dry_run_is_noticed_as_not_verified_and_renders_tags_alone(tree):
    """With a MANIFEST of another chart, a loaded registry that it does not read, and a digest from the caller's environment."""
    _release(tree)
    _manifest(tree, "0" * 64)
    result = _run(tree, ("AIRGAP_DRYRUN", "1"), ("IMAGE_DIGEST_AGENT", "sha256:" + "1" * 64))
    assert result.returncode == 0, result.stderr
    assert "not release-verified" in result.stdout and "not release-verified" in result.stderr
    assert "skopeo" not in _helm_log(tree)
    assert "digest" not in (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()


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
    pytest.param({'STORAGE_CLASS': 'nfs-client'}, None, ('looks like NFS',), id='nfs_storage_fails_closed'),
])
def test_invalid_configuration_fails_closed(tree, extra_env, exit_code, messages):
    result = _run(tree, *extra_env.items())
    assert result.returncode != 0 if exit_code is None else result.returncode == exit_code, result.stderr
    for message in messages:
        assert message in result.stderr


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


# --- CI-rehearsal values never reach the release path -----------------------

def _values(tree, text):
    path = tree[0] / "extra-values.yaml"
    path.write_text(text)
    return str(path)


# The release path is a verified signed release with neither opt-out nor
# CI_REHEARSAL in the process environment.
_RELEASE_PATH = (("AIRGAP_UNVERIFIED_CHECKOUT", ""), ("CI_REHEARSAL", ""))


def test_extra_values_are_refused_without_ci_rehearsal(tree):
    """The free-form overlay stays CI-only; a site is told which keys replace it."""
    _release(tree)
    r = _run(tree, ("QDRANT_EXTRA_VALUES", _values(tree, "resources: {}\n")), *_RELEASE_PATH)
    assert r.returncode != 0
    assert "QDRANT_EXTRA_VALUES is a CI-rehearsal override" in r.stderr
    for key in QDRANT_SIZING:
        assert key in r.stderr, key
    assert "upgrade" not in _helm_log(tree)


def test_ci_rehearsal_cannot_come_from_the_operator_file(tree):
    _release(tree)
    (tree[0] / "airgap.env").write_text("CI_REHEARSAL=1\n")
    r = _run(tree, ("QDRANT_EXTRA_VALUES", _values(tree, "resources: {}\n")), *_RELEASE_PATH)
    assert r.returncode != 0
    assert "CI-rehearsal override" in r.stderr
    assert "upgrade" not in _helm_log(tree)


def _qdrant_render(tree, *env):
    """The Qdrant release that a deploy would apply, rendered and checked, without the rest of it."""
    return _part(tree, "resolve_deploy_inputs\nresolve_qdrant_release_inputs\nmkdir -p dist\n"
                 "with_qdrant_overrides release render_qdrant_release dist", *env)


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
    """Through deploy.sh, before any change: the two rows of the operator's key Secret below."""
    r = _qdrant_render(tree, ("QDRANT_EXTRA_VALUES", _values(tree, text)), ("CI_REHEARSAL", "1"))
    assert r.returncode == 1, r.stdout
    assert "FAIL: rendered Qdrant release refused (see above)" in r.stderr


_OPERATOR_KEYS = (("QDRANT_OPERATOR_SECRET_ENABLED", "true"), ("QDRANT_KEYS", "whole keep 7"))


def test_the_operator_key_secret_renders_no_secret_and_the_same_bytes_every_time(tree):
    """QDRANT_OPERATOR_SECRET_ENABLED: nothing random in the render, no Secret for Helm to write,
    and Qdrant reads both keys from the Secret and data keys the agent and ingest already use."""
    install_rendering_helm(tree[0], shared=False)
    renders = []
    for run in (_run, _qdrant_render):
        r = run(tree, *_OPERATOR_KEYS)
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


@pytest.mark.parametrize(("state", "code", "run"), [
    ("", "E_QDRANT_KEYS_ABSENT", "part"),
    ("whole - 7", "E_QDRANT_KEYS_NOT_KEPT", "deploy.sh"),  # Helm would delete it with the running keys
    ("- keep 7", "E_QDRANT_KEYS_INCOMPLETE", "part"),  # a chart-form pod could restart open
    ("unreadable", "E_QDRANT_KEYS_UNREADABLE", "part"),
])
def test_an_operator_key_secret_helm_could_lose_is_refused_before_any_change(tree, state, code, run):
    env = (("QDRANT_OPERATOR_SECRET_ENABLED", "true"), ("QDRANT_KEYS", state))
    r = _run(tree, *env) if run == "deploy.sh" else _part(
        tree, "resolve_deploy_inputs\nKC=kubectl\nrequire_qdrant_key_secret", *env)
    assert r.returncode == 1
    assert f"FAIL: {code}: " in r.stderr
    assert _mutations_before_refusal(tree) == []


@pytest.mark.parametrize(("text", "run"), [
    ("apiKey: true\n", "deploy.sh"),
    ("env: [{name: QDRANT__SERVICE__API_KEY, value: x}]\n", "part"),
], ids=["chart-secret", "literal-key"])
def test_a_render_that_leaves_the_operator_key_secret_is_refused(tree, text, run):
    r = (_run if run == "deploy.sh" else _qdrant_render)(
        tree, *_OPERATOR_KEYS, ("QDRANT_EXTRA_VALUES", _values(tree, text)), ("CI_REHEARSAL", "1"))
    assert r.returncode != 0
    assert "rendered Qdrant release refused" in r.stderr
    assert "upgrade" not in _helm_log(tree)


# --------------------------------------------- OpenObserve / tracing


def test_tracing_off_or_elsewhere_deploys_no_openobserve(tree):
    """That it is there by default, and with metrics the collector: the deploy with nothing optional on and the one with a site's settings."""
    # The off sentinel renders no backend and waits for none; the render of an earlier deploy goes.
    left = tree[0] / "dist" / "openobserve-rendered.yaml"
    left.parent.mkdir()
    left.write_text("kind: Deployment\n")
    off = _run(tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "off"))
    assert off.returncode == 0, off.stderr
    assert "load_dashboard" not in _helm_log(tree) and "deploy/openobserve" not in _helm_log(tree)
    assert "no bundled OpenObserve" in _run(tree, ("OTEL_EXPORTER_OTLP_ENDPOINT", "off"), script="dashboard.sh").stderr
    assert not left.exists()
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert rendered_env(rendered, "agent")["OTEL_EXPORTER_OTLP_ENDPOINT"] == ""
    assert "OpenObserve not deployed" in off.stdout
    # An external OTLP endpoint (tracing.endpoint escape hatch) renders no backend either, and takes the same way: no Secret
    # check, identity check, render or rollout wait.
    external = ("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.platform:4318")
    ext = _rendered(tree, external, then='select_release_images\necho "decided $OTEL_BUNDLED $OTEL_COLLECTOR $DEPLOY_IMAGES"')
    assert ext.returncode == 0, ext.stderr
    assert ext.stdout.splitlines()[-1] == "decided 0 0 qdrant agent"
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert rendered_env(rendered, "agent")["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://collector.platform:4318"
    assert "name: openobserve" not in rendered and "name: otelcol" not in rendered


def _images_read_back(tree, *env, then=""):
    """The comparison of the registry with the packed MANIFEST, for the images of this selection, without the rest of a deploy.
    That a deploy makes it before any change, and compares what runs after the rollout: the release that deploys by verified
    digest, and the pod with another digest."""
    return _part(tree, "resolve_deploy_inputs\nresolve_qdrant_release_inputs\nselect_release_images\n"
                 "verify_registry_images $DEPLOY_IMAGES\n" + then, *env)


@pytest.mark.parametrize("role", ["openobserve", "otelcol"])
def test_missing_registry_image_refuses_before_any_mutation(tree, role):
    """pipeline --skip-load / standalone deploy against an empty or partial
    registry refuses before mutation; the next run with the image loaded passes."""
    _release(tree)
    _put_registry(tree, role, None)
    metrics = (("METRICS_ENABLED", "true"),)  # otelcol renders only with metrics on
    result = _images_read_back(tree, *metrics)
    assert result.returncode != 0
    assert f"cannot read back registry image {ROLE_REFS[role]}" in result.stderr
    _load_all(tree)
    assert _images_read_back(tree, *metrics).returncode == 0


# OpenObserve v1.2.0 crash-loops on a weak root password: refused up front with a stable code.
# require_openobserve_credentials as the preflight reaches it. That deploy and validate ask it before any
# change is two rows of _PARITY_CASES.
_OO_CHECK = "KC=kubectl\nOTEL_BUNDLED=1\nrequire_openobserve_credentials"


@pytest.mark.parametrize(("password", "accepted"), [
    ("NOLOWER-123", False), ("noupper-123", False), ("nodigit-Aaaa", False), ("NoSpecial123x", False),
    ("Aa1!" + "é" * 3, False),    # 7 characters in 10 bytes
    ("Aa1!" + "é" * 4, True),     # 8 characters
    ("Aa1!" + "é" * 124, True),   # 128 characters in 252 bytes
    ("Aa1!" + "é" * 125, False),  # 129 characters
], ids=["no-lower", "no-upper", "no-digit", "no-special", "7-characters", "8-characters", "128-characters",
        "129-characters"])
def test_openobserve_root_password_rules_count_characters_and_never_show_it(tree, password, accepted):
    r = _part(tree, _OO_CHECK, ("OO_PASSWORD_B64", b64(password)))
    assert (r.returncode == 0) is accepted, r.stderr
    assert ("E_OPENOBSERVE_WEAK_PASSWORD" in r.stderr) is not accepted
    assert password not in r.stdout + r.stderr and b64(password) not in r.stdout + r.stderr


@pytest.mark.parametrize("missing_key", ["root-user-email", "root-user-password", "otlp-headers", "metrics-auth"])
def test_each_missing_openobserve_credential_is_refused_while_tracing_is_on(tree, missing_key):
    r = _part(tree, _OO_CHECK, ("MISSING_KEY", missing_key))
    assert r.returncode == 1
    assert "E_OPENOBSERVE_CREDENTIALS: Secret openobserve-credentials must exist" in r.stderr
    # Tracing off or an external endpoint never reads the Secret.
    off = _part(tree, _OO_CHECK.replace("OTEL_BUNDLED=1", "OTEL_BUNDLED=0"), ("MISSING_KEY", missing_key))
    assert off.returncode == 0, off.stderr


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
    """dashboard.sh asks the function that deploy.sh asks; that a deploy says what it answered when all went well: the deploy
    with nothing optional on."""
    server = HTTPServer(("127.0.0.1", 0), _OpenObserve)
    server.boards, server.password = [], "Test-pass1"
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    env = (("OO_LOADER", str(REPO / "scripts/load_dashboard.py")),
           ("OO_URL", f"http://127.0.0.1:{server.server_port}"))
    try:
        first = _run(tree, *env, ("METRICS_ENABLED", "true"), script="dashboard.sh")
        assert first.returncode == 0 and '"Model performance": created' in first.stdout, first.stderr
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
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(("call", "reason"), [
    ("root-user-email", "cannot read root-user-email"), ("root-user-password", "cannot read root-user-email"),
    ("load_dashboard.py", "the load did not end in time and was stopped"),
], ids=["user", "password", "load"])
def test_a_client_call_of_the_dashboard_load_that_hangs_is_stopped_on_this_host(tree, call, reason):
    """The load gives up with a line and the exit code of any other failure, which deploy.sh turns into a warning."""
    tree[1].write_text("upgrade\n")
    hung = _part(tree, "KC=kubectl\nload_dashboard", ("CLIENT_HANGS", call), ("AIRGAP_TEST_CLIENT_LIMIT_S", "0.5"))
    assert hung.returncode == 1 and hung.stdout.startswith(reason), hung.stderr


# ------------------------------------------------------- ServiceMonitor


def test_metrics_are_on_only_with_the_word_true(tree):
    """What "true" brings, and an unset key leaves out: the deploy with a site's settings and the one with nothing optional on."""
    decided = [_part(tree, 'resolve_deploy_inputs\necho "decided $SERVICEMONITOR_DEPLOY $OTEL_COLLECTOR"',
                     ("METRICS_ENABLED", value)).stdout.splitlines()[-1] for value in ("true", "false", "1", "")]
    assert decided == ["decided 1 1", "decided 0 0", "decided 0 0", "decided 0 0"]


# ------------------------------------------------------- gateway keys (LiteLLM)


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


@pytest.mark.parametrize(("key", "env"), [
    ("llm-api-key", (("GATEWAY_API_KEY_SECRET", "gateway-keys"),)),
    (".dockerconfigjson", (("GATEWAY_API_KEY_SECRET", "gateway-keys"), ("PULL_SECRET", "registry-pull"))),
    ("shared-key", (("GATEWAY_API_KEY_SECRET", "shared"), ("GATEWAY_API_KEY_SECRET_KEY", "shared-key"))),
    ("service-token", (("FEEDBACK_ENABLED", "true"), ("FEEDBACK_SECRET", "fb-secret"))),
], ids=["llm-api-key", ".dockerconfigjson", "shared-gateway-key", "feedback-service-token"])
def test_missing_referenced_secret_key_blocks_before_mutation(tree, key, env):
    result = _cluster_state(tree, *env, ("MISSING_KEY", key))
    assert result.returncode != 0
    assert f"required Secret key is missing or empty: {key}" in result.stderr


def test_invalid_schema_fails_before_namespace_or_release_mutation(tree):
    result = _run(tree, ("RERANK_ENDPOINT_ORDER", "invalid"))
    assert result.returncode != 0
    log = _helm_log(tree)
    assert "upgrade" not in log
    assert "new-project" not in log
    assert "create" not in log


def test_old_helm_fails_before_any_release_mutation(tree):
    helm = tree[0] / "bin/helm"
    helm.write_text(helm.read_text().replace('case "$1" in',
        'if [ "$1" = version ]; then echo v3.19.0; exit 0; fi\ncase "$1" in'))
    result = _run(tree)
    assert result.returncode != 0
    assert "Helm 4 is required" in result.stderr
    assert "upgrade" not in _helm_log(tree)


def _left_by_the_release_before(tree):
    """The Jaeger, the ServiceMonitor, the console's Route and Secrets, and the finished ingest of an older release."""
    jaeger = {**_live(("apps/v1", "Deployment", "jaeger")), "spec": {"unrelated": "must not enter deletion file"}}
    monitor = _live(("monitoring.coreos.com/v1", "ServiceMonitor", "rag-agent"))
    # The Route points at the port without a sign-in, and at Qdrant.
    route = _route(port="http", termination="edge", alternates=("qdrant",))
    return (("DISABLED_FILE", _write_json(tree, "disabled.json", {"kind": "List", "items": [jaeger]})),
            ("SM_FILE", _write_json(tree, "sm.json", monitor)), ("ROUTES_FILE", _route_list(tree, route)),
            ("COOKIE_PRESENT", "1"), ("LIVE_AGENT_SECRETS", "rag-agent-tls rag-agent-oauth-cookie"),
            ("TLS_SECRET", "rag-agent-tls/rag-agent"), ("INGEST_JOB", "0a1b-2c||Complete=True,"))


def test_a_retired_object_of_another_owner_stops_the_deploy_before_any_change(tree):
    foreign = _live(("apps/v1", "Deployment", "jaeger"), annotations={"meta.helm.sh/release-name": "another"})
    refused = _run(tree, ("DISABLED_FILE", _write_json(tree, "disabled.json", {"kind": "List", "items": [foreign]})))
    assert refused.returncode != 0 and "ownership preflight refused" in refused.stderr
    assert _mutations(tree) == []


def test_an_upgrade_removes_what_the_release_before_left_each_thing_in_its_time(tree):
    """The way to the agent without a sign-in goes before the release; what the old pods could still need goes after the
    rollout. In a full namespace quota a new pod starts only when an old one is gone, so the rollout runs out of its time
    once; the deploy ends after the answers of the old pods. The next ordinary deploy finds nothing left to remove."""
    _own_clock(tree)
    stalls, leaving, kept = tree[0] / "stalls", tree[0] / "leaving", tree[0] / "kept.json"
    stalls.write_text("once\n")
    leaving.write_text("300 rag-agent-old\n" * 3)
    # z/OS reads are off, so the release takes the bridge away, and with it the only count of refused logons.
    pods = _write_json(tree, "zos-pods.json", {"items": [{
        "metadata": {"name": "rag-mcp-ftp-1", "labels": {"app": "rag-mcp-ftp"}},
        "status": {"phase": "Running", "startTime": "2026-12-24T10:00:00Z"},
        "spec": {"containers": [{"name": "bridge", "env": [{"name": "MCP_FTP_PASSWORD", "valueFrom": {
            "secretKeyRef": {"name": "zos-user", "key": "ftp-password"}}}]}]}}]})
    result = _run(tree, *_left_by_the_release_before(tree), ("AGENT_STALLS", str(stalls)), ("LEAVING", str(leaving)),
                  ("AGENT_REPLICAS", "3 1"), ("ZOS_PODS_FILE", pods), ("APPLIED", str(kept)))
    assert result.returncode == 0, result.stderr
    log = _helm_log(tree)
    release, rolled_out = log.index("upgrade\n"), log.rindex("rollout\nstatus\n")
    assert release < rolled_out
    # The Route is among what the cluster was asked for.
    assert "\nserviceaccount/rag-agent\nroute.route.openshift.io/rag-agent\n--ignore-not-found\n" in log
    assert log.index("delete\nroute.route.openshift.io/rag-agent\n") < release
    assert "Route rag-agent verified" not in result.stdout
    record = json.loads(kept.read_text())
    assert (record["kind"], record["metadata"]["name"]) == ("ConfigMap", "rag-zos-logon-stops")
    assert "zos-user" in json.dumps(record["data"])
    assert log.index("apply\n") < release
    # No claim is ever listed, and nothing of an object but its name.
    cleanup = json.loads((tree[0] / "dist/app-disabled-cleanup.json").read_text())
    assert cleanup["items"] == [_live(("apps/v1", "Deployment", "jaeger")),
                                _live(("monitoring.coreos.com/v1", "ServiceMonitor", "rag-agent"))]
    assert "jaeger-badger" not in log
    assert log.index("delete\n-f\ndist/app-disabled-cleanup.json\n") > rolled_out
    assert log.index("delete\nsecret\nrag-agent-tls\n") > rolled_out
    # A rollback needs the cookie Secret: it is never deleted, and the one command is named.
    assert "delete\nsecret\nrag-agent-oauth-cookie" not in log
    assert "delete secret rag-agent-oauth-cookie" in result.stdout
    assert "The agent rollout goes on: old pods finish" in result.stdout
    assert "Waiting for 1 old agent pod(s), at most 300s" in result.stdout
    assert leaving.read_text() == "", "deploy went on while an old pod was still there"
    assert _lock_calls(tree) == ["take", "release"]
    tree[1].write_text("")
    again = _run(tree)
    assert again.returncode == 0, again.stderr
    assert "delete" not in _helm_log(tree)
    assert "rag-agent-tls" not in _helm_log(tree).replace("get\nsecret\nrag-agent-tls", "")


def test_a_deploy_whose_rollout_fails_removes_nothing_of_the_release_before(tree):
    """The old pods may go on with it, so the cookie Secret is not named either. The lock is given back."""
    failed = _run(tree, *_left_by_the_release_before(tree), ("ROUTES_FILE", ""), ("ROLLOUT_FAIL", "1"))
    assert failed.returncode != 0
    log = _helm_log(tree)
    assert "upgrade" in log
    assert "delete" not in log
    assert "rag-agent-oauth-cookie" not in failed.stdout
    assert "rag-agent-oauth-cookie" not in log.replace("get\nsecret\nrag-agent-oauth-cookie", "")
    assert _lock_calls(tree) == ["take", "release"]


@pytest.mark.parametrize(("failure", "said"), [
    ("DISCOVERY_FAIL", "cannot discover optional application APIs"),  # an old public way to the agent could not be looked for
    ("DISABLED_READ_FAIL", ""), ("ACTIVE_READ_FAIL", ""),
], ids=["DISCOVERY_FAIL", "DISABLED_READ_FAIL", "ACTIVE_READ_FAIL"])
def test_disabled_resource_read_failures_block_mutations(tree, failure, said):
    result = _cluster_state(tree, (failure, "1"))
    assert result.returncode == 1 and said in result.stderr
    # No later question of the preflight is asked.
    assert "statefulset/qdrant" not in _helm_log(tree)


def test_disabled_cleanup_never_accepts_a_pvc(tree):
    path = tree[0] / "disabled.json"
    path.write_text(json.dumps({"kind": "List", "items": [
        {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
         "metadata": {"name": "jaeger-badger", "namespace": "ns"}},
    ]}))
    result = _cluster_state(tree, ("DISABLED_FILE", str(path)))
    assert result.returncode != 0 and "ownership preflight refused" in result.stderr
    assert "jaeger-badger" not in (tree[0] / "dist/app-disabled-cleanup.json").read_text()


def _own_clock(tree):
    """sleep moves the time that date +%s tells, so a wait of the scripts takes none here."""
    clock = tree[0] / "clock"
    clock.write_text("1800000000\n")
    write_stub(tree[0] / "bin/sleep", f'#!/bin/sh\necho $(($(cat "{clock}") + $1)) > "{clock}.new" && mv "{clock}.new" "{clock}"\n')
    write_stub(tree[0] / "bin/date", f'#!/bin/sh\n[ "$*" = +%s ] || exec /bin/date "$@"\ncat "{clock}"\n')


@pytest.mark.parametrize(("replicas", "ends"), [
    pytest.param("3 1", 1, id="the-new-pod-does-not-start"),
    pytest.param("3 2", 0, id="another-new-pod-started-and-no-old-one-leaves"),
])
def test_agent_rollout_that_waits_for_old_pods_is_waited_for_again(tree, replicas, ends):
    """While an old pod still answers: the upgrade that removes what the release before left."""
    _own_clock(tree)
    stalls = tree[0] / "stalls"
    stalls.write_text("once\n")
    result = _run(tree, ("AGENT_STALLS", str(stalls)), ("AGENT_REPLICAS", replicas))
    assert (result.returncode != 0) is bool(ends), result.stderr
    assert ("rollout of deploy/rag-agent did not succeed within 300s" in result.stderr) is bool(ends)
    assert "The agent rollout goes on: old pods finish" not in result.stdout


def _listed(kind, name, owner=None, **meta):
    """An object as the API server lists it, with KIND/NAME for a uid."""
    owners = {"ownerReferences": [{"uid": owner, "controller": True}]} if owner else {}
    return {"kind": kind, "metadata": {"name": name, "uid": f"{kind}/{name}", **owners, **meta}}


def _pod(name, owner, now, last=None, *, app="", init=None, phase="Running", holds_up="", then=None, **meta):
    """`now` is True while its container runs, or why it waits, or the exit code with which it ended; `last` is the exit code of
    the start before. `then` is what became of the pod since it was listed."""
    def container(now, last=None, ready=False):
        ended, before = ({"terminated": {"exitCode": code, "reason": "Error"}} for code in (now, last))
        state = {"running": {}} if now is True else ended if type(now) is int else {"waiting": {"reason": now}}
        return {"state": state, "ready": ready, **({} if last is None else {"lastState": before})}
    return {**_listed("Pod", name, owner, **{"resourceVersion": "7", "labels": {"app": app}, **meta}), "holds up": holds_up,
            "status": {"phase": phase, "containerStatuses": [container(now, last)],
                       **({} if init is None else {"initContainerStatuses": [container(init, ready=init == 0)]})},
            **({} if then is None else {"then": {"containerStatuses": [container(then, ready=True)]}})}


def _verdicts(tree, *workloads, reads):
    """After one read that fails."""
    folder = tree[0] / "verdicts"
    folder.mkdir()
    for name in workloads:
        (folder / name).write_text("\n" + "ProgressDeadlineExceeded\n" * reads)
    return ("VERDICTS", str(folder))


def test_a_deploy_after_a_failed_one_starts_each_pod_in_back_off_again(tree):
    """Kubernetes tries it again after up to five minutes, longer than the deploy waits, and until then holds the failed try
    against the new one. Left alone: a pod that runs or starts, Qdrant's, a Job's, another release's, and a z/OS connector that
    may have sent its password."""
    _own_clock(tree)
    failed = {"rag-agent": (1, 1), "openobserve": ("ImagePullBackOff",), "rag-openwebui": ("CrashLoopBackOff", 137),
              "rag-splunk-gateway": ("ErrImagePull",), "rag-gitlab-gateway": ("RegistryUnavailable",), "rag-mcp-ftp": (2, 2)}
    agent, bridge, ours = "ReplicaSet/rag-agent-1", "ReplicaSet/rag-mcp-ftp-1", {"annotations": {"meta.helm.sh/release-name": "mainframe-rag"}}
    left = [
        _pod("runs-and-its-init-container-is-done", agent, True, init=0),
        _pod("starts", agent, "ContainerCreating"),
        _pod("starts-after-its-init-container", agent, "PodInitializing", init=True),
        _pod("is-being-deleted", agent, "ImagePullBackOff", deletionTimestamp="2026-12-26T10:00:00Z"),
        _pod("was-evicted", agent, 137, phase="Failed"),
        _pod("answers-by-now", agent, "CrashLoopBackOff", 1, then=True),
        _pod("connector-that-crashed", bridge, 137, 2, app="rag-mcp-ftp"),
        _pod("connector-that-crashed-before", bridge, "CrashLoopBackOff", 1, app="rag-mcp-ftp"),
        _pod("qdrant-0", "StatefulSet/qdrant", "CrashLoopBackOff", 1),
        _pod("ingest-x", "Job/ingest", "ImagePullBackOff"),
        _pod("by-hand", None, "ImagePullBackOff"),
        _pod("of-another-release", "ReplicaSet/their-agent-1", "ImagePullBackOff", app="rag-agent"),
    ]
    (tree[0] / "pods.json").write_text(json.dumps({"items": [
        *(_listed("Deployment", name, **ours) for name in failed), _listed("StatefulSet", "rag-feedback", **ours),
        _listed("StatefulSet", "qdrant", annotations={"meta.helm.sh/release-name": "qdrant"}), _listed("Deployment", "their-agent"),
        *(_listed("ReplicaSet", f"{name}-1", f"Deployment/{name}") for name in (*failed, "their-agent")), *left,
        *(_pod(f"{name}-x", f"ReplicaSet/{name}-1", *how, app=name, holds_up=name) for name, how in failed.items()),
        _pod("rag-feedback-0", "StatefulSet/rag-feedback", "PodInitializing", init="ImagePullBackOff", holds_up="rag-feedback")]}))
    result = _zos_deploy(tree, *FEEDBACK_ENV, *_gitlab_env(tree, splunk=True, TOOL_RESEARCH_AUDIT_SECRET=None), _verdicts(tree, *failed, reads=2))
    assert result.returncode == 0, result.stderr
    now = json.loads((tree[0] / "pods.json").read_text())["items"]
    assert [pod["metadata"]["name"] for pod in now if pod["kind"] == "Pod"] == [pod["metadata"]["name"] for pod in left]


def test_a_verdict_on_the_deploy_before_ends_no_wait_early_and_none_late(tree):
    """Here the wait for the connectors of a systems file."""
    _own_clock(tree)
    for script in ("systems_file.py", "models_file.py"):
        shutil.copy(REPO / "scripts/airgap" / script, tree[0] / "scripts/airgap")
    (tree[0] / "systems.yaml").write_text("""connectors:
  test: {systems: [SYST], groups: [zos-readers, docs-admins], user_secret: zos-read, token_secret: zos-bridge,
         ftp: {host: 192.0.2.44, passive_ports: 50000-50100, transport: plain, plain_accepted: true}}
""")
    replaced = dict.fromkeys(("ZOS_READ_SECRET", "ZOS_TOOL_GROUPS", "ZOS_BRIDGE_TOKEN_SECRET", "ZOS_READ_DATASET_ALLOWLIST", "ZOS_FTP_HOST",
                              "ZOS_FTP_PASSIVE_PORTS", "ZOS_FTP_TRANSPORT_MODE", "ZOS_FTP_PLAIN_ACCEPTED"), "")
    result = _zos_deploy(tree, _verdicts(tree, "rag-mcp-ftp-test", reads=999), ZOS_SYSTEMS_FILE="systems.yaml", **replaced)
    assert result.returncode != 0 and "z/OS connectors not Ready within 180s: rag-mcp-ftp-test;" in result.stderr
    assert 180 <= int((tree[0] / "clock").read_text()) - 1800000000 <= 185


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
    result = _rendered(tree, *extras)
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
    result = _rendered(tree, ("AIRGAP_ENV", str(path)), ("EMBED_BASE_URL", ""),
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


@pytest.mark.parametrize("key,secret", [('bad"key', "shared"), ("api-key", "")])
def test_invalid_shared_gateway_key_refuses_before_commands(tree, key, secret):
    result = _run(tree, ("GATEWAY_API_KEY_SECRET", secret), ("GATEWAY_API_KEY_SECRET_KEY", key))
    assert result.returncode != 0
    assert "GATEWAY_API_KEY_SECRET_KEY" in result.stderr
    assert not tree[1].exists()


# --------------------------------- Decoupled backends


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


def _routes_judged(tree, *env):
    """The Route exposure preflight, without the rest of a deploy."""
    return _part(tree, "resolve_deploy_inputs\nKC=kubectl\ncheck_route_exposure ''", *env)


@pytest.mark.parametrize("backend", ["rag-agent-pods", "qdrant", "qdrant-headless",
                                     "rag-feedback",    # whether or not it is enabled
                                     "rag-openwebui"])  # through its own Route only
def test_other_routes_to_a_protected_service_are_refused(tree, backend):
    """That deploy and validate ask before any change, front end on: the row "route-to-openwebui" of _PARITY_CASES."""
    r = _routes_judged(tree, ("ROUTES_FILE", _route_list(tree, _route("shortcut", to=backend, port="8080"))))
    assert r.returncode == 1
    assert "Route shortcut exposes a protected Service" in r.stderr


def test_a_route_to_the_agent_stops_the_deploy_before_any_change_and_shows_no_route_data(tree):
    route = _route("shortcut", to="docs-site", alternates=("rag-agent",))
    route["spec"]["tls"]["key"] = "PRIVATE-KEY-MATERIAL-DO-NOT-ECHO"
    r = _run(tree, ("ROUTES_FILE", _route_list(tree, route)))
    assert r.returncode != 0
    assert "Route shortcut exposes a protected Service" in r.stderr
    assert _mutations(tree) == []
    assert "PRIVATE-KEY" not in r.stdout + r.stderr + _helm_log(tree)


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


@pytest.mark.parametrize("front_end", [(), OWUI_ENV], ids=["front-end-off", "front-end-on"])
def test_another_owners_route_of_the_front_ends_name_is_refused(tree, front_end):
    """With the front end off, the deploy deletes the Route of this name."""
    set_openwebui_pin(tree[0], GOOD_PIN)
    route = _owui_route()
    ours = _routes_judged(tree, *front_end, ("ROUTES_FILE", _route_list(tree, route)))
    route["metadata"]["labels"] = {"app.kubernetes.io/managed-by": "other"}
    others = _routes_judged(tree, *front_end, ("ROUTES_FILE", _route_list(tree, route)))
    assert ours.returncode == 0, ours.stderr
    assert others.returncode == 1 and "Route exposure preflight refused" in others.stderr


def test_openwebui_enabled_deploy_renders_verifies_and_installs_the_pipe_and_the_prompts(tree):
    """Over a front end whose own Route no longer fits and whose old pod is still ending. With z/OS reads off by default, a
    ZOS_* variable of another tool in the shell is not ours and passes; a misspelt key of the reads refuses first."""
    root = tree[0]
    misspelt = _owui_deploy(tree, ("ZOS_FTP_HOSTIP", "192.0.2.44"))
    assert misspelt.returncode != 0
    assert "E_ZOS_UNKNOWN_KEY: unknown key ZOS_FTP_HOSTIP (did you mean ZOS_FTP_HOST_IP?)" in misspelt.stderr
    assert _mutations(tree) == []
    r = _owui_deploy(tree, ("OWUI_OLD_POD_S", "300"), ("OWUI_PROMPTS_EXEC_STDIN", str(root / "prompts-stdin.txt")),
                     ("ROUTES_FILE", _route_list(tree, _owui_route(termination="edge"))), ("ZOS_HOME", "/opt/zq"))
    assert r.returncode == 0, r.stderr
    # The old pod is still ending: the operator reads why nobody can log in, and for how long at most.
    assert r.stdout.count("==> Open WebUI: waiting for the old pod to end, at most 300 s: it may be finishing "
                          "answers. Nobody can log in until the new pod is ready.\n") == 1
    rendered = (root / "dist/agent-rendered.yaml").read_text()
    for name in ("Deployment", "Route", "NetworkPolicy", "ConfigMap"):
        assert re.search(rf"kind: {name}\n(?:.*\n){{0,3}}  name: rag-openwebui", rendered), name
    # Stored content: the Route carries the namespace CA read from the cluster.
    assert "U0VSVklDRS1DQQ==" in rendered and f'host: "{OWUI_HOST}"' in rendered
    assert "Route rag-openwebui verified" in r.stdout
    log = _helm_log(tree)
    assert log.index("delete\nroute.route.openshift.io/rag-openwebui") < log.index("upgrade") < log.index("deploy/rag-openwebui")
    # Each installer runs with the hashes of the repository's files, the prompts after the Pipe; the key reaches them on
    # stdin only, never argv or output.
    files = root / "charts" / "rosetta" / "files" / "openwebui"
    prompts, installer = (hashlib.sha256((files / name).read_bytes()).hexdigest() for name in ("prompts.json", "provision_prompts.py"))
    pipe_call = f"python3\n/opt/rosetta/openwebui/provision_pipe.py\n{hashlib.sha256(OWUI_PIPE.encode()).hexdigest()}"
    assert log.index(f"python3\n/opt/rosetta/openwebui/provision_prompts.py\n{prompts}\n{installer}") > log.index(pipe_call)
    assert (root / "exec-stdin.txt").read_text() == (root / "prompts-stdin.txt").read_text() == OWUI_ADMIN_KEY
    assert OWUI_ADMIN_KEY not in log and OWUI_ADMIN_KEY not in r.stdout + r.stderr
    assert "docs Pipe installed" in r.stdout and "shared prompts converged" in r.stdout
    assert "==> z/OS reads off (ZOS_READ_ENABLED=false)" in r.stdout
    assert "rag-mcp-ftp" not in rendered
    assert "zosRead" not in (root / "dist" / "rosetta-release-values.yaml").read_text()
    # One question alone in each run: whether a bridge that runs from before had its logon refused.
    assert log.count("app=rag-mcp-ftp") == 1
    log = log.replace("app=rag-mcp-ftp", "")
    assert "rag-mcp-ftp" not in log and "bridge-token" not in log and "pipe-secret" not in log
    assert "rag-group-statement" not in log  # with every live source off its Secret is not asked for


# Domain-qualified AD group names (tokenGroups claim): a shell would drop a backslash
# outside single quotes (DOMAIN\group -> DOMAINgroup), so the documented form in airgap.env is
# single-quoted, and Task, the mapper and Helm must keep it as is.
QUALIFIED_ROLES = {"OPENWEBUI_OIDC_ALLOWED_ROLES": "CORP\\docs-users,CORP\\docs-readers",
                   "OPENWEBUI_OIDC_ADMIN_ROLES": "CORP\\docs-admins"}
QUALIFIED_CLAIMS = {"OPENWEBUI_OIDC_GROUP_CLAIM": "groups", "OPENWEBUI_OIDC_ROLES_CLAIM": "groups"}


def _assert_the_front_end_has_the_qualified_roles(rendered):
    pod = rendered_env(rendered, "openwebui")
    assert {k: pod[k] for k in ("OAUTH_ALLOWED_ROLES", "OAUTH_ADMIN_ROLES", "OAUTH_ROLES_CLAIM",
                                "OAUTH_GROUP_CLAIM")} == {
        "OAUTH_ALLOWED_ROLES": "CORP\\docs-users,CORP\\docs-readers",
        "OAUTH_ADMIN_ROLES": "CORP\\docs-admins",
        "OAUTH_ROLES_CLAIM": "groups", "OAUTH_GROUP_CLAIM": "groups"}


@pytest.mark.parametrize("source", ["file", "environment"])
def test_openwebui_domain_qualified_roles_reach_the_pod_verbatim(tree, source):
    """As Task variables: the budget test's run through Task."""
    root, _log = tree
    env_file = root / "airgap.env"
    selected = {**QUALIFIED_ROLES, **QUALIFIED_CLAIMS}
    # The documented airgap.env form: one single-quoted value per line.
    env_file.write_text("".join(f"{k}='{v}'\n" for k, v in selected.items()) if source == "file" else "")
    given = selected if source == "environment" else dict.fromkeys(QUALIFIED_ROLES, "")
    result = _owui_deploy(tree, ("AIRGAP_ENV", str(env_file)), *given.items(), run=_rendered)
    assert result.returncode == 0, result.stderr
    _assert_the_front_end_has_the_qualified_roles((root / "dist/agent-rendered.yaml").read_text())


def test_a_settings_file_with_a_line_that_is_no_setting_refuses_the_deploy_before_mutation(tree):
    """What each form is refused for: test_airgap_operator_config."""
    env_file = tree[0] / "airgap.env"
    env_file.write_text("OPENWEBUI_OIDC_ADMIN_ROLES=CORP\\docs-admins\n")
    r = _owui_deploy(tree, ("AIRGAP_ENV", str(env_file)))
    assert r.returncode != 0
    assert "line 1, OPENWEBUI_OIDC_ADMIN_ROLES: has a backslash outside single quotes" in r.stderr
    assert "CORP" not in r.stderr  # the value is never printed
    assert not _helm_log(tree)


def test_a_deploy_without_authors_names_a_permission_for_api_keys_that_is_left(tree):
    """docs/deploy.md#site-tool-drafts-off: such a key then opens more than drafts. Never a refusal, and no word where there is none."""
    db = tree[0] / "webui.db"
    with contextlib.closing(sqlite3.connect(db)) as table:
        table.execute('CREATE TABLE "group" (name TEXT, permissions JSON)')
        table.executemany('INSERT INTO "group" VALUES (?, ?)', [("nobody's", None), ("empty", "null"), ("people", '{"features": {"api_keys": false}}')])
        table.commit()
        authors = ("SITE_TOOLS_ENABLED", "true"), ("SITE_TOOL_AUTHOR_GROUPS", "authors")

        def said(*more, held=str(db)):
            r = _part(tree, "resolve_deploy_inputs\nKC=kubectl\nnotice_openwebui_keys", ("OWUI_DB", held), *more)
            assert r.returncode == 0, r.stderr
            return "".join(line for line in r.stdout.splitlines(True) if "API keys" in line)
        assert said() == ""
        assert said(held=str(db) + "x").startswith("==> Notice: could not look whether a group")
        table.execute("""INSERT INTO "group" VALUES ('secret-name', '{"features": {"api_keys": true}}')""")
        table.commit()
        assert said().startswith("==> Notice: a group in Open WebUI has the permission for API keys") and "secret-name" not in said()
        assert said(*authors) == ""
        assert said(authors[1]) != ""  # author groups without the site's tools do nothing
    r = _owui_deploy(tree, ("OWUI_DB", str(db)))
    assert r.returncode == 0 and r.stdout.count("has the permission for API keys, and no authors") == 1


def test_openwebui_without_an_admin_key_says_that_pipe_and_prompts_are_not_installed(tree):
    """The Pipe of an earlier release goes on answering, so with the feedback service the notice says what that may miss."""
    r = _owui_deploy(tree, admin_key=False)
    assert r.returncode == 0, r.stderr
    with_feedback = _owui_deploy(tree, *FEEDBACK_ENV, admin_key=False, run=_pipe_step)
    assert with_feedback.returncode == 0, with_feedback.stderr
    for shown, feedback in ((r.stdout, False), (with_feedback.stdout, True)):
        assert "docs Pipe NOT installed" in shown and "goes on answering with it." in shown
        assert ("chats may not be saved in the feedback store" in shown) is feedback
    assert "shared prompts NOT provisioned" in r.stdout
    assert "waiting for the old pod" not in r.stdout  # it has ended already
    words = _helm_log(tree).split()   # the OpenObserve dashboard's in the agent, and a look at Open WebUI's groups
    assert [words[at + 1:at + 3] for at, word in enumerate(words) if word == "exec"] == [["-i", "deploy/rag-agent"], ["deploy/rag-openwebui", "-c"]]
    assert "provision_prompts.py" not in _helm_log(tree)


# Every file of ConfigMap rag-openwebui-pipe the deploy installs from. The kubelet swaps the
# projection at once, so one wait over all of them covers a prompts.json-only release that a
# Pipe-only wait would miss.
MOUNTED_FILES = ("docs_pipe.py", "provision_pipe.py", "prompts.json", "provision_prompts.py")


def _stale_mount(tree, *, stale_reads, wait="9", poll="1", stale_file="docs_pipe.py"):
    """The old release's Pipe files as the pod still sees them for `stale_reads`
    reads: `stale_file` differs from this release, the other one already matches."""
    _own_clock(tree)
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


def _pipe_step(tree, *env, then=""):
    """The step of a deploy that installs the Pipe, without the rest of it."""
    return _part(tree, "resolve_deploy_inputs\nKC=kubectl\nprovision_openwebui_pipe\n" + then, *env)


def _pipe_and_prompts_step(tree, *env):
    return _pipe_step(tree, *env, then="provision_openwebui_prompts")


def _mount_reads(tree):
    path = tree[0] / "mount-reads.txt"
    return int(path.read_text()) if path.exists() else 0


@pytest.mark.parametrize("stale_file", ["docs_pipe.py", "prompts.json"])
def test_openwebui_installs_wait_for_the_mount_to_catch_up(tree, stale_file):
    """After a Helm upgrade the kubelet can show the old files for tens of seconds (51 s observed in a rehearsal); the deploy
    must wait for the new ones, then install them, once and without a re-run, also when the prompts alone changed. Through
    deploy.sh: the deploy with goals."""
    r = _owui_deploy(tree, *_stale_mount(tree, stale_reads=2, stale_file=stale_file), run=_pipe_and_prompts_step)
    assert r.returncode == 0, r.stderr
    assert _mount_reads(tree) == 3
    assert "waiting for the Open WebUI pod to see the new docs Pipe" in r.stdout
    assert "docs Pipe installed" in r.stdout and "shared prompts converged" in r.stdout
    log = _helm_log(tree)
    last_read = log.rindex("exec\ndeploy/rag-openwebui")
    for installer in ("provision_pipe.py", "provision_prompts.py"):
        assert log.count("/opt/rosetta/openwebui/" + installer) == 1
        assert log.index("/opt/rosetta/openwebui/" + installer) > last_read


@pytest.mark.parametrize("stale_file", MOUNTED_FILES)
def test_openwebui_pipe_mount_that_never_catches_up_fails_without_installing(tree, stale_file):
    """The installers and the prompt file are mounted from the same ConfigMap: a
    stale one (the old release's checks or templates) is refused like a stale Pipe.
    That a refusal of this step fails the deploy is the test of the unreadable mount."""
    r = _owui_deploy(tree, *_stale_mount(tree, stale_reads=1000, wait="2", poll="1", stale_file=stale_file), run=_pipe_step)
    assert r.returncode == 1
    assert ("the Open WebUI pod still mounts docs Pipe or shared-prompt files that differ from "
            "this release after 2 s; nothing was installed. Wait a minute, then re-run airgap:deploy") in r.stderr
    assert _mount_reads(tree) >= 2
    assert "/opt/rosetta/openwebui/provision_pipe.py" not in _helm_log(tree)
    assert "/opt/rosetta/openwebui/provision_prompts.py" not in _helm_log(tree)
    assert "docs Pipe installed" not in r.stdout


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


@pytest.mark.parametrize("authors", [False, True])
def test_openwebui_pipe_mount_already_current_installs_without_waiting(tree, authors):
    """With authors of site tools the chart mounts the Pipe and the file for their drafts as one: both are waited for and installed."""
    mount, named = _stale_mount(tree, stale_reads=1000), ()
    pipe, drafts = (tree[0] / "charts/rosetta/files/openwebui" / name for name in ("docs_pipe.py", "docs_pipe_drafts.py"))
    (tree[0] / "stale-mount/docs_pipe.py").write_text(pipe.read_text() + (drafts.read_text() if authors else ""))
    if authors:
        named = (("SITE_TOOLS_ENABLED", "true"), ("TOOL_RESEARCH_ENABLED", "true"), ("TOOL_RESEARCH_TOOLS", "manuals_search"),
                 ("TOOL_RESEARCH_PIPE_SECRET", "tools-pipe"), ("TOOL_RESEARCH_AUDIT_SECRET", "tools-audit"), ("SITE_TOOL_AUTHOR_GROUPS", "team-a"))
    r = _owui_deploy(tree, *mount, *named, run=_pipe_step)
    assert r.returncode == 0, r.stderr
    installed = hashlib.sha256((tree[0] / "stale-mount/docs_pipe.py").read_bytes()).hexdigest()
    assert f"provision_pipe.py\n{installed}" in _helm_log(tree)
    assert _mount_reads(tree) == 1
    assert "waiting for the Open WebUI pod" not in r.stdout
    assert "docs Pipe installed" in r.stdout


def test_openwebui_installer_refusal_fails_the_deploy(tree):
    """That a refusal of this step fails the deploy: the test of the unreadable mount."""
    r = _owui_deploy(tree, ("OWUI_EXEC_FAIL", "1"), run=_pipe_step)
    assert r.returncode != 0
    assert "docs Pipe was not installed" in r.stderr


def test_openwebui_shared_prompt_refusal_fails_the_deploy_with_a_rerun_hint(tree):
    r = _owui_deploy(tree, ("OWUI_PROMPTS_EXEC_FAIL", "1"))
    assert r.returncode != 0
    assert "shared prompts were not provisioned" in r.stderr
    assert "re-run airgap:deploy" in r.stderr


def _route_after(tree, *env):
    return _part(tree, "resolve_deploy_inputs\nKC=kubectl\nverify_openwebui_route ''", *env)


def test_openwebui_route_not_converged_after_release_is_deleted_and_fails(tree):
    live = _write_json(tree, "owui-route.json", _owui_route(host="other.example"))
    r = _owui_deploy(tree, live=live)
    assert r.returncode != 0
    assert "Route rag-openwebui did not converge" in r.stderr
    log = _helm_log(tree)
    assert log.index("delete\nroute.route.openshift.io/rag-openwebui") > log.index("upgrade")
    stays = _owui_deploy(tree, ("DELETE_FAIL", "1"), live=live, run=_route_after)
    assert stays.returncode == 1 and "is not its contract AND could not be deleted: run 'kubectl -n ns delete" in stays.stderr


def test_another_owners_route_that_does_not_fit_is_left_alone_after_the_release(tree):
    """The same Route as above, but not ours: it is not deleted. That test shows when a deploy asks this."""
    route = _owui_route(host="other.example")
    route["metadata"]["labels"] = {"app.kubernetes.io/managed-by": "other"}
    r = _owui_deploy(tree, live=_write_json(tree, "owui-route.json", route), run=_route_after)
    assert r.returncode != 0 and "Route rag-openwebui ownership is not established" in r.stderr
    assert "delete" not in _helm_log(tree)


@pytest.mark.parametrize(("drift", "field"), [
    ({"port": "http"}, "port.targetPort"), ({"termination": "edge"}, "tls.termination"),
    ({"alternates": ("rag-agent",)}, "alternateBackends"), ({"host": "other.example"}, "host"),
    ({"insecure": "Allow"}, "tls.insecureEdgeTerminationPolicy"), ({"ca": "other"}, "tls.destinationCACertificate"),
])
def test_a_live_front_end_route_differs_by_each_field_of_its_contract(drift, field):
    check_route_exposure.verify_openwebui(_owui_route(), "ns", SERVICE_CA, OWUI_HOST)
    with pytest.raises(ValueError, match=f"differs from the reencrypt contract in: {re.escape(field)}$"):
        check_route_exposure.verify_openwebui(_owui_route(**drift), "ns", SERVICE_CA, OWUI_HOST)


@pytest.mark.parametrize(("spec", "said"), [
    ({"alternates": ("other",)}, "has alternateBackends"), ({"to": "rag-agent"}, "exposes a protected Service other than")])
def test_the_front_ends_route_leads_to_the_front_end_alone(spec, said):
    judged = lambda route: check_route_exposure.inventory(
        {"kind": "List", "items": [route]}, "ns", {"rag-agent"}, ("enabled", None, None))
    assert judged(_owui_route()) == "openwebui-route-present"
    with pytest.raises(ValueError, match=said):
        judged(_owui_route(**spec))


def test_a_qdrant_render_that_opens_the_store_or_the_node_is_refused():
    context = {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "runAsNonRoot": True,
               "capabilities": {"drop": ["ALL"]}}
    keys = [{"name": f"QDRANT__SERVICE__{name}", "valueFrom": {"secretKeyRef": {"name": "own", "key": key}}}
            for name, key in (("API_KEY", "api-key"), ("READ_ONLY_API_KEY", "read-only-api-key"))]

    def found(*env, **init):
        pod = {"containers": [{"name": "qdrant", "image": "r/q", "securityContext": context, "env": [*keys, *env]}],
               "initContainers": [{"image": "r/q", "securityContext": {**context, **init}}]}
        return check_qdrant_render.problems([{"kind": "StatefulSet", "spec": {"template": {"spec": pod}}}], "r/", "", "own")

    assert found() == []
    assert found({"name": keys[0]["name"], "value": ""}) == ["Qdrant does not read both keys from Secret own"]  # the later one wins
    assert found(privileged=True) == ["a container is privileged or may escalate"]


def test_openwebui_incompatible_owned_route_that_stays_stops_the_release(tree):
    routes = _route_list(tree, _owui_route(termination="edge"))
    stays = _owui_deploy(tree, ("ROUTES_FILE", routes), ("DELETE_FAIL", "1"))
    assert stays.returncode == 1 and "upgrade" not in _helm_log(tree)
    assert "cannot remove incompatible owned Route rag-openwebui before the release" in stays.stderr


def test_route_off_removal_failure_blocks_the_release(tree):
    routes = _route_list(tree, _route(port="http"))
    r = _run(tree, ("ROUTES_FILE", routes), ("DELETE_FAIL", "1"))
    assert r.returncode != 0
    assert "cannot remove the retired owned Route rag-agent before the release" in r.stderr
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize(("env", "message"), [
    (("ROUTES_READ_FAIL", "1"), "cannot list Routes in namespace 'ns'"),
    (("DISCOVERY_FAIL", "1"), "cannot discover the Route API"),
    ("not-json", "Route exposure preflight refused"), ("", "Route exposure preflight refused"),
    ('{"kind":"List","items":[{"kind":"Deployment"}]}', "Route exposure preflight refused"),
], ids=["routes-read-fail", "discovery-fail", "not-json", "empty", "not-a-route"])
def test_routes_that_cannot_be_judged_are_refused(tree, env, message):
    if isinstance(env, str):
        (tree[0] / "routes.json").write_text(env)
        env = ("ROUTES_FILE", str(tree[0] / "routes.json"))
    r = _routes_judged(tree, env)
    assert r.returncode == 1
    assert message in r.stderr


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


# --- The release origin and its anchor, through deploy.sh -------------------

_BOTH_ANCHORS = (("SNEAKERNET_TRUSTED_PUB", str(release_anchor())),
                 ("SNEAKERNET_GAP_TRUSTED_PUB", str(gap_release_anchor())))


def test_release_deploy_refuses_a_bundle_its_origin_anchor_did_not_sign(tree):
    """deploy.sh asks the checkout guard before any mutation. Which origin, signer and anchors the guard
    accepts, and that the next run then passes, is the matrix in test_airgap_validate_sh.py."""
    _release(tree, key=gap_release_key())
    refused = _run(tree, *_BOTH_ANCHORS, *_RELEASE_PATH)
    assert refused.returncode == 1
    assert ("bundle pubkey does not match SNEAKERNET_TRUSTED_PUB, the release trust anchor for the bundle's origin "
            "(upstream)") in refused.stderr
    assert _mutations(tree) == []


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
    done = _part(tree, "resolve_deploy_inputs", *_BOTH_ANCHORS, *_RELEASE_PATH, ("AIRGAP_ENV", str(folder / "airgap.env")))
    assert (done.returncode == 0) is (said is None), done.stderr
    if said:
        assert f"FAIL: E_SETTINGS_RELEASE: {folder}/release {said}" in done.stderr


# --- The gap release stage, enforced inside deploy.sh -------------------------
# A gap bundle deploys only as a declared rehearsal (judged by rehearse-check before any
# cluster call) or a promotion naming its release identity. tree/installed is the live workspace.

REH_NS, LIVE_NS = "rosetta-reh", "rosetta-prod"
REH_CTX, LIVE_CTX = "rehearsal-ctx", "live-ctx"
_FIXED_A, _FIXED_C = "sha256:" + "a" * 64, "sha256:" + "c" * 64
_REH_ENV = f"NAMESPACE='{REH_NS}'\nINTERNAL_REGISTRY='reg.internal'\n"
_LIVE_ENV = f"NAMESPACE='{LIVE_NS}'\nINTERNAL_REGISTRY='reg.live'\n"
_GAP_REFUSED = "FAIL: gap release rehearsal refused (the STOP line above names the reason); nothing was changed"


def _gap_release(tree, qdrant_digest=_FIXED_A, namespace=REH_NS, gap_tag=None, facts=()):
    """A verified gap bundle in the executing tree, its images loaded and running.
    `gap_tag` packs another signed bundle of the same code (another identity)."""
    root = tree[0]
    copy_gap_tools(root)
    write_git_identity_stub(root, IMAGE_SHA)
    lines = [f"sha: {IMAGE_SHA}", f"chart_sha256: {sha256_bytes(_chart(tree).read_bytes())}",
             f"qdrant_digest: {qdrant_digest}", *facts]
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


def _gap_env(tree):
    """The release path of a declared rehearsal: the target from the workspace's airgap.env (the fixture's
    process-env NAMESPACE/INTERNAL_REGISTRY are cleared), of the installed workspace, on the rehearsal
    cluster's login."""
    return (*_BOTH_ANCHORS, *_RELEASE_PATH, ("NAMESPACE", ""), ("INTERNAL_REGISTRY", ""),
            ("GAP_REHEARSAL_INSTALLED_WORKSPACE", str(tree[0] / "installed")),
            ("GAP_REHEARSAL_KUBE_CONTEXT", REH_CTX), ("FAKE_KUBE_CTX", REH_CTX),
            ("FAKE_KUBECONFIG_LOG", str(tree[0] / "kubeconfig.log")))


# The gap release stage as deploy.sh reaches it: the target resolved, the bundle's origin verified.
_STAGE = "resolve_aliases\nVERIFIED_RELEASE_ORIGIN=gap\ncheck_gap_release_stage dist/MANIFEST.txt\n"


def _stage_refused(tree, result, needle):
    assert result.returncode == 1, result.stdout + result.stderr
    assert needle in result.stderr, result.stderr
    assert "Traceback" not in result.stderr
    assert result.stderr.count("FAIL:") == 1
    assert "Gap release promotion" not in result.stdout
    assert _mutations_before_refusal(tree) == []


def _refused_before_any_cluster_write(tree, result, needle):
    assert result.returncode == 1, result.stdout + result.stderr
    assert needle in result.stderr, result.stderr
    assert "Traceback" not in result.stderr
    assert _mutations_before_refusal(tree) == []
    assert "upgrade" not in _helm_log(tree).split()
    assert not (tree[0] / "dist" / "agent-rendered.yaml").exists()


def test_gap_rehearsal_deploys_only_into_its_own_namespace(tree):
    """The control: the guard passes and every namespaced helm call names the rehearsal namespace. The same
    workspace undeclared is refused before any client call."""
    _rehearsal(tree)
    ok = _run(tree, *_gap_env(tree))
    assert ok.returncode == 0, ok.stderr
    assert f"==> Gap release rehearsal: namespace={REH_NS} registry=reg.internal context={REH_CTX}" in ok.stdout
    log = _helm_log(tree).split("\n")
    assert "upgrade" in log
    assert LIVE_NS not in log
    assert {log[i + 1] for i, arg in enumerate(log) if arg in ("-n", "--namespace")} == {REH_NS}
    # A rehearsal never records a promotion: undeclared, it stays refused.
    assert not (tree[0] / _MARKER).exists()
    tree[1].unlink()
    (tree[0] / "dist" / "agent-rendered.yaml").unlink()
    undeclared = _run(tree, *_BOTH_ANCHORS, *_RELEASE_PATH, ("NAMESPACE", ""), ("INTERNAL_REGISTRY", ""),
                      ("FAKE_KUBE_CTX", REH_CTX))
    _refused_before_any_cluster_write(tree, undeclared, "this checkout is a gap release (origin: gap)")
    assert undeclared.stderr.count("FAIL:") == 1
    assert _helm_log(tree) == "", "no client call before the stage is known"


@pytest.mark.parametrize("declared", ["", "export "], ids=["declared-in-airgap-env", "exported-from-airgap-env"])
def test_a_gap_release_without_a_declared_stage_is_refused_before_any_cluster_call(tree, declared):
    """Stage declarations are process-env only: a copied operator file never declares one
    (the pipeline path is in test_airgap_pipeline_sh)."""
    _rehearsal(tree)
    identity = release_identity(tree[0] / "dist")
    (tree[0] / "airgap.env").write_text(
        _REH_ENV + f"{declared}GAP_PROMOTE_IDENTITY='{identity}'\n"
        f"{declared}GAP_REHEARSAL_INSTALLED_WORKSPACE='{tree[0] / 'installed'}'\n"
        f"{declared}GAP_REHEARSAL_KUBE_CONTEXT='{REH_CTX}'\n")
    result = _part(tree, _STAGE, *_RELEASE_PATH, ("NAMESPACE", ""), ("INTERNAL_REGISTRY", ""),
                   ("FAKE_KUBE_CTX", REH_CTX))
    _stage_refused(tree, result, "this checkout is a gap release (origin: gap)")
    assert _helm_log(tree) == "", "no client call before the stage is known"
    declared_in_the_shell = _part(tree, _STAGE, *_gap_env(tree))
    assert declared_in_the_shell.returncode == 0, declared_in_the_shell.stderr
    one = "GAP_REHEARSAL_KUBE_CONTEXT" if declared else "GAP_REHEARSAL_INSTALLED_WORKSPACE"
    _stage_refused(tree, _part(tree, _STAGE, *_gap_env(tree), (one, "")), "this checkout is a gap release (origin: gap)")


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
        dry_opt = _part(tree, "resolve_deploy_inputs", ("AIRGAP_DRYRUN", "1"), *opt_out)
        assert dry_opt.returncode == 0, dry_opt.stderr
        assert "packed MANIFEST declares no release origin — read as upstream" in dry_opt.stderr
    # The same bundle with its origin line restored previews as before.
    _release(tree)
    ok = _part(tree, "resolve_deploy_inputs", ("AIRGAP_DRYRUN", "1"))
    assert ok.returncode == 0, ok.stderr


def _live_kubeconfig(tree):
    path = tree[0] / "live.kubeconfig"
    path.write_text(LIVE_CTX + "\n")
    return path


# What the deploy path's guard adds to rehearse-check, whose refusals of a target (test_gap_release.py) it shares.
# Each row: (rehearsal airgap.env, installed airgap.env, extra process env, the STOP reason).
_LIVE_TARGETS = {
    # Inside a stage an exported value cannot be told from an airgap.env one, so
    # the stage's own target must equal its workspace's airgap.env resolution.
    "live-namespace-in-process-env": (_REH_ENV, _LIVE_ENV, (("NAMESPACE", LIVE_NS),),
                                      "this stage's NAMESPACE differs from the rehearsal workspace's airgap.env"),
    "registry-in-process-env": (_REH_ENV, _LIVE_ENV, (("INTERNAL_REGISTRY", "reg.live"),),
                                "this stage's INTERNAL_REGISTRY differs from the rehearsal workspace's airgap.env"),
    "installed-namespace-unset": (_REH_ENV, "INTERNAL_REGISTRY='reg.live'\n", (),
                                  "NAMESPACE is not set for the installed workspace"),
    "helm-kubecontext-in-process-env": (_REH_ENV, _LIVE_ENV, (("HELM_KUBECONTEXT", LIVE_CTX),),
                                        "HELM_KUBECONTEXT names another context"),
    "kubeconfig-from-airgap-env": (_REH_ENV + "export KUBECONFIG='{kubeconfig}'\n", _LIVE_ENV, (),
                                   "GAP_REHEARSAL_KUBE_CONTEXT does not name the context"),
    "kc-in-process-env": (_REH_ENV, _LIVE_ENV, (("KC", "oc"),),
                          "this stage's KC differs from the rehearsal workspace's airgap.env"),
    "installed-is-not-a-workspace": (_REH_ENV, _LIVE_ENV, (("GAP_REHEARSAL_INSTALLED_WORKSPACE", "{root}/dist"),),
                                     "the installed workspace is not a release workspace"),
}


@pytest.mark.parametrize("case", list(_LIVE_TARGETS))
def test_gap_rehearsal_refuses_a_live_or_unset_target_before_any_cluster_write(tree, case):
    rehearsal_env, live_env, extra, needle = _LIVE_TARGETS[case]
    kubeconfig = _live_kubeconfig(tree)
    fill = {"kubeconfig": str(kubeconfig), "root": str(tree[0])}
    _rehearsal(tree, rehearsal_env.format(**fill), live_env)
    refused = _part(tree, _STAGE, *_gap_env(tree), *((k, v.format(**fill)) for k, v in extra))
    _stage_refused(tree, refused, needle)
    assert refused.stderr.rstrip().endswith(_GAP_REFUSED)
    assert refused.stderr.count("STOP:") == 1
    if case == "kubeconfig-from-airgap-env":
        # The guard asked the context with the KUBECONFIG airgap.env exports,
        # the one the deploy's kubectl and helm would use.
        assert f"KUBECONFIG={kubeconfig}" in (tree[0] / "kubeconfig.log").read_text().splitlines()
        # The next ordinary rehearsal run, with the target fixed, passes.
        (tree[0] / "airgap.env").write_text(_REH_ENV)
        fixed = _part(tree, _STAGE, *_gap_env(tree))
        assert fixed.returncode == 0, fixed.stderr


def test_gap_rehearsal_refuses_a_changed_fixed_tag_on_the_live_registry(tree):
    """load pushes third-party images under fixed tags: a changed one on the installed release's registry
    path changes what a restarted live pod pulls. Which spellings name the same registry is rehearse-check's."""
    _rehearsal(tree, f"NAMESPACE='{REH_NS}'\nINTERNAL_REGISTRY='reg.live'\n", qdrant_digest=_FIXED_C)
    _refused_before_any_cluster_write(tree, _run(tree, *_gap_env(tree)), "fixed-tag third-party image")
    assert "skopeo" not in _helm_log(tree), "refused before any registry read"


def test_gap_promotion_deploys_only_the_bundle_the_identity_names(tree):
    _gap_release(tree, namespace="ns")
    identity = release_identity(tree[0] / "dist")
    base = (*_BOTH_ANCHORS, *_RELEASE_PATH)
    wrong = _run(tree, *base, ("GAP_PROMOTE_IDENTITY", "0" * 64))
    _refused_before_any_cluster_write(tree, wrong, "GAP_PROMOTE_IDENTITY is not this bundle's release identity")
    short = _part(tree, _STAGE, *base, ("GAP_PROMOTE_IDENTITY", identity[:12]))
    _stage_refused(tree, short, "GAP_PROMOTE_IDENTITY is not this bundle's release identity")
    both = _part(tree, _STAGE, *base, ("GAP_PROMOTE_IDENTITY", identity),
                 ("GAP_REHEARSAL_INSTALLED_WORKSPACE", str(tree[0])), ("GAP_REHEARSAL_KUBE_CONTEXT", REH_CTX))
    _stage_refused(tree, both, "declares both a rehearsal and a promotion")
    ok = _part(tree, _STAGE, *base, ("GAP_PROMOTE_IDENTITY", identity))
    assert ok.returncode == 0, ok.stderr
    assert f"==> Gap release promotion: release identity {identity}" in ok.stdout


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
    """The runbook's promotion step, already done: the marker that a completed promotion deploy records."""
    _gap_release(tree, namespace="ns")
    identity = release_identity(tree[0] / "dist")
    record_gap_promotion(tree[0], identity, "ns", "reg.internal")
    return identity


def _copy_workspace(src, dest):
    shutil.copytree(src, dest, symlinks=True)
    return dest, dest / "helm-args.log"


def test_the_next_deploy_from_a_promoted_gap_workspace_runs_without_the_export(tree):
    """What the promotion's own deploy records: the release with everything on."""
    identity = _promoted(tree)
    marker = (tree[0] / _MARKER).read_bytes()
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
def test_a_promotion_marker_that_does_not_hold_is_refused_before_any_cluster_write(tree, case, tmp_path_factory):
    _promoted(tree)
    field = _MARKER_CASES[case]
    run_tree, extra = tree, ()
    marker = tree[0] / _MARKER
    text = marker.read_text()
    if case == "copied-workspace":
        run_tree = _copy_workspace(tree[0], tmp_path_factory.mktemp("away") / "workspace")
    elif case == "replaced-by-a-copy":
        moved = tmp_path_factory.mktemp("away") / "workspace"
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
    _stage_refused(run_tree, _part(run_tree, _STAGE, *extra), _marker_refused(field))
    assert _helm_log(run_tree) == "", "no client call before the stage is known"
    if case != "namespace-override":
        # The next ordinary operation: declaring the promotion again records it for
        # this workspace, bundle and target, and the run after it needs no export.
        again = _part(run_tree, _STAGE + "record_gap_promotion",
                      ("GAP_PROMOTE_IDENTITY", release_identity(run_tree[0] / "dist")))
        assert again.returncode == 0, again.stderr
        assert "==> Gap release promotion recorded in dist/gap-promotion.txt" in again.stdout
        assert not (run_tree[0] / _MARKER).is_symlink()
    after = _part(run_tree, _STAGE)  # at the recorded target
    assert after.returncode == 0, after.stderr
    assert "(recorded at promotion in dist/gap-promotion.txt)" in after.stdout


def test_a_promotion_marker_copied_into_a_rehearsal_workspace_never_skips_the_rehearsal_guard(tree, tmp_path_factory):
    """The identity names the bundle, not the workspace: a copied rehearsal workspace is refused
    undeclared, and a declared rehearsal there runs the rehearsal guard, never the marker."""
    live = tree[0]
    (live / "airgap.env").write_text("NAMESPACE='ns'\nINTERNAL_REGISTRY='reg.internal'\n")
    _promoted(tree)
    reh = _copy_workspace(live, tmp_path_factory.mktemp("rehearsal") / "workspace")
    on_file = (("NAMESPACE", ""), ("INTERNAL_REGISTRY", ""), ("FAKE_KUBE_CTX", REH_CTX))
    _stage_refused(reh, _part(reh, _STAGE, *on_file), _marker_refused("workspace"))
    assert _helm_log(reh) == ""
    declared = (*_gap_env(reh), ("GAP_REHEARSAL_INSTALLED_WORKSPACE", str(live)))
    guarded = _run(reh, *declared)
    _refused_before_any_cluster_write(reh, guarded, "the rehearsal deploy would target the installed release's namespace")
    assert guarded.stderr.rstrip().endswith(_GAP_REFUSED)
    # The next ordinary operation: the rehearsal, fixed in its own airgap.env.
    (reh[0] / "airgap.env").write_text(_REH_ENV)
    ok = _part(reh, _STAGE, *declared)
    assert ok.returncode == 0, ok.stderr
    assert f"==> Gap release rehearsal: namespace={REH_NS}" in ok.stdout
    assert "Gap release promotion" not in ok.stdout


def test_a_declaration_wins_over_a_valid_promotion_marker(tree):
    """With a valid marker, a wrong promotion identity is still refused and a declared
    rehearsal still runs the rehearsal guard (refusing the live namespace here)."""
    _promoted(tree)
    marker = (tree[0] / _MARKER).read_bytes()
    wrong = _part(tree, _STAGE, ("GAP_PROMOTE_IDENTITY", "0" * 64))
    _stage_refused(tree, wrong, "GAP_PROMOTE_IDENTITY is not this bundle's release identity")
    # The same target from airgap.env, so the marker alone would hold.
    (tree[0] / "airgap.env").write_text("NAMESPACE='ns'\nINTERNAL_REGISTRY='reg.internal'\n")
    installed_workspace(tree[0], "NAMESPACE='ns'\nINTERNAL_REGISTRY='reg.live'\n", f"qdrant_digest: {_FIXED_A}\n")
    rehearsal = _part(tree, _STAGE, *_gap_env(tree))
    _stage_refused(tree, rehearsal, "the rehearsal deploy would target the installed release's namespace")
    assert (tree[0] / _MARKER).read_bytes() == marker
    # The next ordinary operation, undeclared, runs as the recorded promotion.
    ok = _part(tree, _STAGE, ("NAMESPACE", ""), ("INTERNAL_REGISTRY", ""))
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
    ok = _part(tree, "resolve_deploy_inputs", *_BOTH_ANCHORS, *_RELEASE_PATH)
    assert ok.returncode == 0, ok.stderr
    assert "(recorded at promotion in dist/gap-promotion.txt)" in ok.stdout


def test_a_declared_promotion_whose_deploy_fails_records_nothing(tree):
    """Only a promotion deploy that completes its rollout records: one that fails after helm upgrade
    leaves the marker of the bundle promoted before as it was, which does not hold for this bundle."""
    _promoted(tree)
    old = (tree[0] / _MARKER).read_bytes()
    _gap_release(tree, namespace="ns", gap_tag="gap-release-2")
    _write_pods(tree, {role: "sha256:" + "9" * 64 for role in _load_all(tree)}, namespace="ns")
    failed = _promote(tree)
    assert failed.returncode != 0, failed.stdout
    assert "upgrade" in _helm_log(tree).split(), "the failure came after the cluster write"
    assert "recorded" not in failed.stdout
    assert (tree[0] / _MARKER).read_bytes() == old, "a failed promotion never refreshes the marker"
    tree[1].unlink()
    (tree[0] / "dist" / "agent-rendered.yaml").unlink()
    _refused_before_any_cluster_write(tree, _undeclared(tree), _marker_refused("release_identity"))
    # The next ordinary operation: the promotion, whose last step records it. A whole one: the release with everything on.
    identity = release_identity(tree[0] / "dist")
    ok = _part(tree, _STAGE + "record_gap_promotion", ("GAP_PROMOTE_IDENTITY", identity))
    assert ok.returncode == 0, ok.stderr
    assert "==> Gap release promotion recorded in dist/gap-promotion.txt" in ok.stdout
    assert f"release_identity: {identity}" in (tree[0] / _MARKER).read_text()


def test_a_directory_at_the_marker_path_is_never_reported_as_recorded(tree):
    """mv onto a directory would move the marker into it. The completed promotion warns as for any
    write failure, records nothing, and the next undeclared run is refused (file differs)."""
    _gap_release(tree, namespace="ns")
    promotion = ("GAP_PROMOTE_IDENTITY", release_identity(tree[0] / "dist"))
    blocker = tree[0] / _MARKER
    blocker.mkdir(parents=True)
    done = _part(tree, _STAGE + "record_gap_promotion", promotion)
    assert done.returncode == 0, done.stderr
    assert "recorded" not in done.stdout
    assert ("WARNING: the promotion deploy completed, but dist/gap-promotion.txt could not be written; "
            "later stages from this workspace still need GAP_PROMOTE_IDENTITY") in done.stderr
    assert blocker.is_dir() and list(blocker.iterdir()) == []
    assert [p.name for p in blocker.parent.iterdir() if ".tmp." in p.name] == []
    _stage_refused(tree, _part(tree, _STAGE), _marker_refused("file"))
    # The next ordinary operation: with the directory gone, the promotion records it.
    blocker.rmdir()
    ok = _part(tree, _STAGE + "record_gap_promotion", promotion)
    assert ok.returncode == 0, ok.stderr
    assert "==> Gap release promotion recorded in dist/gap-promotion.txt" in ok.stdout
    assert blocker.is_file()


def test_a_dry_run_promotion_records_nothing_and_a_dry_run_reads_a_recorded_one(tree):
    _gap_release(tree, namespace="ns")
    dry = (*_RELEASE_PATH, ("AIRGAP_DRYRUN", "1"))
    promote = _STAGE + "record_gap_promotion"
    preview = _part(tree, promote, *dry, ("GAP_PROMOTE_IDENTITY", release_identity(tree[0] / "dist")))
    assert preview.returncode == 0, preview.stderr
    assert not (tree[0] / _MARKER).exists(), "a preview mutates nothing"
    assert "recorded" not in preview.stdout
    _stage_refused(tree, _part(tree, _STAGE, *dry), "this checkout is a gap release (origin: gap)")
    identity = _promoted(tree)
    ok = _part(tree, _STAGE, *dry)
    assert ok.returncode == 0, ok.stderr
    assert (f"==> Gap release promotion: release identity {identity} (recorded at promotion in "
            "dist/gap-promotion.txt)") in ok.stdout
    # A declared dry-run of another bundle never refreshes the recorded marker.
    old = (tree[0] / _MARKER).read_bytes()
    _gap_release(tree, namespace="ns", gap_tag="gap-release-2")
    preview_b = _part(tree, promote, *dry, ("GAP_PROMOTE_IDENTITY", release_identity(tree[0] / "dist")))
    assert preview_b.returncode == 0, preview_b.stderr
    assert (tree[0] / _MARKER).read_bytes() == old


def test_gap_rehearsal_dry_run_refuses_the_live_namespace(tree):
    """A dry-run of a rehearsal workspace whose airgap.env names the live
    namespace is refused and never prints `helm upgrade -n <live>`."""
    _rehearsal(tree, f"NAMESPACE='{LIVE_NS}'\nINTERNAL_REGISTRY='reg.internal'\n")
    dry = (*_gap_env(tree), ("AIRGAP_DRYRUN", "1"))
    refused = _run(tree, *dry)
    assert refused.returncode == 1
    assert "the rehearsal deploy would target the installed release's namespace" in refused.stderr
    assert f"-n {LIVE_NS}" not in refused.stdout and "helm upgrade" not in refused.stdout
    (tree[0] / "airgap.env").write_text(_REH_ENV)
    ok = _run(tree, *dry)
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
    path_env = _RELEASE_PATH if path == "upstream-release" else (("AIRGAP_DRYRUN", "1"),)
    result = _part(tree, "resolve_deploy_inputs\nrecord_gap_promotion", *path_env, *stage)
    assert result.returncode == 0, result.stderr
    assert (tree[0] / _MARKER).read_text() == "stale\n"
    assert "promotion marker" not in result.stdout + result.stderr
    assert not marker.exists()
    assert "current-context" not in _helm_log(tree)
    assert "Gap release" not in result.stdout + result.stderr


def test_manifest_without_config_digests_refuses_before_any_mutation(tree):
    _manifest(tree, sha256_bytes(_chart(tree).read_bytes()), config_digests=False)
    _load_all(tree)
    result = _images_read_back(tree)
    assert result.returncode != 0
    assert "has no qdrant_config_digest" in result.stderr


def test_running_pod_with_different_digest_fails_after_rollout(tree):
    digests = _release(tree)
    _write_pods(tree, digests, qdrant="sha256:" + "9" * 64)
    result = _run(tree)
    assert result.returncode != 0
    assert "pod qdrant-0 container qdrant runs sha256:" + "9" * 64 in result.stderr
    assert "running pods do not use the verified registry images" in result.stderr
    assert "upgrade" in _helm_log(tree)


_AND_WHAT_RUNS = "KC=kubectl\nverify_running_images $RUNNING_IMAGES"


def _agent_pod(document):
    return next(item for item in document["items"] if item["kind"] == "Pod" and item["metadata"]["name"] == "agent-0")


def test_missing_running_pod_for_verified_image_fails(tree):
    digests = _release(tree)
    _write_pods(tree, digests, agent=None)
    result = _images_read_back(tree, then=_AND_WHAT_RUNS)
    assert result.returncode != 0
    assert "Deployment rag-agent has 0 current pods, expected 1" in result.stderr


def test_release_identity_wrong_target_repository_cannot_use_diagnostic_pod(tree):
    _release(tree)
    path = tree[0] / "pods.json"
    document = json.loads(path.read_text())
    target = _agent_pod(document)
    extra = json.loads(json.dumps(target))
    extra["metadata"].update(name="diagnostic", ownerReferences=[
        {"kind": "Job", "uid": "diagnostic-job", "controller": True}])
    document["items"].append(extra)
    target["spec"] = {"containers": [{"name": "agent", "image": "reg.internal/other:tag"}]}
    path.write_text(json.dumps(document))
    result = _images_read_back(tree, then=_AND_WHAT_RUNS)
    assert result.returncode != 0
    assert "pod agent-0 container agent has an unexpected repository" in result.stderr


def test_release_identity_requires_status_on_each_target_replica(tree):
    _release(tree)
    path = tree[0] / "pods.json"
    document = json.loads(path.read_text())
    target = next(item for item in document["items"] if item.get("kind") == "Pod" and item["metadata"]["name"] == "qdrant-2")
    target["status"]["containerStatuses"] = []
    path.write_text(json.dumps(document))
    result = _images_read_back(tree, then=_AND_WHAT_RUNS)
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
    """That a refused Route stops the deploy before any change: the test of a Route to the agent."""
    route = _route(port="http", termination="edge")
    route["metadata"].update(meta)
    result = _routes_judged(tree, ("ROUTES_FILE", _route_list(tree, route)))
    assert result.returncode == 1 and "Route exposure preflight refused" in result.stderr
    assert "delete" not in _helm_log(tree)


@pytest.mark.parametrize("malformed", ["layer-digest", "index"])
def test_deploy_registry_structure_is_validated_before_mutation(tree, malformed):
    _release(tree)
    manifest = json.loads(_image_manifest("agent"))
    if malformed == "layer-digest":
        manifest["layers"][0]["digest"] = "not-a-digest"
    else:
        manifest["manifests"] = []
    _put_registry(tree, "agent", json.dumps(manifest).encode())
    result = _images_read_back(tree)
    assert result.returncode != 0
    assert "not a single-image manifest" in result.stderr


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


def _live(obj, **meta):
    api, kind, name = obj
    return {"apiVersion": api, "kind": kind, "metadata": {"name": name, "namespace": "ns", **meta}}


def _live_inventory(tree, objects, **meta):
    return _write_json(tree, "existing.json", {"apiVersion": "v1", "kind": "List",
                                               "items": [_live(obj, **meta) for obj in objects]})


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


@pytest.mark.parametrize("problem", ["wrong-digest", "missing-pod"])
def test_feedback_pod_with_another_image_or_no_pod_fails_after_rollout(tree, problem):
    digests = _release(tree)
    if problem == "wrong-digest":
        _write_feedback_pod(tree, "sha256:" + "9" * 64)
    else:
        _write_feedback_pod(tree, digests["agent"], replicas=0)
    r = _images_read_back(tree, *FEEDBACK_ENV, then=_AND_WHAT_RUNS)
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


# --- Stored-layout preflight before any cluster change ----------------------


@pytest.fixture
def qdrant():
    fake = FakeQdrant()
    yield fake
    fake.close()


def _layout_env(qdrant, *extra):
    return (("FAKE_QDRANT_URL", qdrant.url), ("FAKE_READ_KEY", FakeQdrant.READ_KEY), *extra)


def _layout_judged(tree, *env):
    """The stored-layout check and what deploy.sh makes of its answer, without the rest of a deploy. That a deploy asks it before
    any change: the plain collection and the generation built under other rules."""
    return _part(tree, "resolve_deploy_inputs\nresolve_qdrant_release_inputs\nKC=kubectl\nmkdir -p dist\n"
                 "check_stored_layout\nrefuse_rules_change dist", *env)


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


def test_alias_published_layout_passes_deploys_and_clears_an_earlier_refusal_record(tree, qdrant):
    """Built under these rules, with these embedding settings."""
    recorded = tree[0] / "dist" / "stored-rules-changed"
    recorded.parent.mkdir()
    recorded.write_text("mainframe_manuals__genA\n")
    _bound_alias(qdrant)
    _built_with(qdrant, "mainframe_manuals__gen1")
    result = _run(tree, *_layout_env(qdrant))
    assert result.returncode == 0, result.stderr
    assert "Stored layout: mainframe_manuals is an alias" in result.stdout
    assert "upgrade" in _helm_log(tree)
    assert not recorded.exists()


@pytest.mark.parametrize("build_first", [False, True], ids=["deploy", "the-pipeline-that-builds-first"])
def test_a_generation_built_under_other_rules_refuses_before_any_mutation(tree, qdrant, build_first):
    """This release's agent would refuse the live generation and the rollout would stall while the
    earlier pods answer: deploy refuses first, names the pipeline's build-first order, and records
    the live generation for pipeline.sh. For a pipeline that has all it needs it is a step, not a FAIL."""
    _bound_alias(qdrant, rules="0123456789abcdef", gen="mainframe_manuals__genA")
    result = (_layout_judged(tree, *_layout_env(qdrant), ("ROSETTA_BUILD_FIRST", "1")) if build_first
              else _run(tree, *_layout_env(qdrant)))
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


def _built_with(qdrant, gen, **built):
    """The embedding settings of _env in the representation manifest of `gen`, but for `built`."""
    points = qdrant.collections[gen + "__completions"]["points"].values()
    next(p["payload"]["manifest"] for p in points if "manifest" in p["payload"]).update(
        {"embed_model": "embed", "embed_model_revision": "rev-1", "dense_dim": 64, **built})


@pytest.mark.parametrize(("key", "built"), [
    ("EMBED_MODEL", {"embed_model": "another"}), ("EMBED_MODEL_REVISION", {"embed_model_revision": "rev-0"}),
    ("DENSE_DIM", {"dense_dim": 128})])
def test_a_generation_built_with_another_embedding_setting_refuses_before_any_mutation(tree, qdrant, key, built):
    """The same rules, another model, revision or dimension: named by its key, before any change.
    Equal values deploy: the test of the alias that passes."""
    _bound_alias(qdrant, gen="mainframe_manuals__genA")
    _built_with(qdrant, "mainframe_manuals__genA", **built)
    result = _layout_judged(tree, *_layout_env(qdrant))
    assert result.returncode != 0
    assert (f"FAIL: E_EMBEDDING_CHANGED: the live generation mainframe_manuals__genA was built with another value of "
            f"{key} than airgap.env has") in result.stderr
    # The pipeline builds first on this record, as after a rules change.
    assert (tree[0] / "dist" / "stored-rules-changed").read_text() == "mainframe_manuals__genA\n"


def _lock_calls(tree):
    log = tree[0] / "bin" / "kubectl.lock"
    return log.read_text().split() if log.exists() else []


@pytest.mark.parametrize(("env", "said", "whole"), [
    ({"LOCK_HELD": "airgap:ingest|ann|other-host|7|2026-01-02T03:04:05Z"},
     ("E_CHANGE_RUNNING: airgap:ingest holds namespace ns since 2026-01-02T03:04:05Z (by ann on other-host, process 7). "
      "airgap:deploy changed nothing. Look on that host whether it still runs."), True),
    ({"LOCK_HELD": "airgap:deploy|ann|HERE|999999999|2026-01-02T03:04:05Z"}, "That process is gone from this host", False),
    ({"LOCK_HELD": "airgap:deploy|ann|HERE|1|2026-01-02T03:04:05Z"}, "That process exists on this host: wait for it.", False),
    ({"INGEST_JOB": "0a1b-2c||"}, "E_INGEST_RUNNING: job/ingest in namespace ns has not finished", False),
    ({"HELM_PENDING": "sh.helm.release.v1.qdrant.v7 "},
     "E_HELM_PENDING: Helm's record sh.helm.release.v1.qdrant.v7 says that an earlier deploy never ended", True),
    ({"ROSETTA_CHANGE_LOCK": "mine", "LOCK_UID": "another"}, "E_CHANGE_LOCK_LOST", False),
], ids=["held", "stale", "alive", "ingest", "helm-pending", "lost"])
def test_another_change_in_the_namespace_stops_the_deploy_before_any_mutation(tree, env, said, whole):
    """Through deploy.sh the held lock and Helm's record; for the others the lock's own function."""
    env = {key: value.replace("HERE", os.uname().nodename) for key, value in env.items()}
    result = _run(tree, *env.items()) if whole else _part(
        tree, "resolve_deploy_inputs\nKC=kubectl\ntake_change_lock airgap:deploy", *env.items())
    assert result.returncode == 1
    assert said in result.stderr
    if "LOCK_HELD" in env:
        assert result.stderr.rstrip().endswith("-n ns delete configmap rosetta-change-lock")
    assert _mutations(tree) == []
    # Another's lock is never removed, an own one always.
    assert _lock_calls(tree) == {"INGEST_JOB": ["take", "release"], "LOCK_HELD": ["take"]}.get(next(iter(env)), [])
    if "INGEST_JOB" in env:  # the pipeline ends in a deploy: it asks the same
        script = (". scripts/airgap/common.sh; . scripts/airgap/one_shot_job.sh; . scripts/airgap/change_lock.sh\n"
                  "KC=kubectl; NAMESPACE=ns; take_change_lock airgap:pipeline")
        asked = subprocess.run(["sh", "-c", script, str(tree[0] / "scripts/airgap/x.sh")], cwd=tree[0], text=True,
                               env={"PATH": system_path(tree[0] / "bin"), "HELM_LOG": str(tree[1]), **env},
                               capture_output=True, check=False)
        assert asked.returncode == 1 and said in asked.stderr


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
    result = _layout_judged(tree, *_layout_env(qdrant))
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
    result = _layout_judged(tree, *_layout_env(qdrant))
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
    result = _layout_judged(tree, *_layout_env(qdrant))
    assert result.returncode != 0
    assert "INGEST_REINGEST=true, CORPUS_PVC and INGEST_TIMEOUT=86400" in result.stderr
    assert "forward" not in result.stderr
    _first_mutation_free(tree)
    assert _mutations(tree) == []


def test_a_generation_without_a_readable_manifest_refuses(tree, qdrant):
    _bound_alias(qdrant, manifest=False)
    result = _layout_judged(tree, *_layout_env(qdrant))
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
    result = _layout_judged(tree, *_layout_env(qdrant))
    assert result.returncode != 0
    assert "E_UNBOUND_PUBLICATION" in result.stderr
    assert _mutations(tree) == []


def test_an_empty_store_and_a_statefulset_of_the_default_sizes_pass(tree, qdrant):
    """A first install passes both checks: the deploy with nothing optional on."""
    empty = _layout_judged(tree, *_layout_env(qdrant))
    assert empty.returncode == 0, empty.stderr
    assert "no corpus collection yet" in empty.stdout
    sizes = _sizes_judged(tree, *_live_statefulset(tree))
    assert sizes.returncode == 0, sizes.stderr


@pytest.mark.parametrize("failure", ["aliases", "exec", "statefulset"])
def test_unreadable_layout_refuses_rather_than_passes(tree, qdrant, failure):
    qdrant.add_collection("mainframe_manuals", [{"id": 1, "vector": {"dense": [0.0] * 4}}])
    extra = {"aliases": (), "exec": (("EXEC_FAIL", "1"),), "statefulset": (("STS_FAIL", "1"),)}[failure]
    if failure == "aliases":
        qdrant.faults["aliases_get"] = 5
    result = _layout_judged(tree, *_layout_env(qdrant, *extra))
    assert result.returncode != 0
    assert "E_LAYOUT_UNVERIFIED" in result.stderr
    assert "i/o timeout" not in result.stderr and "container not found" not in result.stderr
    assert _mutations(tree) == []


def test_rolled_back_layout_refuses_naming_the_last_release_with_the_migration(tree, qdrant):
    qdrant.add_collection("mainframe_manuals_d53595e_keep", [{"id": 1, "vector": {"dense": [0.0] * 4}}])
    qdrant.aliases["mainframe_manuals"] = "mainframe_manuals_d53595e_keep"
    result = _layout_judged(tree, *_layout_env(qdrant))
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

    r = _rendered(tree)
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

    r = _rendered(tree, *AGENT_SIZING.items())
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


def _sizes_judged(tree, *env):
    """The volume size check without the rest of a deploy. That deploy and validate ask it before any change: the row
    "qdrant-volume-size" of _PARITY_CASES."""
    return _part(tree, "resolve_deploy_inputs\nresolve_qdrant_release_inputs\nKC=kubectl\nmkdir -p dist\ncheck_qdrant_volume_sizes dist",
                 *env)


def test_a_changed_qdrant_volume_size_is_refused_before_any_change(tree):
    r = _sizes_judged(tree, *_live_statefulset(tree, data="40Gi", snapshots="60Gi"), ("QDRANT_DATA_SIZE", "50Gi"),
                      ("QDRANT_SNAPSHOT_SIZE", "60Gi"))
    assert r.returncode != 0
    assert "QDRANT_DATA_SIZE" in r.stderr and "immutable" in r.stderr
    assert "QDRANT_SNAPSHOT_SIZE" not in r.stderr, "only the mismatching volume is named"
    assert "50Gi" not in r.stderr and "40Gi" not in r.stderr


def test_default_sizes_against_a_site_sized_statefulset_are_refused(tree):
    """Forgetting the keys on a later upgrade must not fall back to 500Gi silently."""
    r = _sizes_judged(tree, *_live_statefulset(tree, data="40Gi", snapshots="60Gi"))
    assert r.returncode != 0
    assert "QDRANT_DATA_SIZE" in r.stderr and "QDRANT_SNAPSHOT_SIZE" in r.stderr


def test_equal_sizes_in_another_unit_pass(tree):
    r = _sizes_judged(tree, *_live_statefulset(tree, data="40Gi", snapshots="61440Mi"), ("QDRANT_DATA_SIZE", "40960Mi"),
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


def test_an_unreadable_statefulset_is_refused(tree):
    r = _sizes_judged(tree, ("LIVE_STS_FAIL", "1"))
    assert r.returncode != 0
    assert "cannot read the existing Qdrant StatefulSet" in r.stderr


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
    result = _layout_judged(tree, ("QDRANT_RELEASE", release))
    assert f"statefulset/{name}" in _helm_log(tree).split("\n")
    assert result.returncode == 0, result.stderr


def test_a_release_named_qdrant_is_checked_under_the_chart_fullname(tree):
    """d53595e shape: the release name contains "qdrant", so the chart names the
    StatefulSet after the release alone (not `<release>-qdrant`). Sizes differ: refused."""
    r = _sizes_judged(tree, ("QDRANT_RELEASE", "qdrant"), *_live_statefulset(tree, data="40Gi", snapshots="60Gi", name="qdrant"))
    assert r.returncode != 0
    assert "QDRANT_DATA_SIZE" in r.stderr and "immutable" in r.stderr


def test_another_release_name_resolves_its_own_statefulset_name(tree):
    r = _sizes_judged(tree, ("QDRANT_RELEASE", "vec"), *_live_statefulset(tree, data="40Gi", snapshots="60Gi", name="vec-qdrant"))
    assert r.returncode != 0 and "immutable" in r.stderr


def test_layout_preflight_refuses_a_release_without_its_statefulset(tree):
    """Same fresh-install rule as the volume-size check: a Helm release record
    without its StatefulSet is not a fresh install."""
    result = _layout_judged(tree, ("HELM_RELEASE_SECRET", "qdrant"))
    assert result.returncode != 0
    assert "E_LAYOUT_UNVERIFIED" in result.stderr and "StatefulSet was not found" in result.stderr
    assert _mutations(tree) == []


# --- What a release may take over or delete ----------------------------------
# check_app_ownership.check judges the live objects. The row "app-ownership" of _PARITY_CASES shows that validate and
# deploy ask it about the rendered objects before any change; test_a_retired_object_of_another_owner_… about the retired ones.

_ANOTHER_OWNER = {
    "release": ({"annotations": {"meta.helm.sh/release-name": "other"}}, "belongs to another Helm release"),
    "namespace": ({"annotations": {"meta.helm.sh/release-namespace": "elsewhere"}}, "belongs to another Helm namespace"),
    "controller": ({"ownerReferences": [{"name": "operator"}]}, "has a controller owner"),
    "manager": ({"labels": {"app.kubernetes.io/managed-by": "other"}}, "has another deployment manager"),
}
# The objects of retired releases, all that a deploy deletes: never a claim.
_RETIRED_OBJECTS = {
    ("apps/v1", "Deployment", "jaeger"), ("v1", "Service", "jaeger"), ("v1", "ConfigMap", "jaeger-config"),
    ("v1", "ServiceAccount", "rag-agent"), ("route.openshift.io/v1", "Route", "rag-agent"),
    ("monitoring.coreos.com/v1", "ServiceMonitor", "rag-agent"),
}


def _judged(obj, disabled=False, **meta):
    """Why the release may not take over (or, disabled, delete) this live object; None when it may."""
    try:
        check_app_ownership.check(_live(obj, **meta), "ns", disabled=disabled)
    except check_app_ownership.Refused as refusal:
        return str(refusal)


@pytest.mark.parametrize(("marks", "reason"), _ANOTHER_OWNER.values(), ids=list(_ANOTHER_OWNER))
def test_no_object_of_another_owner_is_taken_over_or_deleted(marks, reason):
    taken = [obj for obj in check_app_ownership.ALLOWED if reason not in (_judged(obj, **marks) or "")]
    deleted = [obj for obj in _RETIRED_OBJECTS if reason not in (_judged(obj, disabled=True, **marks) or "")]
    assert (taken, deleted) == ([], [])


def test_a_release_takes_over_listed_names_only_and_deletes_retired_ones_only():
    listed = check_app_ownership.ALLOWED
    assert [obj for obj in listed if _judged(obj) or _judged(obj, **HELM_OWNED)] == [], "the old renderer's, or ours"
    unlisted = "unexpected application resource inventory"
    assert [obj for obj in listed if unlisted not in (_judged((*obj[:2], obj[2] + ".old")) or "")] == []
    assert [obj for obj in listed if unlisted not in (_judged(obj, namespace="elsewhere") or "")] == []
    assert {obj for obj in listed if _judged(obj, disabled=True) is None} == _RETIRED_OBJECTS


def _idp_ca(tree):
    """A real self-signed CA certificate (map_values loads every PEM block)."""
    key, crt = tree[0] / "idp-ca.key", tree[0] / "idp-ca.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=idp-ca", "-keyout", str(key), "-out", str(crt)],
                   check=True, capture_output=True)
    return str(crt)


def test_next_deploy_adopts_every_object_the_full_render_created(tree):
    """With every optional part on: an object missing from check_app_ownership.ALLOWED refuses every second deploy."""
    extra = (*_gitlab_env(tree, splunk=True, TOOL_RESEARCH_AUDIT_SECRET=None), ("OPENWEBUI_IDP_CA_FILE", _idp_ca(tree)), *FEEDBACK_ENV,
             ("METRICS_ENABLED", "true"), ("SITE_EVAL_ENABLED", "true"))
    first = _zos_deploy(tree, *extra, run=_rendered)
    assert first.returncode == 0, first.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    objects = [(d["apiVersion"], d["kind"], d["metadata"]["name"]) for d in yaml.safe_load_all(rendered) if d]
    # z/OS reads close the scrape, so these two are not rendered here: a release without the reads left them.
    objects += [("monitoring.coreos.com/v1", "ServiceMonitor", name) for name in ("rag-agent", "rag-feedback")]
    assert {*OPENOBSERVE_OBJECTS, *FEEDBACK_OBJECTS, *SPLUNK_OBJECTS, *GITLAB_OBJECTS, *ZOS_OBJECTS,
            ("networking.k8s.io/v1", "NetworkPolicy", "rag-agent-ingress"),
            ("networking.k8s.io/v1", "NetworkPolicy", "rag-qdrant-ingress"), ("batch/v1", "CronJob", "rag-site-eval"),
            *(("v1", "ConfigMap", f"rag-openwebui-{part}") for part in ("proxy", "idp-ca", "pipe"))} <= set(objects)
    second = _zos_deploy(tree, *extra, ("OWNERSHIP_FILE", _live_inventory(tree, objects, **HELM_OWNED)))
    assert second.returncode == 0, second.stderr
    assert {"upgrade", "--take-ownership", "--server-side=false"} <= set(_helm_log(tree).split())


def test_ownership_refusal_names_only_a_valid_identity_and_never_values():
    """The refusal names apiVersion, kind and name when they look like
    Kubernetes identities; anything else prints <invalid>, and annotation,
    label and data values never reach the output."""
    def refuse(item):
        r = subprocess.run([sys.executable, str(REPO / "scripts/airgap/check_app_ownership.py"), "ns"],
                           input=json.dumps(item), capture_output=True, text=True, check=False)
        assert r.returncode == 1
        return r.stderr

    unlisted = refuse({**_live(("v1", "ConfigMap", "site-config")), "data": {"token": "data-value-xyz"}})
    assert "(unexpected application resource inventory: v1 ConfigMap/site-config)" in unlisted
    assert "data-value-xyz" not in unlisted
    foreign = refuse(_live(("v1", "ConfigMap", "rag-openwebui-proxy"),
                           annotations={"meta.helm.sh/release-name": "annotation-xyz"}))
    assert "v1 ConfigMap/rag-openwebui-proxy" in foreign and "annotation-xyz" not in foreign
    forged = refuse(_live(("v1", "ConfigMap", "x\nFAIL: forged line")))
    assert "v1 ConfigMap/<invalid>" in forged and "forged line" not in forged
    # An inventory that is none refuses too.
    assert "FAIL: application ownership preflight refused; inspect" in refuse({"kind": "List"})



# ------------------------------------------- Splunk gateway (ADR-0015)

SPLUNK_TOKEN = "Zz9_-" * 8
GITLAB_TOKEN = "glpat-Gt4_" * 4
TOOLS_ENTRY_SECRET = "Te9_-" * 9  # the tool-research entry's own secret (Secret tools-pipe): another 45
TOOLS_GITLAB_AGENT = "Ga7_-" * 8  # the agent's own secret at a gateway
_AGENT_ASKS = {
    "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit",
    "FAKE_ENTRY_SECRET_B64": b64(TOOLS_ENTRY_SECRET), "FAKE_AGENT_SECRET_B64": b64(TOOLS_GITLAB_AGENT)}
_SPLUNK_LISTED = {
    "TOOL_RESEARCH_TOOLS": "splunk_search", "TOOL_RESEARCH_SPLUNK_SECRET": "tools-splunk",
    "TOOL_RESEARCH_SPLUNK_SMF30": ("index=main,sourcetype=st:a,retention_days=30,job=F2,step=F2,procstep=F2,"
                                   "program=F2,completion=F2,abend=F2,subtype=F2"),
    "TOOL_RESEARCH_SPLUNK_PACED_CHECK": "true", "TOOL_RESEARCH_DEADLINE_S": "500", "ROUTE_TIMEOUT_S": "600"}
SPLUNK_OBJECTS = [
    ("apps/v1", "Deployment", "rag-splunk-gateway"),
    ("v1", "Service", "rag-splunk-gateway"),
    ("v1", "ConfigMap", "rag-splunk-gateway"),
    ("networking.k8s.io/v1", "NetworkPolicy", "rag-splunk-gateway"),
]


def _splunk_env(tree, **env):
    """An enabled Splunk gateway with its search listed, for two groups: the admin role and a team that
    is narrower than the sign-in role. The agent's own secret at each gateway is in Secret tools-<gateway>."""
    root = tree[0]
    config = root / "site-splunk-gateway.json"
    doc = {"gateway": "splunk", "backend": {
        "ca_file": "/etc/mainframe-rag/splunk-gateway/ca-bundle.crt", "base_url": "https://splunk.example.test:8089",
        "allowed_indexes": ["main"], "templates": [
            {"name": "errors", "description": "Errors.", "indexes": ["main"], "search": "error"}]}}
    config.write_text(json.dumps(doc))
    ca = root / "site-splunk-ca.pem"
    ca.write_text((REPO / "tests" / "fixtures" / "extension-surface-idp-ca.pem").read_text())
    selected = {
        **_AGENT_ASKS, **_SPLUNK_LISTED,
        "SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_SECRET": "splunk-gw",
        "SPLUNK_GATEWAY_CONFIG_FILE": str(config), "SPLUNK_GATEWAY_CA_FILE": str(ca),
        "SPLUNK_EGRESS_CIDRS": "192.0.2.10/32", "LLM_MODEL_REASONING": "reasoner", "LLM_BASE_URL": "https://llm.example.test/v1",
        "GATEWAY_API_KEY_SECRET": "gw-keys", "FAKE_SPLUNK_TOKEN_B64": b64(SPLUNK_TOKEN),
        "SPLUNK_TOOL_GROUPS": "splunk-users,docs-admins", **env,
    }
    return tuple(selected.items())


def _splunk_deploy(tree, *extra, **env):
    return _owui_deploy(tree, *_splunk_env(tree, **env), *extra)


def _assert_no_secret_is_shown(tree, r):
    shown = r.stdout + r.stderr + _helm_log(tree) + (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    for value in (SPLUNK_TOKEN, GITLAB_TOKEN, TOOLS_GITLAB_AGENT, b64(TOOLS_GITLAB_AGENT)):
        assert value not in shown, value


def test_a_gateway_that_is_not_ready_fails_after_the_docs_platform_is_complete(tree):
    """A first enable may crash-loop until the site config is right: the docs
    Pipe and prompts are installed first, then the gateway wait fails the
    deploy with a fixed message that names the off switch. deploy.rollout_wait_s of
    limits.yaml is the least time of this and of every other wait; without it: the deploy of both gateways."""
    (tree[0] / "limits.yaml").write_text("deploy:\n  rollout_wait_s: 900\n", encoding="utf-8")
    r = _splunk_deploy(tree, ("ROLLOUT_FAIL_TARGET", "deploy/rag-splunk-gateway"), ("LIMITS_FILE", "limits.yaml"))
    assert r.returncode != 0
    assert "Splunk gateway rag-splunk-gateway is not Ready within 900s" in r.stderr
    assert "SPLUNK_GATEWAY_ENABLED=false" in r.stderr
    log = _helm_log(tree)
    assert "deploy/rag-agent\n--timeout=900s" in log
    gateway_wait = log.index("deploy/rag-splunk-gateway\n--timeout=900s")
    assert log.index("/opt/rosetta/openwebui/provision_pipe.py") < gateway_wait
    assert log.index("/opt/rosetta/openwebui/provision_prompts.py") < gateway_wait
    _assert_no_secret_is_shown(tree, r)


@pytest.mark.parametrize(("deploy", "key"), [("splunk", "splunk-mcp-token"), ("gitlab", "gitlab-token")])
def test_a_missing_gateway_secret_key_blocks_before_mutation(tree, deploy, key):
    r = {"splunk": _splunk_deploy, "gitlab": _gitlab_deploy}[deploy](tree, ("MISSING_KEY", key))
    assert r.returncode != 0
    assert f"required Secret key is missing or empty: {key}" in r.stderr
    assert "upgrade" not in _helm_log(tree)


def test_a_key_of_the_team_model_refuses_before_mutation(tree):
    """An airgap.env of the release before: the deploy says what to do, and nothing changes."""
    r = _splunk_deploy(tree, SPLUNK_GATEWAY_AUTH_MODE="bearer", TEAM_MODEL_EGRESS_CIDRS="198.51.100.0/24")
    assert r.returncode != 0
    for key in ("SPLUNK_GATEWAY_AUTH_MODE", "TEAM_MODEL_EGRESS_CIDRS"):
        assert f"{key} (retired in " in r.stderr
    assert "docs/deploy.md#one-agent" in r.stderr and "198.51.100" not in r.stderr
    # That release trusted GATEWAY_CA_CONFIGMAP for the sign-in too, and refused OPENWEBUI_IDP_CA_FILE beside it.
    assert "name it in OPENWEBUI_IDP_CA_FILE, or nobody can sign in" in r.stderr
    _assert_refused_before_the_first_write(tree, r)


@pytest.mark.parametrize(("env", "message"), [
    # The selection's refusals are the mapper's table (test_map_values.py); the link row is the groups
    # row further down. These are the switch value and Secret name the shell checks first.
    ({"SPLUNK_GATEWAY_ENABLED": "maybe"}, "SPLUNK_GATEWAY_ENABLED must be true/false"),
    ({"SPLUNK_GATEWAY_SECRET": "Splunk_GW"}, "SPLUNK_GATEWAY_SECRET must be a DNS-subdomain name"),
])
def test_invalid_splunk_gateway_selection_fails_before_any_mutation(tree, env, message):
    r = _splunk_deploy(tree, **env)
    assert r.returncode != 0
    assert message in r.stderr
    assert "upgrade" not in _helm_log(tree)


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
    ("zos_bridge.testa", "rag-mcp-ftp-testa", "bridge"),
    ("goals", "rag-goals", "goals"),
], ids=["splunk_gateway", "gitlab_gateway", "zos_bridge", "connector", "goals"])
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
    """The groups the agent permits each gateway's source to."""
    env = _deployment_env(tree, "rag-agent", "agent")
    return {source: env[f"{source.upper()}_TOOL_GROUPS"].split(",") for source in ("splunk", "gitlab")
            if env.get(f"{source.upper()}_TOOL_GROUPS")}


def test_a_splunk_gateway_without_its_groups_key_fails_before_any_mutation(tree):
    """No key means nobody was named: refused before the release changes, showing no role. One row
    links the script to the mapper's table (test_map_values.py)."""
    r = _splunk_deploy(tree, SPLUNK_TOOL_GROUPS="")
    assert r.returncode != 0
    assert _groups_unset("SPLUNK_GATEWAY_ENABLED", "SPLUNK_TOOL_GROUPS") in r.stderr
    for shown in ("staff", "docs-admins"):
        assert shown not in r.stderr
    _assert_refused_before_the_first_write(tree, r)


# ------------------------------------------- GitLab gateway (ADR-0014)

GITLAB_OBJECTS = [
    ("apps/v1", "Deployment", "rag-gitlab-gateway"),
    ("v1", "Service", "rag-gitlab-gateway"),
    ("v1", "ConfigMap", "rag-gitlab-gateway"),
    ("networking.k8s.io/v1", "NetworkPolicy", "rag-gitlab-gateway"),
]


def _gitlab_env(tree, *, splunk=False, **env):
    """An enabled GitLab gateway with two of its reads listed, for the admin role and a team; with
    `splunk`, the Splunk gateway is on too, with its own groups."""
    root = tree[0]
    config = root / "site-gitlab-gateway.json"
    doc = {"gateway": "gitlab", "backend": {
        "ca_file": "/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt", "base_url": "https://gitlab.example.test",
        "allowed_groups": ["team-example"]}}
    config.write_text(json.dumps(doc))
    ca = root / "site-gitlab-ca.pem"
    ca.write_text((REPO / "tests" / "fixtures" / "extension-surface-idp-ca.pem").read_text())
    selected = dict(_splunk_env(tree)) if splunk else {
        **_AGENT_ASKS, "LLM_MODEL_REASONING": "reasoner",
        "LLM_BASE_URL": "https://llm.example.test/v1", "GATEWAY_API_KEY_SECRET": "gw-keys"}
    selected.update({
        "TOOL_RESEARCH_TOOLS": "splunk_search,read_file,read_job_log" if splunk else "manuals_search,read_file,read_job_log",
        "TOOL_RESEARCH_GITLAB_SECRET": "tools-gitlab", "FAKE_GITLAB_TOKEN_B64": b64(GITLAB_TOKEN),
        "GITLAB_GATEWAY_ENABLED": "true", "GITLAB_GATEWAY_SECRET": "gitlab-gw",
        "GITLAB_GATEWAY_CONFIG_FILE": str(config), "GITLAB_GATEWAY_CA_FILE": str(ca),
        "GITLAB_GATEWAY_EGRESS_CIDRS": "192.0.2.30/32", "GITLAB_TOOL_GROUPS": "gitlab-users,docs-admins", **env,
    })
    return tuple((key, value) for key, value in selected.items() if value is not None)


def _gitlab_deploy(tree, *extra, splunk=False, **env):
    return _owui_deploy(tree, *_gitlab_env(tree, splunk=splunk, **env), *extra)


def test_both_gateways_deploy_check_both_secrets_and_wait_for_both(tree):
    # What is compared with the release's images, and that it differs, is judged above; here, that each role is.
    with (tree[0] / "scripts/airgap/image_identity.sh").open("a") as script:
        script.write('verify_running_images() { echo "compared: $*"; }\n')
    r = _gitlab_deploy(tree, splunk=True)
    assert r.returncode == 0, r.stderr
    assert re.findall("(?m)^compared: (.*)$", r.stdout) == [
        "qdrant agent openobserve openwebui openwebui_proxy", "splunk_gateway", "gitlab_gateway"]
    assert ("==> Splunk gateway on: Deployment rag-splunk-gateway (1 replica, agent image), Secret splunk-gw; only the agent "
            "calls it, for the groups in SPLUNK_TOOL_GROUPS; egress only to DNS and SPLUNK_EGRESS_CIDRS") in r.stdout
    assert "==> GitLab gateway on:" in r.stdout
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    for _api, kind, name in SPLUNK_OBJECTS + GITLAB_OBJECTS:
        assert re.search(rf"kind: {kind}\nmetadata:\n  name: {name}\n", rendered), (kind, name)
    log = _helm_log(tree)
    flat = log.replace("\n", " ")
    upgrade = flat.index("upgrade")
    for secret in ("tools-splunk", "tools-gitlab"):
        assert flat.index(f"get secret {secret} -o jsonpath={{.data['agent-secret']}}") < upgrade, secret
    for secret, key in (("splunk-gw", "splunk-mcp-token"), ("gitlab-gw", "gitlab-token")):
        assert flat.index(f'get secret {secret} -o go-template={{{{if index .data "{key}"}}}}') < upgrade, secret
    for name in ("deploy/rag-splunk-gateway", "deploy/rag-gitlab-gateway"):
        assert log.index(name + "\n--timeout=330s") > log.index("upgrade"), name
    _assert_no_secret_is_shown(tree, r)


def test_a_gitlab_gateway_that_is_not_ready_fails_after_the_docs_platform_is_complete(tree):
    """With the GitLab gateway alone. The agent gets its own secret there by reference: no value is rendered, logged or printed."""
    r = _gitlab_deploy(tree, ("ROLLOUT_FAIL_TARGET", "deploy/rag-gitlab-gateway"))
    assert r.returncode != 0
    assert ("==> GitLab gateway on: Deployment rag-gitlab-gateway (1 replica, agent image), Secret gitlab-gw; only the agent "
            "calls it, for the groups in GITLAB_TOOL_GROUPS; egress only to DNS and GITLAB_GATEWAY_EGRESS_CIDRS") in r.stdout
    assert "==> Splunk gateway off (SPLUNK_GATEWAY_ENABLED=false)" in r.stdout
    assert "rag-splunk-gateway" not in (tree[0] / "dist" / "agent-rendered.yaml").read_text() + _helm_log(tree)
    assert _deployment_secret_refs(tree, "rag-agent", "agent")["TOOL_RESEARCH_GITLAB_SECRET"] == {
        "secretKeyRef": {"name": "tools-gitlab", "key": "agent-secret"}}
    assert ("GitLab gateway rag-gitlab-gateway is not Ready within 330s; the rest of the release, the docs front "
            "end included, is deployed.") in r.stderr
    assert "GITLAB_GATEWAY_ENABLED=false" in r.stderr
    log = _helm_log(tree)
    gateway_wait = log.index("deploy/rag-gitlab-gateway\n--timeout=330s")
    assert log.index("/opt/rosetta/openwebui/provision_pipe.py") < gateway_wait
    _assert_no_secret_is_shown(tree, r)


@pytest.mark.parametrize(("env", "message"), [
    # The selection's refusals are the mapper's table (test_map_values.py); the link row is the groups
    # row further down. These are the switch value and Secret name the shell checks first.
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
    """Lifecycle of both gateways: after an accepted deploy whose sign-in is wider than the groups, one refused for the groups
    of either gateway leaves the release and its files alone, and the next ordinary deploy with the admin role among
    the groups of both upgrades again."""
    team = "zq-team,zq-team-leads"
    first = _gitlab_deploy(tree, splunk=True, **_TEAM_ADMINS, SPLUNK_TOOL_GROUPS=team, GITLAB_TOOL_GROUPS="zq-team-leads")
    assert first.returncode == 0, first.stderr
    assert _granted_groups(tree) == {"splunk": ["zq-team", "zq-team-leads"], "gitlab": ["zq-team-leads"]}
    upgrades = _helm_log(tree).split().count("upgrade")
    assert upgrades
    files = {name: (tree[0] / "dist" / name).read_bytes()
             for name in ("agent-rendered.yaml", "rosetta-release-values.yaml")}
    accepted = {"SPLUNK_TOOL_GROUPS": "zq-team,zq-it-admins", "GITLAB_TOOL_GROUPS": "zq-it-admins"}
    for switch, key, groups in (("SPLUNK_GATEWAY_ENABLED", "SPLUNK_TOOL_GROUPS", team),
                                ("GITLAB_GATEWAY_ENABLED", "GITLAB_TOOL_GROUPS", "zq-team-leads")):
        refused = _gitlab_deploy(tree, splunk=True, **_WIDER_SIGN_IN, **{**accepted, key: groups})
        assert refused.returncode != 0
        assert _admin_outside(switch, key) in refused.stderr
        assert _helm_log(tree).split().count("upgrade") == upgrades
        for name, content in files.items():
            assert (tree[0] / "dist" / name).read_bytes() == content, name
    again = _gitlab_deploy(tree, splunk=True, **_WIDER_SIGN_IN, **accepted)
    assert again.returncode == 0, again.stderr
    assert _helm_log(tree).split().count("upgrade") > upgrades


# ------------------------------------------- read-only z/OS bridge (ADR-0012)

ZOS_TOKEN = "Zq7_-" * 8  # 40 characters of the allowed set
ZOS_PIPE_SECRET = "Pq4-_" * 9  # 45 characters of the allowed set
ZOS_OBJECTS = [
    ("apps/v1", "Deployment", "rag-mcp-ftp"),
    ("v1", "Service", "rag-mcp-ftp"),
    ("networking.k8s.io/v1", "NetworkPolicy", "rag-mcp-ftp"),
]


# A Pipe stand-in carrying the audit-tag marker: the chart refuses reads
# unless its shipped Pipe does (ADR-0012 D3(d)).
ZOS_PIPE = OWUI_PIPE + 'ZOS_AUDIT_ENV = "RAG_ZOS_AUDIT_TAG"\n'


def _zos_deploy(tree, *extra, pipe_text=ZOS_PIPE, run=None, **env):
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
    return _owui_deploy(tree, *selected.items(), *extra, pipe_text=pipe_text, run=run)


def _assert_token_never_shown(tree, r, value=ZOS_TOKEN):
    for text in (r.stdout, r.stderr, _helm_log(tree)):
        assert value not in text and ZOS_PIPE_SECRET not in text


def _operator_lane(tree, state: Path) -> tuple[Path, dict[str, str]]:
    """The Open WebUI operator lane's airgap.env after its tool-research step, in the tree, and what deploy.sh is started with."""
    root, _log = tree
    # The cluster stand-in answers for tool research's Secret under the lane's name for it.
    kubectl = root / "bin" / "kubectl.rest"
    assert "'get secret tools-pipe '" in kubectl.read_text()
    kubectl.write_text(kubectl.read_text().replace("'get secret tools-pipe '", "'get secret rag-tools-pipe '"))
    text, site = operator_lane_tool_env(state, {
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
    return env_file, env


def test_the_operator_lanes_tool_research_airgap_env_deploys_reads_and_both_switches(tree, tmp_path_factory):
    """The Open WebUI operator lane's airgap.env as its last step leaves it (the example, the
    lane's model lines from the workflow, `acceptance.sh operator site-env`, then
    `tools-env`), read from the file by the real common.sh, mapper and Helm: the deploy
    passes every guard of z/OS reads and tool research at the chart's request deadline and
    renders the bridge with the lane's member, both tools and research mode, and gives the
    agent and Open WebUI the lane's two Pipe Secrets, each by reference. The agent's own
    start-up rules accept the environment the pod is given."""
    from rosetta.config import Settings

    root = tree[0]
    _env_file, env = _operator_lane(tree, tmp_path_factory.mktemp("owui-state"))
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


def test_the_operator_lanes_goal_step_changes_its_files_so_that_the_deploy_starts_the_worker(tree, tmp_path_factory):
    """The step's own edits of airgap.env and models.yaml, as the workflow runs them, on the files that the steps before
    it leave, with the systems file of `goals-file`: the deploy takes them and renders the connector and the worker.
    With a key for one z/OS system left beside the file it refuses."""
    root, state = tree[0], tmp_path_factory.mktemp("owui-state")
    env_file, env = _operator_lane(tree, state)
    steps = yaml.safe_load((REPO / ".github/workflows/e2e.yml").read_text())["jobs"]["kind-live-rehearsal"]["steps"]
    runs = [step["run"] for step in steps if step.get("name", "").startswith(("Open WebUI with a menu", "Open WebUI with a goal"))]
    edits = re.findall(r"^(?:\$OWUI [a-z]+-file .*|sed -i (?:.*\\\n)*.*)$", "\n".join(runs).replace("gapbox/qdrant-pdf-rag/", ""), re.MULTILINE)
    assert len(edits) == 5, edits
    lane = {"PATH": system_path(root / "bin"), "OWUI": f"sh {REPO}/scripts/openwebui/acceptance.sh operator", "ENV_FILE": str(env_file),
            "KIND_NAME": "gapbox", "APP_NS": "ns", "OWUI_STATE": str(state), "KUBECTL": str(state / "no-kubectl")}
    done = subprocess.run(["bash", "-ec", "\n".join(edits)], cwd=root, env=lane, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    env["FAKE_GOALS_TOKEN_B64"] = b64("Go5_-" * 8)
    # A dry run judges and renders the same files; how a deploy waits for the worker the tests below hold.
    env |= {"AIRGAP_DRYRUN": "1", "ROUTE_DESTINATION_CA_FILE": str(REPO / "charts/rosetta/ci/openwebui-route-ca.pem")}
    r = run_sh(root / "scripts" / "airgap" / "deploy.sh", env, root)
    assert r.returncode == 0, r.stderr
    rendered = (root / "dist" / "agent-rendered.yaml").read_text()
    assert "name: rag-goals\n" in rendered and "name: rag-mcp-ftp-test\n" in rendered
    # Without a value the server puts its own, and drift.sh calls the worker changed by hand for ever.
    assert not re.search(r"(?m)^ *progressDeadlineSeconds: *$", rendered)
    worker, agent = rendered_env(rendered, "goals"), rendered_env(rendered, "agent")
    assert worker["LLM_MAX_MODEL_LEN"] == "131072" and [one["id"] for one in json.loads(worker["LLM_MENU"])] == ["large", "small"]
    assert agent["GOALS_URL"] == "http://rag-goals:8080"
    env_file.write_text(env_file.read_text() + "ZOS_FTP_HOST=zos.lane.invalid\n")
    r = run_sh(root / "scripts" / "airgap" / "deploy.sh", env, root)
    assert r.returncode != 0 and "ZOS_FTP_HOST is set while ZOS_SYSTEMS_FILE selects systems.yaml" in r.stderr


def test_tool_research_and_zos_reads_deploy_and_the_next_deploy_takes_tool_research_off(tree):
    """A refused selection leaves nothing behind: the same tree deploys once the unsafe setting is gone. Then one selection
    sets the agent's mode and tool list and the docs Pipe's entry switch, and the next ordinary deploy, with z/OS reads
    alone, renders neither."""
    refused = _zos_deploy(tree, AGENT_NETWORK_POLICY="false")
    assert refused.returncode != 0
    assert "ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY=false: " + _ZOS_GUARD_C in refused.stderr
    assert "upgrade" not in _helm_log(tree)
    with (tree[0] / "scripts/airgap/image_identity.sh").open("a") as script:
        script.write('verify_running_images() { echo "compared: $*"; }\n')
    r = _zos_deploy(tree, **_TOOLS_ON)
    assert r.returncode == 0, r.stderr
    (summary,) = [line for line in r.stdout.splitlines() if "Tool research" in line]
    assert summary.startswith("==> Tool research on (TOOL_RESEARCH_ENABLED=true), tools dataset_read; ")
    agent = _deployment_env(tree, "rag-agent", "agent")
    assert (agent["TOOL_RESEARCH_ENABLED"], agent["TOOL_RESEARCH_TOOLS"]) == ("true", "dataset_read")
    assert _deployment_env(tree, "rag-openwebui", "openwebui")["RAG_TOOL_RESEARCH"] == "true"
    values = yaml.safe_load((tree[0] / "dist" / "rosetta-release-values.yaml").read_text())
    assert values["toolResearch"] == {
        "enabled": True, "tools": ["dataset_read"], "pipeSecret": {"secretName": "tools-pipe"}}
    # The entry's own Secret: key and shape read before the release; both pods reference it,
    # beside the read's own, and the audit-tag key stays the read's.
    flat = _helm_log(tree).replace("\n", " ")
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
    tree[1].unlink()
    off = _zos_deploy(tree)
    assert off.returncode == 0, off.stderr
    assert "TOOL_RESEARCH" not in (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    # With the read listed the deploy said what the reads-on deploy says, plus that one line.
    assert (r.stdout.replace(summary + "\n", ""), r.stderr) == (off.stdout, off.stderr)
    _assert_reads_alone_are_checked_rendered_and_waited_for(tree, off)


def _assert_reads_alone_are_checked_rendered_and_waited_for(tree, r):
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
    agent_refs = _deployment_secret_refs(tree, "rag-agent", "agent")
    assert agent_refs["ZOWE_MCP_AUTH_TOKEN"] == {"secretKeyRef": {"name": "zos-bridge", "key": "bridge-token"}}
    # The docs Pipe's audit key, in its own Secret, also before the release.
    assert 'get secret zos-audit -o go-template={{if index .data "audit-key"}}' in flat
    assert flat.index('"audit-key"') < flat.index("upgrade")
    owui_refs = _deployment_secret_refs(tree, "rag-openwebui", "openwebui")
    assert _deployment_env(tree, "rag-openwebui", "openwebui")["RAG_ZOS_AUDIT_TAG"] == "true"
    assert owui_refs["RAG_ZOS_AUDIT_KEY"] == {"secretKeyRef": {"name": "zos-audit", "key": "audit-key"}}
    assert flat.index("jsonpath={.data['bridge-token']}") < flat.index("upgrade")
    # The Pipe secret, in its own Secret: key and shape before the release; both pods reference it.
    assert 'get secret zos-pipe -o go-template={{if index .data "pipe-secret"}}' in flat
    assert flat.index('"pipe-secret"') < flat.index("upgrade")
    assert "get secret zos-pipe -o jsonpath={.data['pipe-secret']}" in flat
    assert flat.index("jsonpath={.data['pipe-secret']}") < flat.index("upgrade")
    assert owui_refs["RAG_ZOS_PIPE_SECRET"] == agent_refs["ZOWE_MCP_PIPE_SECRET"] == {
        "secretKeyRef": {"name": "zos-pipe", "key": "pipe-secret"}}
    # The key both pods state and check a user's groups with: presence and shape, also before the release.
    assert 'get secret rag-group-statement -o go-template={{if index .data "statement-key"}}' in flat
    assert flat.index("get secret rag-group-statement -o jsonpath={.data['statement-key']}") < flat.index("upgrade")
    assert GROUP_STATEMENT not in r.stdout + r.stderr + log + rendered
    # The bridge is waited for after the release, at most 180 s.
    assert log.index("deploy/rag-mcp-ftp\n--timeout=180s") > log.index("upgrade")
    assert re.findall("(?m)^compared: (.*)$", r.stdout)[1:] == ["zos_bridge"]  # its image, after those of the release
    _assert_token_never_shown(tree, r)


@pytest.mark.parametrize(("env", "shown"), [
    # The word with a blank at its end, as the mapper reads it; the jobs keep their prefixes.
    ({"ZOS_READ_DATASET_ALLOWLIST": "security-product ", "ZOS_READ_JES_JOBNAME_PREFIXES": "PAY"},
     (". DATA SETS: no list, the z/OS security product alone decides what the z/OS user reads. Jobs: only the "
      "prefixes in ZOS_READ_JES_JOBNAME_PREFIXES and ZOS_READ_JES_OWNER_PREFIXES\n")),
    ({"ZOS_READ_JES_JOBNAME_PREFIXES": "security-product"},
     (". Data sets: only the names in ZOS_READ_DATASET_ALLOWLIST and ZOS_READ_LIBRARY_ALLOWLIST. JOBS: no list, the "
      "z/OS security product alone decides which job output the z/OS user reads\n")),
    ({"ZOS_READ_JES_JOBNAME_PREFIXES": "security-product", "ZOS_READ_ENABLED_TOOLS": "jes_spool_read", "ZOS_READ_SPOOL_DDS": "CEEDUMP, SYSOUT"},
     (" reads. OUTPUT OF PROGRAMS, which can hold customer data: everybody in the groups zos-readers,docs-admins can read CEEDUMP, SYSOUT "
      "of these jobs\n")),
    ({"ZOS_READ_PROGRAM_READER": "true", "ZOS_READ_ENABLED_TOOLS": "dataset_read"},
     (" ZOS_READ_LIBRARY_ALLOWLIST. PROGRAMS: everybody in the groups zos-readers,docs-admins can read as text, with the constants in them, "
      "the load modules that this connection may read, once tool research is on with at least one tool in TOOL_RESEARCH_TOOLS\n")),
    ({"ZOS_READ_JAVA_READER": "true", "ZOS_READ_ENABLED_TOOLS": "dataset_read"},
     (" ZOS_READ_LIBRARY_ALLOWLIST. JAVA CLASSES: everybody in the groups zos-readers,docs-admins can read as text, with the constants in them, "
      "the Java classes and jars in z/OS UNIX that the z/OS user may read, once tool research is on with at least one tool in "
      "TOOL_RESEARCH_TOOLS\n")),
    ({"ZOS_READ_JAVA_READER": "true", "ZOS_READ_ENABLED_TOOLS": "dataset_read", "TOOL_RESEARCH_ENABLED": "true",
      "TOOL_RESEARCH_TOOLS": "dataset_read", "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe"},
     " the Java classes and jars in z/OS UNIX that the z/OS user may read\n"),
    ({"ZOS_READ_PROGRAM_READER": "true", "ZOS_READ_ENABLED_TOOLS": "dataset_read", "DECOMPILER_ENABLED": "true", "DECOMPILER_SECRET": "decompiler"},
     (". C OF PROGRAMS: Deployment rag-decompiler (1 replica, up to 3Gi), Secret decompiler, profile of the image; reached only from the "
      "connectors, reaches nothing\n")),
], ids=["datasets", "jobs", "output", "programs", "java-unlisted", "java", "decompiler"])
def test_a_zos_deploy_says_for_data_sets_and_for_jobs_whether_a_list_is_in_force(tree, env, shown):
    """The mapper takes each selection. That deploy.sh prints this line: the deploy of tool research and z/OS reads."""
    said = lambda tree, *env: _rendered(tree, *env, then='echo "==> z/OS reads $(describe_zos_read)"')
    r = _zos_deploy(tree, run=said, **{"ZOS_READ_ENABLED_TOOLS": "dataset_read,job_status", **env})
    assert r.returncode == 0, r.stderr
    assert shown in r.stdout


def test_zos_reads_with_metrics_deploy_no_platform_scrape_and_say_so(tree):
    """ADR-0012 D3(c): with z/OS reads on, metrics stay on but the platform scrape
    (ServiceMonitor, monitoring ingress) is not rendered, and the deploy says so."""
    said = lambda tree, *env: _rendered(tree, *env, then='echo "$(describe_zos_read)"\necho "decided $SERVICEMONITOR_DEPLOY"')
    r = _zos_deploy(tree, ("METRICS_ENABLED", "true"), run=said)
    assert r.returncode == 0, r.stderr
    assert ("Notice: the platform (UWM) scrape of the agent is disabled while z/OS reads are on: no "
            "ServiceMonitor rag-agent and no monitoring-namespace ingress to the agent port") in r.stdout
    assert r.stdout.splitlines()[-1] == "decided 0"
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "kind: ServiceMonitor\nmetadata:\n  name: rag-agent\n" not in rendered
    assert "openshift-user-workload-monitoring" not in rendered and "policy-group: monitoring" not in rendered
    assert re.search(r'METRICS_ENABLED\n\s+value: "true"', rendered, re.MULTILINE)


def _goals_env(tree) -> dict[str, str]:
    """The settings of a site whose systems file has one connector with programs, and goals."""
    from tests.test_systems_file import one_system_with_goals

    (tree[0] / "systems.yaml").write_text(one_system_with_goals(), encoding="utf-8")
    return {"ZOS_READ_ENABLED": "true", "ZOS_SYSTEMS_FILE": "systems.yaml", "ZOS_READ_AUDIT_SECRET": "zos-audit", "ZOS_READ_PIPE_SECRET": "zos-pipe",
            "LLM_BASE_URL": "https://gateway.example.invalid/v1", "LLM_MODEL_REASONING": "m", "FAKE_BRIDGE_TOKEN_B64": b64(ZOS_TOKEN),
            "FAKE_PIPE_SECRET_B64": b64(ZOS_PIPE_SECRET), "FAKE_GOALS_TOKEN_B64": b64("Go5_-" * 8)}


def test_a_release_with_everything_on_compares_each_workload_that_it_renders(tree):
    """From a signed bundle, which a dry run and a plain checkout do not compare: with each role that this release can select
    the deploy ends, and only then does it record its promotion. One role without a digest or a workload stops it after
    everything was changed."""
    selects = (REPO / "scripts/airgap/image_identity.sh").read_text().partition("select_release_images() {")[2].partition("\n}")[0]
    roles = {role for some in re.findall(r'_IMAGES="(?:\$\w+_IMAGES )?([a-z_ ]+)"', selects) for role in some.split()}
    _own_clock(tree)
    _gap_release(tree, namespace="ns", facts=[*_front_end_facts(tree), f"decompiler: {ROLE_REFS['decompiler']}"])
    digests = _load_all(tree)
    env = {"DECOMPILER_ENABLED": "true", "DECOMPILER_SECRET": "decompiler", **dict(_gitlab_env(tree, splunk=True, TOOL_RESEARCH_AUDIT_SECRET=None)), **_goals_env(tree), "METRICS_ENABLED": "true"}
    env["TOOL_RESEARCH_TOOLS"] += ",dataset_read"
    systems = json.loads((tree[0] / "systems.yaml").read_text())
    systems["connectors"]["test"]["program_reader"] = True  # what the decompiler needs
    (tree[0] / "systems.yaml").write_text(json.dumps(systems))
    settings = (*FEEDBACK_ENV, *env.items(), *_BOTH_ANCHORS, *_RELEASE_PATH, ("GAP_PROMOTE_IDENTITY", release_identity(tree[0] / "dist")))
    listed = _runs_as_rendered(tree, digests)
    # What a deploy asks and does beside its images other tests hold. Here it costs the time of a second deploy.
    with (tree[0] / "scripts/airgap/preflight.sh").open("a") as script:
        script.write("".join(f"\n{name}() {{ :; }}" for name in (
            "require_splunk_gateway_secrets", "require_gitlab_gateway_secrets", "require_zos_read_secrets", "require_tool_research_secrets",
            "require_group_statement_secret", "require_department_keys", "refuse_stopped_logons", "describe_tunables",
            "verify_openwebui_route", "load_dashboard", "provision_openwebui_pipe", "provision_openwebui_prompts"))
            + '\npreflight_cluster_state() { SERVED_WINDOW=verified; }\nhelm() { [ "$1" = lint ] || command helm "$@"; }\n')
    # The worker's last start, of the deploy before this one, ran out of its time.
    done = _owui_deploy(tree, *settings, _verdicts(tree, "rag-goals", reads=2), pipe_text=ZOS_PIPE)
    assert done.returncode == 0, done.stderr
    workloads = [one["metadata"]["name"] for one in json.loads(listed.read_text())["items"] if one["kind"] in ("Deployment", "StatefulSet")]
    compared = [int(n) for n in re.findall(r"running images match the verified registry digests \((\d+) roles\)", done.stdout)]
    # Every role that the function names is on, and the one connector; no workload is left out, and the front end has two images.
    assert sum(compared) == len(roles) + 1 == len(workloads) + 1, (compared, roles, workloads)
    assert "==> Gap release promotion recorded in dist/gap-promotion.txt" in done.stdout
    assert (tree[0] / _MARKER).read_text().splitlines() == [
        "gap_promotion: 1", f"release_identity: {release_identity(tree[0] / 'dist')}", f"workspace: {tree[0].resolve()}",
        f"workspace_inode: {tree[0].stat().st_ino}", "namespace: ns", "internal_registry: reg.internal"]


def test_a_deploy_with_goals_waits_for_their_worker_and_fails_where_it_is_not_ready(tree):
    """Before that it puts the commands for tasks into the menu of the chat, from the file of this release alone."""
    env = _goals_env(tree)
    stale = _stale_mount(tree, stale_reads=2, stale_file="goal_prompts.json")
    (tree[0] / "stale-mount/docs_pipe.py").write_text(ZOS_PIPE)
    r = _owui_deploy(tree, *env.items(), *stale, ("ROLLOUT_FAIL_TARGET", "deploy/rag-goals"), pipe_text=ZOS_PIPE)
    assert r.returncode != 0 and "rag-goals, is not Ready within 180s" in r.stderr and "enabled: false under goals" in r.stderr, r.stdout + r.stderr
    log = _helm_log(tree)
    assert log.index("deploy/rag-goals") > log.index("deploy/rag-mcp-ftp-test") > log.index("upgrade")
    commands = (tree[0] / "charts/rosetta/files/openwebui/goal_prompts.json").read_bytes()
    [mounted] = [one for one in yaml.safe_load_all((tree[0] / "dist/agent-rendered.yaml").read_text()) if one and one["metadata"]["name"] == "rag-openwebui-pipe"]
    sha = hashlib.sha256(commands).hexdigest()
    assert mounted["data"]["goal_prompts.json"].encode() == commands and mounted["metadata"]["annotations"]["rosetta/goal-prompts-sha256"] == sha
    assert _mount_reads(tree) == 3 and re.search(rf"provision_prompts\.py\n[0-9a-f]{{64}}\n[0-9a-f]{{64}}\n{sha}\n", log)


@pytest.mark.parametrize(("target", "says", "off"), [
    ("rag-mcp-ftp", "z/OS bridge rag-mcp-ftp is not Ready within 180s", "ZOS_READ_ENABLED=false"),
    # After the bridge, which reads programs without it.
    ("rag-decompiler", "the decompiler rag-decompiler is not Ready within 600s; the rest of the release is deployed", "DECOMPILER_ENABLED=false"),
], ids=["bridge", "decompiler"])
def test_a_reader_that_is_not_ready_fails_with_the_off_switch_named(tree, target, says, off):
    r = _zos_deploy(tree, ("ROLLOUT_FAIL_TARGET", f"deploy/{target}"), ZOS_READ_PROGRAM_READER="true", DECOMPILER_ENABLED="true",
                    DECOMPILER_SECRET="decompiler")
    assert r.returncode != 0
    assert says in r.stderr and off in r.stderr
    assert re.findall("(?m)^rollout\nstatus\ndeploy/(rag-mcp-ftp|rag-decompiler)$", _helm_log(tree))[-1] == target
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
    """A file with a variable of its own and a retired key left empty is accepted."""
    env_file = tree[0] / "airgap.env"
    env_file.write_text("REQUEST_DEADLINE=canary-value\n")
    refused = _run(tree, ("AIRGAP_ENV", str(env_file)))
    assert refused.returncode != 0 and _mutations(tree) == []
    assert "FAIL: E_UNKNOWN_KEY: unknown key REQUEST_DEADLINE (did you mean REQUEST_DEADLINE_S" in refused.stderr
    assert ("It is used nowhere in this file, so the setting would have no effect. Correct it or take it out."
            in refused.stderr) and "canary-value" not in refused.stdout + refused.stderr
    env_file.write_text("UI_ENABLED=\nHELM_CACHE_HOME=/var/tmp/helm\nWAIT_MIN=60\n"
                        'SKOPEO_ARGS="--retry-times 3 \\\n  --dest-authfile /run/auth.json"\n')
    passed = _rendered(tree, ("AIRGAP_ENV", str(env_file)))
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
    return (("OWNERSHIP_FILE", _live_inventory(tree, [("apps/v1", "Deployment", "rag-agent")],
                                               annotations={"meta.helm.sh/release-name": "other"})),)


def _a_limit_that_runs(tree):
    """A release of ours whose agent limits who may read which manuals."""
    path = Path(_live_inventory(tree, [("apps/v1", "Deployment", "rag-agent")]))
    held = json.loads(path.read_text())
    held["items"][0]["spec"] = {"template": {"spec": {"containers": [{"name": "agent", "env": [{"name": "MANUAL_ACCESS", "value": "{}"}]}]}}}
    path.write_text(json.dumps(held, indent=4))
    return (("OWNERSHIP_FILE", str(path)),)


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
    # No agent pod starts without either of these two.
    "gateway-ca": (lambda t: (("GATEWAY_CA_CONFIGMAP", "gateway-ca"),), "gateway CA ConfigMap must contain nonempty ca-bundle.crt"),
    "department-key": (lambda t: _owui(t, ("DEPARTMENT_KEY_GROUPS", "storage-team=storage"), ("CALLER_MODEL_KEYS_ENABLED", "true"),
                                       ("LLM_MODEL_REASONING", "m"), ("LLM_BASE_URL", "https://llm.example.test/v1"),
                                       ("FAKE_STATEMENT_B64", b64(GROUP_STATEMENT)), ("MISSING_KEY", '"storage"')),
                       "required Secret key is missing or empty: storage"),
    "openwebui-secret-key": (lambda t: _owui(t, ("MISSING_KEY", "oidc-client-secret")),
                             "required Secret key is missing or empty: oidc-client-secret"),
    "openwebui-service-ca": (lambda t: _owui(t, ("SERVICE_CA", "not a certificate")),
                             "is empty or not a PEM certificate bundle"),
    "openwebui-idp-ca-not-pem": (_idp_ca_with_a_key, "OPENWEBUI_IDP_CA_FILE must hold only PEM certificates"),
    "route-to-openwebui": (lambda t: _owui(t, ("ROUTES_FILE", _route_list(t, _route("shortcut", to="rag-openwebui",
                                                                                   port="https")))),
                           "Route shortcut exposes a protected Service"),
    "app-ownership": (_foreign_owner, "ownership preflight refused"),
    "who-may-read-which-manuals-lost": (_a_limit_that_runs, "E_MANUAL_ACCESS_OFF: the running agent limits who may read which manuals"),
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
    "group-statement-reused": (lambda t: _owui(t, *_splunk_env(t, FAKE_STATEMENT_B64=b64(GROUP_STATEMENT)),
                                               ("OWUI_DATA_B64", b64(GROUP_STATEMENT))),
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
    # 10.0.0.1 is in the client's own text on a read that failed.
    for secret in ("Short1!", b64("Short1!"), "U1lOVEhFVElD", GROUP_STATEMENT, SPLUNK_TOKEN, GITLAB_TOKEN,
                   "short-statement-7731", "10.0.0.1"):
        assert secret not in validated.stdout + validated.stderr + deployed.stdout + deployed.stderr


def test_the_limit_on_the_manuals_ends_only_with_a_word_before_the_command(tree):
    """A confirmation that stays in the operator file would hold for every later deploy too."""
    settings = tree[0] / "site.env"
    settings.write_text("MANUAL_ACCESS_OFF_CONFIRMED=true\n")
    runs = _a_limit_that_runs(tree)
    assert "E_MANUAL_ACCESS_OFF" in _cluster_state(tree, *runs, ("AIRGAP_ENV", str(settings))).stderr
    meant = _cluster_state(tree, *runs, ("MANUAL_ACCESS_OFF_CONFIRMED", "true"))
    assert meant.returncode == 0, meant.stderr


def test_validate_passes_what_deploy_accepts_and_never_touches_dist(tree):
    validated = _validate(tree)
    assert validated.returncode == 0, validated.stderr
    assert "airgap:deploy's preflight passes (read-only; nothing was changed)" in validated.stdout
    _assert_validate_left_no_trace(tree)
    accepted = _rendered(tree, then="resolve_qdrant_release_inputs\npreflight_cluster_state dist")
    assert accepted.returncode == 0, accepted.stderr
    # The next ordinary validate, after a deploy left its evidence in dist/,
    # neither rewrites nor removes any of it.
    dist = tree[0] / "dist"
    before = {p: p.read_bytes() for p in dist.rglob("*") if p.is_file()}
    assert {"agent-rendered.yaml", "rosetta-release-values.yaml", "qdrant-size-probe.yaml"} <= {p.name for p in before}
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
    # A provider with a public CA is allowed, so a missing CA is a warning, and with the file nothing is said.
    from scripts.airgap.config_tool import check_config

    said = [line for line in validated.stderr.splitlines() if "nobody can sign in" in line]
    assert len(said) == 1 and said[0].startswith("WARNING: config check: OPENWEBUI_IDP_CA_FILE is empty"), validated.stderr
    assert not [line for line in check_config({**dict(OWUI_ENV), "OPENWEBUI_IDP_CA_FILE": "ca.pem"})[1] if "sign in" in line]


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


def _inputs(tree, *env):
    """What the preflight reads of the cluster before it renders: the Secrets above all. The group-statement rows of
    _PARITY_CASES show that validate and deploy ask it before any change."""
    return _part(tree, "resolve_deploy_inputs\nKC=kubectl\npreflight_cluster_inputs dist", *env)


def _tools_alone_deploy(tree, *extra, run=None, **env):
    """Open WebUI on, z/OS reads off and no z/OS key set, the manuals search listed."""
    selected = {**_TOOLS_ON, "TOOL_RESEARCH_TOOLS": "manuals_search", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit",
                "FAKE_ENTRY_SECRET_B64": b64(TOOLS_ENTRY_SECRET), **env}
    return _owui_deploy(tree, *selected.items(), *extra, run=run)


def _deployment_secret_refs(tree, name, container):
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    doc = next(d for d in yaml.safe_load_all(rendered)
               if d and d["kind"] == "Deployment" and d["metadata"]["name"] == name)
    containers = doc["spec"]["template"]["spec"]["containers"]
    return {e["name"]: e["valueFrom"] for e in next(c for c in containers if c["name"] == container)["env"]
            if "valueFrom" in e}


def test_tool_research_is_off_by_default_and_the_deploy_says_nothing(tree):
    """Off, the preflight renders and says what it did before the mode existed, also with the
    entry's Secret references kept in airgap.env, each named as without effect: no Secret of the entry
    is asked for a key. Only the group statement's reuse check looks at the values of every Secret a key names.
    Through deploy.sh: the deploy with parts switched off."""
    kept = {"TOOL_RESEARCH_PIPE_SECRET": "tools-pipe", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit",
            "TOOL_RESEARCH_AUDIT_SECRET_KEY": "tag-key"}
    idle = "".join(f"==> Notice: {key} has no effect on the service: TOOL_RESEARCH_ENABLED is off\n" for key in kept)
    said = lambda tree, *env: _rendered(tree, *env, then='describe_tunables "==> "')
    shown = []
    for r in (_zos_deploy(tree, run=said), _zos_deploy(tree, run=said, TOOL_RESEARCH_ENABLED="false", **kept)):
        assert r.returncode == 0, r.stderr
        assert "ool research" not in r.stdout + r.stderr
        rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
        values = (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
        assert "TOOL_RESEARCH" not in rendered and "toolResearch" not in values
        reads = re.findall(r"get secret tools-(?:pipe|audit) -o (\S+ \S+)", _helm_log(tree).replace("\n", " "))
        assert set(reads) <= {"go-template={{range .data}}{{.}}{{\"\\n\"}}{{end}}"}, reads
        shown.append((r.stdout, r.stderr, rendered, values))
    assert shown[1][0].count(idle) == 1
    assert shown[0] == (shown[1][0].replace(idle, ""), *shown[1][1:])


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


@pytest.mark.parametrize(("env", "message"), [
    ({"MISSING_KEY": "agent-secret"}, "required Secret key is missing or empty: agent-secret"),
    ({"FAKE_AGENT_SECRET_B64": b64("short-agent-7731")},
     ("E_TOOL_RESEARCH_GITLAB_SECRET: Secret tools-gitlab key agent-secret must be at least 32 characters, each "
      "A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown")),
    ({"FAKE_AGENT_SECRET_B64": b64(GITLAB_TOKEN)}, ("E_TOOL_RESEARCH_GITLAB_SECRET_REUSED: Secret tools-gitlab key "
                                                    "agent-secret holds the value of Secret gitlab-gw key gitlab-token")),
])
def test_a_bad_gitlab_tools_secret_refuses_before_any_release(tree, env, message):
    r = _gitlab_deploy(tree, **env)
    assert r.returncode != 0
    assert message in r.stderr
    assert "upgrade" not in _helm_log(tree)
    for value in (TOOLS_GITLAB_AGENT, GITLAB_TOKEN, "short-agent-7731"):
        assert value not in r.stdout + r.stderr, value


def test_a_refused_tool_research_selection_is_printed_nowhere(tree):
    """The refusal says tool names are not shown. A value the mapper refuses, which may be a
    pasted secret, appears in no output of the deploy: the summary line that shows the tool
    list is printed only for a selection the mapper accepted (the tests below)."""
    parts = ("zq_write", "ZqSecretShaped0123456789abcdefABCDEF", "zq write; $(id)")
    r = _zos_deploy(tree, **{**_TOOLS_ON, "TOOL_RESEARCH_TOOLS": ",".join(("manuals_search", *parts))})
    assert r.returncode != 0
    assert "tool names are not shown" in r.stderr
    shown = r.stdout + r.stderr + _helm_log(tree)
    assert not [part for part in (*parts, "zq write", "$(id)") if part in shown]
    assert "Tool research" not in r.stdout
    assert "upgrade" not in _helm_log(tree)


@pytest.mark.parametrize("env", [
    # The exact bound, through deploy; other deadlines and tool lists are the mapper's table.
    pytest.param({"REQUEST_DEADLINE_S": "252"}, id="env1"),
])
def test_a_request_deadline_the_agent_would_not_start_with_fails_before_any_mutation(tree, env):
    """ADR-0017 D2, D6: the agent refuses to start with the mode on unless its stage budget
    and its answer reserve fit strictly below the request deadline, whatever tools are listed.
    The deploy stops before the release, so no rollout waits for a pod that exits and no Open
    WebUI pod gets the entry switch while the serving agent refuses the mode. One second more is
    accepted (the next test)."""
    r = _zos_deploy(tree, **{**_TOOLS_ON, **env})
    assert r.returncode != 0
    assert ("TOOL_RESEARCH_ENABLED=true needs REQUEST_DEADLINE_S above 252: the agent refuses to start unless "
            "its stage budget (20 s) plus its answer reserve (232 s) is strictly below the request deadline "
            "(ADR-0017 D2, D6), and REQUEST_DEADLINE_S stays below 300. Set REQUEST_DEADLINE_S, or set "
            "TOOL_RESEARCH_ENABLED=false") in r.stderr
    assert "upgrade" not in _helm_log(tree)
    assert not (tree[0] / "dist" / "rosetta-release-values.yaml").exists()
    _assert_token_never_shown(tree, r)


@pytest.mark.parametrize(("tools", "deadline"), [
    ("manuals_search", "299"),                # the upper deadline edge
    ("manuals_search,dataset_read", "253"),  # the lower edge, both tools, reversed order
])
def test_a_deploy_with_the_manuals_search_listed_gives_both_pods_the_switch(tree, tools, deadline):
    """The manuals search is switched on with the two keys, alone or beside the read, at the
    chart's request deadline or one the operator sets below the route timeout: the agent gets
    the list and the deadline it starts with, and the Open WebUI pod gets the entry switch. Whole deploys: the read
    listed, and the manuals search alone."""
    said = lambda tree, *env: _rendered(tree, *env, then='echo "==> Tool research $(describe_tool_research)"')
    r = _zos_deploy(tree, run=said, **{**_TOOLS_ON, "TOOL_RESEARCH_TOOLS": tools, "REQUEST_DEADLINE_S": deadline})
    assert r.returncode == 0, r.stderr
    assert r.stdout.count(f"==> Tool research on (TOOL_RESEARCH_ENABLED=true), tools {tools}; every answer "
                          "level may use a listed tool that its source registers, for the users its source permits") == 1
    agent = _deployment_env(tree, "rag-agent", "agent")
    assert (agent["TOOL_RESEARCH_ENABLED"], agent["TOOL_RESEARCH_TOOLS"]) == ("true", tools)
    assert agent["REQUEST_DEADLINE_S"] == deadline
    assert _deployment_env(tree, "rag-openwebui", "openwebui")["RAG_TOOL_RESEARCH"] == "true"


def test_a_release_waits_for_no_tool_of_the_site_and_ends_with_what_to_run_for_them(tree):
    """ADR-0036: the tools were judged in the release before. A runner that never starts, a ConfigMap that cannot be read or holds
    anything else changes neither the result nor what is said, and without the key nobody looks."""
    root = tree[0]
    copy_repo_files(root, "scripts/airgap/site_tools.py", "scripts/airgap/quota_room.py", *(f"src/rosetta/site_tools/{name}.py" for name in ("__init__", "contract", "runs", "syscalls", "child")))
    kubectl, live = root / "bin/kubectl.rest", root / "live.json"
    kubectl.write_text(kubectl.read_text().replace("  *'get configmap openshift-service-ca.crt'*)",
                                                   f"  *'get configmap rag-site-tools '*) cat '{live}' || exit 1 ;;\n  *'get configmap openshift-service-ca.crt'*)", 1))
    commit = "c" * 40

    def of(release: str) -> str:
        return json.dumps({"metadata": {"annotations": {"rosetta.site-tools/commit": commit}}, "data": {
            "site_x.tool.yaml": "a", "site_x.tool.py": "b", "site_x.receipt": json.dumps({"contract": 1, "digest": "d", "release": release})}})

    line = (f"Site tools are not offered in this release until you run, after prove.sh says PROVED: python3 scripts/airgap/site_tools.py deploy {commit} DIR"
            "   (DIR: the clone of the project with the tools)")
    unknown = ("==> Notice: the tools of the site could not be looked at. In a new release none is offered until you run, after prove.sh says PROVED: "
               "python3 scripts/airgap/site_tools.py deploy COMMIT DIR")
    for text, last in ((of("b" * 40), line), (of(IMAGE_SHA), ""), ("no json", unknown), (None, unknown)):
        live.write_text(text) if text is not None else live.unlink()
        r = _tools_alone_deploy(tree, SITE_TOOLS_ENABLED="true", ROLLOUT_FAIL_TARGET="rag-site-tools")
        assert r.returncode == 0, r.stderr
        assert ("Site tools" in r.stdout) is (last == line) and r.stdout.rstrip().endswith(last or "airgap:smoke")
        assert "No such file" not in r.stderr and "rag-site-tools" in (root / "dist/agent-rendered.yaml").read_text()
    assert _tools_alone_deploy(tree).returncode == 0
    assert _helm_log(tree).count("rag-site-tools") == 4 == _helm_log(tree).count("\nresourcequotas,")  # nor at a quota


def test_the_sites_tools_need_room_in_the_quota_beside_a_rollout_of_the_agent(tree, capsys):
    """ADR-0036, "Fail an upgrade": their pod may not take the room without which the next agent pod never starts. So a deploy that would
    bring it for the first time and finds too little changes nothing. Once it is there, or when a part of the figures cannot be read, that
    is said and the release goes on, whatever is short."""
    root = tree[0]
    copy_repo_files(root, "scripts/airgap/quota_room.py")
    kubectl = root / "bin/kubectl.rest"
    kubectl.write_text(kubectl.read_text().replace("  *'get configmap openshift-service-ca.crt'*)", (
        f"  *'get resourcequotas,'*) cat '{root}/quota.json' && [ ! -e '{root}/no-pods' ] || exit 1 ;;\n  *'get configmap openshift-service-ca.crt'*)"), 1))
    unread = _tools_alone_deploy(tree, SITE_TOOLS_ENABLED="true")
    not_known = "==> Notice: the namespace's quotas, or what runs in it, could not be read"
    assert unread.returncode == 0 and unread.stdout.count(not_known) == 1

    # The namespace as the release before left it: 3 Qdrant pods of 32Gi, 3 of the agent of 2Gi, Open WebUI 2304Mi, OpenObserve 2Gi.
    dist = root / "dist"
    objects = [one for name in ("agent-rendered.yaml", "qdrant-size-probe.yaml") for one in yaml.safe_load_all((dist / name).read_text())
               if one and one["kind"] in ("Deployment", "StatefulSet")]
    pods = [{"kind": "Pod", "metadata": {"name": f"{one['metadata']['name']}-{n}", "labels": one["spec"]["selector"]["matchLabels"]},
             "spec": one["spec"]["template"]["spec"], "status": {"phase": "Running"}} for one in objects for n in range(one["spec"]["replicas"])]
    runner = next(one for one in pods if one["metadata"]["name"] == "rag-site-tools-0")
    before = [one for one in pods if one is not runner]
    used = 108_800  # Mi

    def quota(name="limits.memory", hard: object = f"{used + 2048}Mi", taken: object = f"{used}Mi", **spec):
        return {"kind": "ResourceQuota", "metadata": {"name": "ours"}, "spec": spec, "status": {"hard": {name: hard}, "used": {name: taken}}}

    enough = quota(hard=f"{used + 3072}Mi")
    changed = _helm_log(tree).split("\n").count("upgrade")
    figures = ("  Quota ours, limits.memory: 1Gi short. Of 110848Mi 2Gi are free, and this release takes 3Gi more "
               "(2Gi for rag-agent with one more pod during its rollout, 1Gi for rag-site-tools)\n")
    there = next(one for one in objects if one["metadata"]["name"] == "rag-site-tools")
    goes_on = "That pod is there already, so the release goes on.\n" + figures
    for held, more, unreadable, stops, says in ((quota(), [], False, True, ""), (enough, [], False, False, ""), (quota(), [there], False, False, goes_on), (quota(), [], True, False, not_known)):
        (root / "quota.json").write_text(json.dumps({"items": [held, *before, *more]}))
        if unreadable:  # kubectl gives what it may read, and fails
            (root / "no-pods").touch()
        r = _tools_alone_deploy(tree, SITE_TOOLS_ENABLED="true")
        assert r.returncode == stops and ("==> Notice: the namespace's quota" in r.stdout) is bool(says) and says in r.stdout
        if stops:
            assert _helm_log(tree).split("\n").count("upgrade") == changed and " apply " not in _helm_log(tree)
            assert "E_QUOTA_SHORT: the namespace's quota does not hold this release together with the pod of the site's tools. Nothing was changed.\n" + figures in r.stderr
    # Nor is it known where the cluster does not say whether it has quotas over several namespaces.
    (root / "no-pods").unlink()
    (root / "quota.json").write_text(json.dumps({"items": [enough, *before]}))
    for failing, notices in (("", 0), ("1", 1)):
        r = _part(tree, "KC=kubectl\ncheck_quota_for_site_tools dist", ("SITE_TOOLS_ENABLED", "true"), ("DISCOVERY_FAIL", failing))
        assert (r.returncode, r.stdout.count(not_known)) == (0, notices), r.stderr
    capsys.readouterr()

    def told(*quotas, pods=before) -> str:
        (dist / "quota-live.json").write_text(json.dumps({"items": [*quotas, *pods]}))
        code, out = quota_room.main([str(dist)]), capsys.readouterr().out.strip()
        assert code == ((4 if there in pods else 3) if out else 0)
        return out

    with_runner = quota(hard=f"{used + 3072}Mi", taken=f"{used + 1024}Mi")
    decompiler = {"kind": "Deployment", "metadata": {"name": "rag-decompiler", "annotations": {"meta.helm.sh/release-name": "mainframe-rag"}},
                  "spec": {"selector": {"matchLabels": {"app": "rag-decompiler"}}}}
    of_it = {**runner, "metadata": {"name": "d", "labels": {"app": "rag-decompiler"}}}  # 1Gi, as the runner
    foreign = {**decompiler, "metadata": {"name": "theirs"}}
    ends = {**of_it, "metadata": {**of_it["metadata"], "deletionTimestamp": "2026-12-31T00:00:00Z"}}
    in_use = {"hard": {"limits.memory": f"{used + 2048}Mi"}, "used": {"limits.memory": f"{used}Mi"}}
    over = {"kind": "AppliedClusterResourceQuota", "metadata": {"name": "over"}, "spec": {"quota": {"hard": {}}}, "status": {"total": in_use}}
    agent = [one for one in pods if one["metadata"]["name"].startswith("rag-agent-")]
    broken = [*before, {**agent[0], "metadata": {**agent[0]["metadata"], "name": "never-ready"}}]  # what a rollout that did not end left
    small = json.loads(json.dumps(agent))
    for one in small:
        one["spec"]["containers"][0]["resources"]["limits"]["memory"] = "1Gi"
    rest = [one for one in before if one not in agent]
    for short, *live in (
            # The corrected release and the way back need no pod beside those four, with the site's pod there, coming, or without room for it.
            ("", quota(hard=f"{used + 3072}Mi", taken=f"{used + 3072}Mi"), *broken, runner, there), ("", quota(hard=f"{used + 3072}Mi", taken=f"{used + 2048}Mi"), *broken),
            ("1Gi", quota(taken=f"{used + 2048}Mi"), *broken), ("1Gi", quota(taken=f"{used + 2048}Mi"), *broken, there),
            # Agent pods that grow from 1Gi to 2Gi: at the most three new ones stand beside one of before.
            ("", quota(taken=f"{used - 3072}Mi"), *rest, *small), ("1Mi", quota(hard=f"{used + 2047}Mi", taken=f"{used - 3072}Mi"), *rest, *small),
            ("", with_runner, *pods), ("", enough, *before), ("1Gi", quota(), *before),
            # Of several quotas each has to hold it, and one that counts other pods holds nothing back.
            ("1Gi", enough, quota(scopes=["NotTerminating"]), *before), ("", enough, quota(scopes=["Terminating"]), *before),
            ("", quota(scopeSelector={"matchExpressions": [{"scopeName": "PriorityClass", "operator": "In", "values": ["high"]}]}), *before),
            ("1Gi", over, *before), ("", {**over, "spec": {"quota": {"scopes": ["BestEffort"]}}}, *before),
            # The other names, and quantities as an API server writes them. 4 CPU: 2 for the site's pod, 2 for one more of the agent.
            ("1", quota("pods", "10", "9"), *before), ("250m", quota("cpu", "13100m", "13"), *before), ("", quota("requests.cpu", "13350m", "13"), *before),
            ("1", quota("limits.cpu", "35", "32"), *before), ("256Mi", quota("memory", str(512 * 2**20), "0"), *before), ("", quota("services", "1", "1"), *before),
            # A workload that this release takes away leaves its room, one of somebody else does not, and a pod that ends does.
            ("", quota(), *before, decompiler, of_it), ("1Gi", quota(), *before, foreign, of_it), ("", quota(), *before, ends),
            # Nothing runs yet: all of it is needed.
            ("111872Mi", quota(hard="0", taken="0"))):
        said = told(*[one for one in live if "Quota" in one["kind"]], pods=[one for one in live if "Quota" not in one["kind"]])
        assert f": {short} short" in said if short else not said, (short, said)
    four = yaml.safe_load(next(one for one in (dist / "agent-rendered.yaml").read_text().split("\n---\n") if "name: rag-agent\n" in one and "kind: Deployment" in one))
    # From four replicas on one may be missing, so a rollout needs no pod beside them.
    assert [quota_room.none_may_be_missing(four, replicas) for replicas in (0, 1, 3, 4)] == [False, True, True, False]
    # Any other workload with one pod of its own that this release may not change at all needs nothing.
    collector = {**four, "metadata": {"name": "otelcol"}, "spec": {**four["spec"], "replicas": 1, "selector": {"matchLabels": {"app": "otelcol"}}}}
    with (dist / "agent-rendered.yaml").open("a") as render:
        render.write("\n---\n" + yaml.safe_dump(collector))
    assert told(enough, pods=[*before, {**agent[0], "metadata": {"name": "c", "labels": {"app": "otelcol"}}}]) == ""
    assert ": 2Gi short" in told(enough)  # but one that comes with this release is counted
    # A part of the answer that is missing is not known, and no shortage.
    for unknown in ({"spec": {"hard": {"limits.memory": "1Gi"}}, "status": {"hard": {}, "used": {}}}, {"status": {"hard": {"limits.memory": "1Gi"}}}):
        (dist / "quota-live.json").write_text(json.dumps({"items": [quota(), {**quota(), **unknown}, *before]}))
        assert quota_room.main([str(dist)]) == 2, unknown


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
    off = _owui_deploy(tree, run=_rendered)
    assert off.returncode == 0, off.stderr
    rendered = (tree[0] / "dist" / "agent-rendered.yaml").read_text()
    assert "TOOL_RESEARCH" not in rendered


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
    """With z/OS reads off: the entry's Secret is checked like the read's Pipe secret."""
    r = _tools_alone_deploy(tree, **env)
    assert r.returncode != 0
    assert message in r.stderr
    assert "upgrade" not in _helm_log(tree)
    shown = r.stdout + r.stderr + _helm_log(tree)
    assert TOOLS_ENTRY_SECRET not in shown and "short-entry-7731" not in shown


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
    named: with z/OS reads off one value in both is refused, two values are not, and reads
    switched on with one value are refused then."""
    reused = "E_TOOL_RESEARCH_PIPE_SECRET_REUSED: Secret tools-pipe key pipe-secret holds the value of Secret zos-pipe"
    one = {"FAKE_PIPE_SECRET_B64": b64(TOOLS_ENTRY_SECRET), "run": _inputs}
    off = _tools_alone_deploy(tree, ZOS_READ_PIPE_SECRET="zos-pipe", **one)
    on = _zos_deploy(tree, **_TOOLS_ON, **one)
    for r in (off, on):
        assert r.returncode == 1 and reused in r.stderr
        assert TOOLS_ENTRY_SECRET not in r.stdout + r.stderr + _helm_log(tree)
    # The read's Secret not named while reads are off: nothing to compare. Named, with a value of its own: fine.
    for fine in (one, {**one, "ZOS_READ_PIPE_SECRET": "zos-pipe", "FAKE_PIPE_SECRET_B64": b64(ZOS_PIPE_SECRET)}):
        r = _tools_alone_deploy(tree, **fine)
        assert r.returncode == 0, r.stderr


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
    # The keys that are set and change nothing follow, as airgap:config check names them; none stops the deploy.
    r = _run(tree, *chosen.items(), ("RERANK_MODEL", "m"))
    assert r.returncode == 0, r.stderr
    idle = keys_without_effect({**chosen, "RERANK_MODEL": "m"})
    assert "RERANK_MODEL has no effect on the service: RERANK_ENABLED is off" in idle
    shown = "".join([*(f"==> {line}\n" for line in block), *(f"==> Notice: {line}\n" for line in idle)])
    assert r.stdout.count(shown) == 1
    agent = rendered_env((tree[0] / "dist" / "agent-rendered.yaml").read_text(), "agent")
    assert {name: agent[name] for name in chosen} == chosen
    # The next ordinary deploy without the keys renders none of them and says all the rest alone.
    off = _run(tree)
    assert off.returncode == 0 and off.stdout == r.stdout.replace(shown, "")
    assert "tunables" not in (off.stdout + off.stderr).lower() and " has no effect " not in off.stdout
    assert "tunables" not in (tree[0] / "dist" / "rosetta-release-values.yaml").read_text()
    assert not set(chosen) & set(rendered_env((tree[0] / "dist" / "agent-rendered.yaml").read_text(), "agent"))


def test_a_research_stage_budget_the_agent_would_not_start_with_fails_before_any_mutation(tree):
    """ADR-0013 D4: with research mode on the agent refuses to start unless its stage budget
    plus the timeouts of one search is strictly below the request deadline. The deploy stops
    before the release, so no rollout waits for a pod that exits. One second more is accepted and the pod gets the
    three values: the deploy with a site's settings."""
    r = _run(tree, ("RESEARCH_MODE_ENABLED", "true"), ("RESEARCH_STAGE_BUDGET_S", "120"), ("REQUEST_DEADLINE_S", "210"))
    assert r.returncode != 0
    assert ("FAIL: RESEARCH_MODE_ENABLED=true needs REQUEST_DEADLINE_S above 210: the agent refuses to start unless "
            "its research stage budget (120 s) plus the timeouts of one search (90 s) is strictly below the request "
            "deadline (ADR-0013 D4), and REQUEST_DEADLINE_S stays below 300. Set REQUEST_DEADLINE_S, or set "
            "RESEARCH_MODE_ENABLED=false\n") in r.stderr
    assert "upgrade" not in _helm_log(tree)
    assert not (tree[0] / "dist" / "rosetta-release-values.yaml").exists()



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


def _cookie_judged(tree, *env):
    """The check of the retired console's cookie Secret, without the rest of a deploy."""
    return _part(tree, 'resolve_deploy_inputs\nKC=kubectl\ncheck_retired_console_cookie\necho "in use: $RETIRED_COOKIE_IN_USE"', *env)


def test_unused_cookie_secret_refuses_the_next_deploy_before_any_change(tree):
    r = _run(tree, ("COOKIE_PRESENT", "1"), ("LIVE_AGENT_SECRETS", "rag-agent-tls"))
    assert r.returncode != 0
    assert "delete secret rag-agent-oauth-cookie" in r.stderr
    assert _mutations(tree) == []
    # Next ordinary run once the operator deleted it.
    again = _cookie_judged(tree, ("LIVE_AGENT_SECRETS", "rag-agent-tls"))
    assert again.returncode == 0 and again.stdout.endswith("in use: 0\n"), again.stderr


def test_a_retry_after_a_failed_first_rollout_keeps_the_cookie_secret_the_old_pods_mount(tree):
    """The failed upgrade already replaced the Deployment spec, but the previous release's
    pods still run with the Secret and a rollback needs it: the retry is not refused. What a deploy does with a Secret
    in use: the upgrade that removes what the release before left."""
    retry = _cookie_judged(tree, ("COOKIE_PRESENT", "1"), ("LIVE_AGENT_SECRETS", "rag-agent-tls"),
                           ("LIVE_POD_SECRETS", "rag-agent-tls rag-agent-oauth-cookie"))
    assert retry.returncode == 0 and retry.stdout.endswith("in use: 1\n"), retry.stderr
    # Once no pod mounts it, the next run refuses until the operator deletes it.
    after = _cookie_judged(tree, ("COOKIE_PRESENT", "1"), ("LIVE_AGENT_SECRETS", "rag-agent-tls"), ("LIVE_POD_SECRETS", "rag-agent-tls"))
    assert after.returncode != 0
    assert "delete secret rag-agent-oauth-cookie" in after.stderr


def test_unreadable_cookie_secret_refuses_before_any_change(tree):
    r = _run(tree, ("COOKIE_READ_FAIL", "1"))
    assert r.returncode != 0
    assert "rag-agent-oauth-cookie" in r.stderr and "secrets is forbidden" not in r.stderr
    assert _mutations(tree) == []


def _serving_secret_retired(tree, *env):
    """That step of a deploy alone. When a deploy takes it: the upgrade that removes what the release before left."""
    return _part(tree, "resolve_deploy_inputs\nKC=kubectl\nretire_console_serving_secret", ("TLS_SECRET", "rag-agent-tls/rag-agent"), *env)


def test_serving_secret_that_cannot_be_deleted_fails_with_the_command(tree):
    r = _serving_secret_retired(tree, ("TLS_DELETE_FAIL", "1"))
    assert r.returncode != 0
    assert "delete secret rag-agent-tls" in r.stderr


def test_serving_secret_still_requested_by_the_service_is_not_deleted(tree):
    r = _serving_secret_retired(tree, ("LIVE_SERVING_CERT", "rag-agent-tls"))
    assert r.returncode != 0
    assert "delete\nsecret\nrag-agent-tls" not in _helm_log(tree)
    assert "still requests" in r.stderr
