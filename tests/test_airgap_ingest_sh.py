"""scripts/airgap/ingest.sh: what it refuses, the Job it renders, and its watch over the running Job.

Hermetic: real Helm renders the chart, and the cluster is one shell script over a few files."""

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

import pytest
import yaml
from scripts.airgap import check_ingest_patch

from tests.helpers_airgap import (
    D53595E_SHAPED_ENV,
    REPO,
    RETIRED_ENV_KEYS,
    STUB_TOOL,
    assert_no_placeholders,
    assert_pull_secret_wired,
    connected_checkout,
    copy_gap_tools,
    gap_release_anchor,
    gap_release_key,
    hold_preload,
    install_rendering_helm,
    installed_workspace,
    make_bin_tree,
    record_gap_promotion,
    release_anchor,
    release_identity,
    rendered_container,
    rendered_env,
    retired_keys_listed,
    run_sh,
    session_processes,
    sha256_bytes,
    system_path,
    write_client_stub,
    write_git_identity_stub,
    write_signed_manifest,
    write_stub,
)
from tests.helpers_posix_shells import fork_window_proof

IMAGE_SHA = "d" * 40

# A Job is never both Complete and Failed: the failed-Job probe waits (until the
# launcher stops it) while every other call, the complete wait included, succeeds.
STUB_BIN = """#!/bin/sh
printf '%s\\n' "$@" >> "$KC_LOG"
case "$*" in *--for=condition=failed*) exec sleep 60 ;; esac
exit 0
"""


@pytest.fixture
def ingest_tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "ingest.sh", "map_values.py"])
    for name in ("kubectl", "oc"):
        write_client_stub(tmp_path / "bin" / name, STUB_BIN)
    # Real Helm renders the chart; cluster mutations remain stubbed.
    write_stub(tmp_path / "bin" / "helm", STUB_TOOL)
    install_rendering_helm(tmp_path)
    return tmp_path, tmp_path / "kc-args.log"


@pytest.fixture
def watch_tree(tmp_path):
    """No more than _watch needs."""
    for name in ("bin", "dist", "scripts/airgap"):
        (tmp_path / name).mkdir(parents=True)
    for name in ("common.sh", "one_shot_job.sh"):
        shutil.copy(REPO / "scripts/airgap" / name, tmp_path / "scripts/airgap")
    return tmp_path, None


def _run_ingest(tree, *extra_env, policy: tuple[str, str, str] | None = ("1", "1", "1"), runner=run_sh):
    """`policy` defaults to the explicit 1/1/1 selection; None leaves the checked-in
    production preset."""
    tmp_path, kc_log = tree
    env = {
        "PATH": system_path(tmp_path / 'bin'),
        "KC_LOG": str(kc_log),
        "IMAGE_SHA": IMAGE_SHA,
        "INTERNAL_REGISTRY": "reg.internal:5000",
        "NAMESPACE": "test-ns",
        "STORAGE_CLASS": "gp3-csi",
        "CORPUS_PVC": "my-manuals-pvc",
        "EMBED_MODEL": "test-embed",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "OPENWEBUI_ENABLED": "false",  # default-on (ADR-0008): fixtures opt out explicitly
        "AIRGAP_DRYRUN": "1",
    }
    if policy is not None:
        (
            env["QDRANT_SHARD_NUMBER"],
            env["QDRANT_REPLICATION_FACTOR"],
            env["QDRANT_WRITE_CONSISTENCY_FACTOR"],
        ) = policy
    for k, v in extra_env:
        env[k] = v
    connected_checkout(env, {k for k, _ in extra_env})
    return runner(tmp_path / "scripts" / "airgap" / "ingest.sh", env, tmp_path)


def _rendered(tree):
    return (tree[0] / "dist/ingest-rendered.yaml").read_text()


def _ref(name, key):
    return {"secretKeyRef": {"name": name, "key": key}}


OLD_UID = "0a000000-0000-4000-8000-00000000000a"
NEW_UID = "0b000000-0000-4000-8000-00000000000b"

# At most one job/ingest: the file `job` holds uid|deletionTimestamp|conditions between runs. OUTCOME is what the Job does
# while the launcher waits; its first pod fails and its second goes on. A client that blocks leaves a file NAME-lasts.
# The launcher may kill a client of its observers at any moment, as it may kubectl, which is one process: such a client
# starts no program of its own, which would outlive it for a moment and look like an observer left behind.
CLUSTER = r"""#!/bin/sh
printf '%s\n' "$*" >> operations
uid() { v=; [ ! -e job ] || IFS='|' read -r v _ < job; printf %s "$v"; }
ends() { echo "$(uid)||$1=True," > job; }
until_there() { until [ -e "$1" ]; do /bin/sleep 0.02; done; }
lasts() { : > "$1-lasts"; exec /bin/sleep 60; }
case "$*" in
  *'get pvc ingest-work'*) echo persistentvolumeclaim/ingest-work ;;
  *'get job ingest --ignore-not-found --request-timeout=30s '*deletionTimestamp*) [ "$READ" != fails ] || exit 1; [ ! -e job ] || cat job ;;
  *'get job ingest'*creationTimestamp*) echo 2026-01-02T03:04:05Z ;;
  *'get job ingest'*uncountedTerminatedPods*) printf %s "$COUNTERS" ;;
  *'get job ingest'*status.active*) printf %s "${COUNTERS%%\{*}" ;;
  *'get job ingest --ignore-not-found '*) [ "$READ" != fails-next ] || [ ! -e asked ] || exit 1; : > asked; uid ;;
  *'get job ingest'*) [ "$READ" != fails ] || exit 1; uid ;;
  *"get events --field-selector involvedObject.uid=$REFUSED_UID,"*)
    printf '%s\n' "$EVENT"; [ "$EVENTS" != fail ] || exit 1 ;;
  *'get events --field-selector involvedObject.uid='*) [ "$OUTCOME" != deleted ] || rm -f job ;;
  *'get events --field-selector '*) printf '%s\n' "$EVENT" ;;  # it names no uid: the events of earlier Jobs too
  *"get pods -l batch.kubernetes.io/controller-uid=$NEW_UID "*) printf %s "$PODS" ;;
  *'get pods -l job-name=ingest '*)
    [ "$LOOK" != lasts ] || lasts follower
    echo 'ingest-first Failed'
    [ ! -e first-followed ] || echo 'ingest-second Running' ;;
  *'logs -f ingest-first') echo 'first pod failure'; : > first-followed; exit 1 ;;
  *'logs -f ingest-second') echo 'second pod progress'; lasts follower ;;
  *'logs job/ingest --tail=1 '*) printf 'earlier\n{"path": "x.pdf", "action": "upsert"}\033[2J\n' ;;
  'delete --raw '*' --request-timeout=30s')
    [ "$DELETE" != lasts ] || lasts delete
    [ "$DELETE" != refused ] || exit 1
    [ "$DELETE" != raced ] || echo '0e000000-0000-4000-8000-00000000000e||' > job
    grep -q "\"Foreground\".*\"uid\":\"$(uid)\"" dist/ingest-delete-options.json || exit 1
    # The Job stays until its pod, which may hold the publisher lock, has stopped.
    echo "$(uid)|2026-01-02T03:04:06Z|" > job ;;
  *'wait --for=delete job/ingest --timeout=300s '*) rm -f job ;;
  'apply -f dist/ingest-rendered.yaml') [ ! -e job ] || exit 24; [ "$(tail -n1 bin/kubectl.lock)" = take ] || exit 25
    echo "$NEW_UID||" > job ;;
  *"wait --for=condition=failed job/ingest --timeout=${INGEST_TIMEOUT}s")
    [ "$OUTCOME" = fails ] || lasts failed
    until_there follower-lasts; until_there complete-lasts; ends Failed ;;
  *"wait --for=condition=complete job/ingest --timeout=${INGEST_TIMEOUT}s")
    # A stop that cannot be recorded reaches only an observer that already stands.
    [ "$DIST" != read-only ] || { until_there failed-lasts; until_there follower-lasts; until_there pause-5-lasts; chmod 555 dist; }
    case "$OUTCOME" in
      completes) ends Complete ;;
      completes-after-the-check) until_there paused-5; ends Complete ;;
      completes-in-the-hold) until_there "$HOLD_STARTED"; /bin/sleep 0.2; ends Complete ;;
      completes-as-the-wait-ends) ends Complete; exit 1 ;;
      gone) rm job; exit 1 ;;
      open) until_there paused-2; exit 1 ;;
      *) [ "$DIST" != read-only-at-the-stop ] || {
             trap 'chmod 555 dist; kill "$!"; wait; exit 143' TERM
             /bin/sleep 60 & : > complete-lasts; wait
         }
         lasts complete ;;
    esac ;;
esac
"""
# The pauses of the watch: 2 s between two looks for pods, 5 s between two quota checks. The first of each ends at once.
PAUSE = """#!/bin/sh
[ -e "paused-$1" ] || { : > "paused-$1"; exit; }
: > "pause-$1-lasts"
exec /bin/sleep 60
"""


@contextlib.contextmanager
def _session(script, args, env, tree):
    """The script in a session of its own, which ends with the test at the latest."""
    write_client_stub(tree / "bin/kubectl", CLUSTER)
    write_stub(tree / "bin/sleep", PAUSE)
    env = {"NEW_UID": NEW_UID, "OUTCOME": "completes", "INGEST_TIMEOUT": "3600", **env}
    proc = subprocess.Popen(["sh", str(script), *args], env=env, cwd=tree, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        yield proc
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate(timeout=5)
        if (tree / "dist").exists():
            (tree / "dist").chmod(0o755)


def _ingest(ingest_tree, *args, **env):
    """The whole of ingest.sh against CLUSTER."""
    return _run_ingest(ingest_tree, ("AIRGAP_DRYRUN", "0"), *env.items(),
                       runner=lambda script, env, tree: _session(script, args, env, tree))


def _part(tree, lines, **env):
    """These shell lines alone, after two of the files that ingest.sh sources."""
    (tree[0] / "dist").mkdir(exist_ok=True)
    script = tree[0] / "scripts/airgap/part.sh"
    script.write_text(f'. "$(dirname -- "$0")/common.sh"\n. "$(dirname -- "$0")/one_shot_job.sh"\n{lines}')
    return _session(script, (), {"PATH": system_path(tree[0] / "bin"), "NAMESPACE": "test-ns", **env}, tree[0])


def _watch(tree, **env):
    """The last step of ingest.sh alone: it watches the Job that was just applied."""
    (tree[0] / "job").write_text(f"{NEW_UID}||\n")
    return _part(tree, 'KC=kubectl\nwatch_one_shot_job ingest "$INGEST_TIMEOUT" airgap:ingest follow\n', **env)


def _end(proc, within=15):
    """Its exit code and output, once it and every process that it started have ended."""
    try:
        stdout, stderr = proc.communicate(timeout=within)
    except subprocess.TimeoutExpired:
        pytest.fail(f"still running: {session_processes(proc.pid)}")
    assert session_processes(proc.pid) == [], f"an observer outlived the launcher (exit {proc.returncode})"
    return proc.returncode, stdout, stderr


def _watched(tree, **env):
    with _watch(tree, **env) as proc:
        return _end(proc)


def _said(tree, lines, **env):
    with _part(tree, lines, **env) as proc:
        code, stdout, stderr = _end(proc)
    assert code == 0, stderr
    return stdout


def _launch(ingest_tree, *args, **env):
    """One run of ingest.sh against the Job that the run before it left: exit code, stderr, the changes it asked for."""
    operations = ingest_tree[0] / "operations"
    operations.write_text("")
    with _ingest(ingest_tree, *args, **env) as proc:
        code, _, stderr = _end(proc)
    return code, stderr, re.findall(r"^(?:-n \S+ )?(delete|apply|create|patch) ", operations.read_text(), re.MULTILINE)


def _until(tree, proc, *clients):
    deadline = time.monotonic() + 15
    while missing := [name for name in clients if not (tree[0] / f"{name}-lasts").exists()]:
        assert proc.poll() is None, proc.communicate()
        assert time.monotonic() < deadline, f"{missing} did not start"
        time.sleep(.01)


# ------------------------------------------------------------ the rendered Job

def test_ingest_dryrun_renders_clean_manifest(ingest_tree):
    r = _run_ingest(ingest_tree)
    assert r.returncode == 0, r.stderr
    rendered = _rendered(ingest_tree)
    assert_no_placeholders(rendered)
    assert "claimName: my-manuals-pvc" in rendered
    assert "imagePullSecrets: []" in rendered
    # The writer key, and the header for the bundled OpenObserve: no other Secret.
    assert rendered.count("secretKeyRef") == 2
    job = rendered_container(rendered, "ingest")
    assert job["image"] == f"reg.internal:5000/rosetta-ingest:{IMAGE_SHA}"
    assert job["args"] == ["--src", "/corpus", "--progress", "/work/inventory.jsonl"]
    assert job["resources"] == yaml.safe_load((REPO / "charts/rosetta/values.yaml").read_text())["ingest"]["resources"]
    expected = {
        "QDRANT_API_KEY": _ref("qdrant-apikey", "api-key"),
        "EMBED_BASE_URL": "http://vllm:8000/v1", "EMBED_MODEL_REVISION": "rev-1", "IMAGE_SHA": IMAGE_SHA,
        "INGEST_WORKERS": "4", "CONTEXTUAL_EMBED_ENABLED": "false", "CONTEXT_LLM_MODEL": "",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://openobserve:5080/api/default",
        "OTEL_EXPORTER_OTLP_HEADERS": _ref("openobserve-credentials", "otlp-headers"),
        "OTEL_SERVICE_NAME": "rosetta-ingest",
        "EMBED_API_KEY": None, "CONTEXT_LLM_API_KEY": None, "RERANK_API_KEY": None,
        "INGEST_ALIAS_PUBLISH": None,  # retired
    }
    env = rendered_env(rendered, "ingest")
    assert {name: env.get(name) for name in expected} == expected
    assert "Gateway keys off" in r.stdout
    # The launcher waits as long as the Job may run.
    common = (REPO / "scripts/airgap/common.sh").read_text()
    deadline = re.search(r"^INGEST_JOB_DEADLINE_S=\$\{INGEST_JOB_DEADLINE_S:-(\d+)\}$", common, re.MULTILINE).group(1)
    assert f"job/ingest --timeout={deadline}s" in r.stdout
    assert "the Job may run on after this launcher stops waiting" not in r.stdout


FILE_PEERS = "http://peer-0:6333, http://peer-1:6333,\n\thttp://peer-2:6333"
SITE_ENV = f"""\
CORPUS_PVC=file-pvc-should-lose
INGEST_TIMEOUT=7200
PULL_SECRET=custom-registry-secret
GATEWAY_API_KEY_SECRET=gateway-api-keys
OTEL_EXPORTER_OTLP_ENDPOINT=http://collector.platform:4318
QDRANT_SHARD_NUMBER=5
QDRANT_REPLICATION_FACTOR=4
QDRANT_PEER_URLS='{FILE_PEERS}'
OPENWEBUI_SECRET=owui-secrets
OPENWEBUI_HOST=docs.apps.example.internal
OPENWEBUI_OIDC_PROVIDER_URL=https://idp.example.internal/.well-known/openid-configuration
OPENWEBUI_OIDC_CLIENT_ID=docs-frontend
OPENWEBUI_OIDC_ALLOWED_ROLES=staff
OPENWEBUI_OIDC_ADMIN_ROLES=docs-admins
OPENWEBUI_IDP_EGRESS_CIDRS=10.20.0.0/24
SPLUNK_GATEWAY_ENABLED=true
SPLUNK_GATEWAY_SECRET=splunk-gw
GITLAB_GATEWAY_ENABLED=true
GITLAB_GATEWAY_SECRET=gitlab-gw
ZOS_READ_ENABLED=true
ZOS_READ_SECRET=zos-read
ZOS_FTP_TRANSPORT_MODE=ftps
ZOS_FTP_CA_FILE=/nonexistent/zq-site-ca.pem
DECOMPILER_ENABLED=true
DECOMPILER_SECRET=decompiler
TOOL_RESEARCH_ENABLED=true
TOOL_RESEARCH_TOOLS=dataset_read,manuals_search
TOOL_RESEARCH_PIPE_SECRET=tool-research-pipe
"""


def test_ingest_with_the_seven_openwebui_inputs_renders_only_the_job(ingest_tree):
    """A site with every part on. The Job takes its own settings from the caller, the file and the preset, in this
    order. The parts that only deploy renders are off for it: none of their inputs is asked for."""
    from rosetta.ingest.early_refusal import _retirement

    tree, kc_log = ingest_tree
    shutil.copy(REPO / "scripts/airgap/collection-policy.env", tree / "scripts/airgap")
    # The settings that a refused ingest prints go into the file as they are.
    printed = _retirement("SA22-0000-00", "ibm|zos|2.5|abc", approved=False).partition("run: ")[2].split(" and ")
    (tree / "site.env").write_text(SITE_ENV + "\n".join(printed) + "\n", encoding="utf-8")
    r = _run_ingest(ingest_tree, ("AIRGAP_ENV", str(tree / "site.env")), ("AIRGAP_DRYRUN", "true"),
                    ("OPENWEBUI_ENABLED", "true"), ("QDRANT_SHARD_NUMBER", "2"), policy=None)
    assert r.returncode == 0, r.stderr
    rendered = _rendered(ingest_tree)
    assert_no_placeholders(rendered)
    assert "claimName: my-manuals-pvc" in rendered and "file-pvc-should-lose" not in rendered
    assert_pull_secret_wired(rendered, "custom-registry-secret")
    assert rendered_container(rendered, "ingest")["args"][-3:] == [
        "--retire-doc", "SA22-0000-00@ibm|zos|2.5|abc", "--authorize-from-catalog"]
    expected = {
        "QDRANT_SHARD_NUMBER": "2", "QDRANT_REPLICATION_FACTOR": "4", "QDRANT_WRITE_CONSISTENCY_FACTOR": "2",
        "QDRANT_PEER_URLS": FILE_PEERS, "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector.platform:4318",
        "EMBED_API_KEY": _ref("gateway-api-keys", "embed-api-key"),
        "CONTEXT_LLM_API_KEY": _ref("gateway-api-keys", "context-llm-api-key"),
        "LLM_API_KEY": None, "RERANK_API_KEY": None,  # the Job calls neither model
    }
    env = rendered_env(rendered, "ingest")
    assert {name: env.get(name) for name in expected} == expected
    assert "Gateway keys wired" in r.stdout
    values = (tree / "dist/rosetta-ingest-values.yaml").read_text()
    assert [part for part in ("teamTools", "zosRead", "toolResearch") if part in values] == []
    assert [part for part in ("rag-openwebui", "rag-splunk-gateway", "rag-gitlab-gateway", "rag-mcp-ftp")
            if part in rendered] == []
    assert "ROUTE_DESTINATION_CA_FILE" not in r.stderr
    # Another spelling of a preview is one too.
    assert "[dryrun]" in r.stdout and not kc_log.exists()
    assert "job/ingest --timeout=7200s" in r.stdout
    assert "the Job may run on after this launcher stops waiting" in r.stdout


def test_ingest_direct_peers_roundtrip_and_precedence(ingest_tree):
    """On Task's command line: a value keeps its blanks, and beats the environment, which beats the file."""
    tree, _ = ingest_tree
    shutil.copy(REPO / "Taskfile.yml", tree)
    shutil.copytree(REPO / "taskfiles", tree / "taskfiles")
    (tree / "site.env").write_text("GATEWAY_BASE_URL=https://file-gateway/v1\nGATEWAY_API_KEY_SECRET_KEY=file-key\n"
                                   "QDRANT_PEER_URLS=http://file-peer:6333\n")
    peers = " http://override-0:6333 ,\thttp://override-1:6333,http://override-2:6333 "

    def task(script, env, cwd):
        cli = (f"QDRANT_PEER_URLS={peers}", "GATEWAY_BASE_URL=https://sample-api/v1", "GATEWAY_API_KEY_SECRET_KEY=api-key")
        return subprocess.run([str(REPO / ".tools/bin/task"), "airgap:ingest", *cli], env=env, cwd=cwd, text=True,
                              capture_output=True, check=False)

    r = _run_ingest(ingest_tree, ("AIRGAP_ENV", str(tree / "site.env")), ("GATEWAY_BASE_URL", "https://ambient-gateway/v1"),
                    ("GATEWAY_API_KEY_SECRET", "shared"), ("EMBED_BASE_URL", ""), ("EMBED_MODEL", "embedding-v1"),
                    ("CONTEXTUAL_EMBED_ENABLED", "true"), ("CONTEXT_LLM_MODEL", "fast"),
                    policy=("6", "3", "2"), runner=task)
    assert r.returncode == 0, r.stderr
    expected = {
        "QDRANT_PEER_URLS": peers, "EMBED_BASE_URL": "https://sample-api/v1", "EMBED_MODEL": "embedding-v1",
        "CONTEXT_LLM_BASE_URL": "https://sample-api/v1", "CONTEXT_LLM_MODEL": "fast",
        "EMBED_API_KEY": _ref("shared", "api-key"), "CONTEXT_LLM_API_KEY": _ref("shared", "api-key"),
    }
    env = rendered_env(_rendered(ingest_tree), "ingest")
    assert {name: env.get(name) for name in expected} == expected


def test_ingest_retire_docs_preserves_interior_spaces_in_product_label(ingest_tree):
    """The blanks around an entry go, those inside stay, and the publisher's plan takes the arguments."""
    from rosetta.ingest.identity import source_rev_key
    from rosetta.ingest.inventory import InventoryRecord
    from rosetta.ingest.publish import plan_approved_removals

    rev = source_rev_key("IBM", "z/OS communications server", "3.1", "a" * 64)
    assert "z/os communications server" in rev
    r = _run_ingest(ingest_tree, ("INGEST_REINGEST", "true"),
                    ("INGEST_RETIRE_DOCS", f"  SA23-1380-09@{rev}  ,\n  SA22-0000-00  "))
    assert r.returncode == 0, r.stderr
    rendered = _rendered(ingest_tree)
    assert_no_placeholders(rendered)
    args = rendered_container(rendered, "ingest")["args"]
    entries = [f"SA23-1380-09@{rev}", "SA22-0000-00"]
    assert args[-5:] == ["--reingest", "--retire-doc", entries[0], "--retire-doc", entries[1]]
    stored = {f"/corpus/{doc_id}.pdf": InventoryRecord(
        path=f"/corpus/{doc_id}.pdf", sha256="a" * 64, rules_version="r" * 16, status="upserted", chunks=1,
        doc_id=doc_id, source_rev=source_rev) for doc_id, source_rev in (("SA23-1380-09", rev), ("SA22-0000-00", "rev2"))}
    plan, retired = plan_approved_removals((args[-3], args[-1]), stored)
    assert retired == frozenset({"SA23-1380-09", "SA22-0000-00"})
    assert plan["SA23-1380-09"]["revs"] == {rev}
    assert plan["SA22-0000-00"]["whole"] is True


def test_production_preset_is_the_owner_decision():
    """6 shards, 3 replicas, 2 acknowledged writes: a decision of the owner, not a default. Local lanes override it."""
    lines = (REPO / "scripts/airgap/collection-policy.env").read_text().splitlines()
    assert {"QDRANT_SHARD_NUMBER=6", "QDRANT_REPLICATION_FACTOR=3", "QDRANT_WRITE_CONSISTENCY_FACTOR=2"} <= set(lines)


# -------------------------------------------------------------------- refusals

@pytest.mark.parametrize(("extra_env", "message"), [
    pytest.param({"EMBED_MODE": "hash"}, "EMBED_MODE=hash is CI/dev only", id="ingest_hash_embeddings_fail_closed"),
    pytest.param({"EMBED_MODEL_REVISION": "  "}, "EMBED_MODEL_REVISION must be a non-blank",
                 id="ingest_whitespace_embed_revision_fails_closed"),
    pytest.param({"INGEST_RETIRE_DOCS": "SA22-0000-00@"}, "empty side of '@'",
                 id="ingest_retire_docs_empty_side_fails_closed"),
    pytest.param({"INGEST_RETIRE_DOCS": 'SA22-0000-00"bad'}, "malformed INGEST_RETIRE_DOCS",
                 id="ingest_malformed_retire_docs_fails_closed"),
    pytest.param({"INGEST_AUTHORIZE_FROM_CATALOG": "true"}, "INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS",
                 id="ingest_authorize_without_retire_docs_fails_closed"),
    pytest.param({"INGEST_REINGEST": "maybe"}, "must be true/false", id="ingest_invalid_maintenance_bool_fails_closed"),
    pytest.param({"INGEST_TIMEOUT": "1h"}, "INGEST_TIMEOUT must be a whole number of seconds",
                 id="ingest_malformed_timeout_fails_closed"),
    pytest.param({"AIRGAP_DRYRUN": "on"}, "AIRGAP_DRYRUN must be", id="ingest_unknown_dryrun_value_fails_closed"),
    pytest.param({"STORAGE_CLASS": "nfs-storage-class"}, "looks like NFS", id="ingest_refuses_nfs_storage"),
    pytest.param({"CORPUS_PVC": ""}, "required variables unset: CORPUS_PVC", id="ingest_missing_corpus_pvc_fails_closed"),
    pytest.param({"GATEWAY_API_KEY_SECRET": "Bad_Name!"}, "GATEWAY_API_KEY_SECRET must be a DNS-subdomain name",
                 id="ingest_gateway_secret_bad_name_fails_closed"),
    pytest.param({"INGEST_MEMORY_LIMIT": "500m"}, "INGEST_MEMORY_LIMIT", id="ingest_invalid_sizing_fails_closed"),
    # No preset in this tree: never a silent 1/1/1.
    pytest.param({"QDRANT_SHARD_NUMBER": "", "QDRANT_REPLICATION_FACTOR": "", "QDRANT_WRITE_CONSISTENCY_FACTOR": ""},
                 "collection distribution policy is incomplete", id="ingest_collection_policy_absent_fails_closed"),
    pytest.param({"QDRANT_SHARD_NUMBER": "6", "QDRANT_REPLICATION_FACTOR": "3", "QDRANT_WRITE_CONSISTENCY_FACTOR": "2"},
                 "FAIL: QDRANT_PEER_URLS is empty but the collection distribution policy is not 1/1/1: ",
                 id="ingest_direct_peers_never_inferred_fails_closed"),
])
def test_invalid_configuration_fails_closed(ingest_tree, extra_env, message):
    result = _run_ingest(ingest_tree, *extra_env.items())
    assert result.returncode == 1, result.stderr
    assert message in result.stderr
    assert not (ingest_tree[0] / "dist/ingest-rendered.yaml").exists() and not ingest_tree[1].exists()


def test_ingest_collection_policy_invalid_fails_closed(watch_tree):
    """The judging function alone; test_invalid_configuration_fails_closed shows that ingest.sh asks it."""
    said = _said(watch_tree, """\
for copies in two 0 -1 1.5 2x 1 2; do
    (QDRANT_REPLICATION_FACTOR=$copies; validate_collection_policy required; echo "$copies is taken") 2>&1 || true
done
""", QDRANT_SHARD_NUMBER="1", QDRANT_WRITE_CONSISTENCY_FACTOR="2")
    *malformed, too_few, taken = said.splitlines()
    assert malformed == [f"FAIL: QDRANT_REPLICATION_FACTOR must be a positive integer (got '{copies}')"
                         for copies in ("two", "0", "-1", "1.5", "2x")]
    assert "writes could never acknowledge" in too_few
    assert taken == "2 is taken"


def test_ingest_qdrant_readonly_key_fails_closed(ingest_tree):
    """The ingest writes: a read-only key in the render stops the run, beside the writer key or in its place."""
    template = ingest_tree[0] / "charts/rosetta/templates/ingest-job.yaml"
    writer = "                  key: api-key\n"
    text = template.read_text()
    assert writer in text
    template.write_text(text.replace(writer, writer + """\
            - name: QDRANT_READ_API_KEY
              valueFrom:
                secretKeyRef:
                  key: read-only-api-key
                  name: qdrant-apikey
"""))
    r = _run_ingest(ingest_tree)
    assert r.returncode == 1
    assert "wires a read-only Qdrant key into the ingest path" in r.stderr
    (ingest_tree[0] / "in-its-place.yaml").write_text(text.replace("key: api-key", "key: read-only-api-key"))
    with _part(ingest_tree, "check_ingest_qdrant_key in-its-place.yaml ingest\n") as proc:
        code, _, stderr = _end(proc)
    assert code == 1
    assert "must wire QDRANT_API_KEY to secretKeyRef key api-key" in stderr


def test_ingest_refuses_a_d53595e_shaped_env_before_any_cluster_call(ingest_tree):
    tree, kc_log = ingest_tree
    (tree / "d53595e.env").write_text(D53595E_SHAPED_ENV)
    r = _run_ingest(ingest_tree, ("AIRGAP_ENV", str(tree / "d53595e.env")))
    assert r.returncode != 0, r.stdout
    assert sorted(retired_keys_listed(r.stderr)) == sorted(RETIRED_ENV_KEYS), r.stderr
    assert "sentinel-" not in r.stdout + r.stderr
    assert not kc_log.exists() and not list(tree.glob("dist/*rendered*"))


# ------------------------------------------- sizing, and the patch of a CI rehearsal

PATCHING_KUBECTL = f"""#!{sys.executable}
import json, sys, yaml
args = sys.argv[1:]
if args[:2] != ["patch", "--local"]:
    sys.exit(0)

def merge(base, patch):
    if isinstance(base, dict) and isinstance(patch, dict):
        out = dict(base)
        for key, value in patch.items():
            out[key] = merge(base[key], value) if key in base else value
        return out
    if (isinstance(base, list) and isinstance(patch, list)
            and all(isinstance(x, dict) and "name" in x for x in base + patch)):
        out = [dict(x) for x in base]
        for item in patch:
            for index, existing in enumerate(out):
                if existing["name"] == item["name"]:
                    out[index] = merge(existing, item)
                    break
            else:
                out.append(item)
        return out
    return patch

doc = yaml.safe_load(open(args[args.index("-f") + 1]))
sys.stdout.write(yaml.safe_dump(merge(doc, json.loads(args[args.index("-p") + 1]))))
"""
SIZES = {"requests": {"cpu": "750m", "memory": "3Gi"}, "limits": {"cpu": "3", "memory": "6Gi"}}
SIZING = {"INGEST_CPU_REQUEST": "750m", "INGEST_MEMORY_REQUEST": "3Gi", "INGEST_CPU_LIMIT": "3", "INGEST_MEMORY_LIMIT": "6Gi"}


def _job(pod=None, **fields):
    """A Job, or a patch of one, with these fields in its container and in its pod."""
    return {"spec": {"template": {"spec": {"containers": [{"name": "ingest", **fields}], **(pod or {})}}}}


def _patch(tree, patch):
    """The settings of a run with this patch, and a client that applies one."""
    write_stub(tree[0] / "bin/kubectl", PATCHING_KUBECTL)
    (tree[0] / "patch.json").write_text(json.dumps(patch))
    return "INGEST_EXTRA_PATCH", str(tree[0] / "patch.json")


def test_ingest_sizing_equals_what_the_resource_patch_produced(ingest_tree):
    """Neither run takes the digest that the caller's shell names: nothing has proven it."""
    jobs = []
    for sizing in ((_patch(ingest_tree, _job(resources=SIZES)), ("CI_REHEARSAL", "1"),
                    ("IMAGE_DIGEST_INGEST", "sha256:" + "1" * 64)), SIZING.items()):
        r = _run_ingest(ingest_tree, *sizing)
        assert r.returncode == 0, r.stderr
        jobs.append(rendered_container(_rendered(ingest_tree), "ingest"))
    assert jobs[0] == jobs[1]
    assert jobs[0]["resources"] == SIZES


def test_extra_patch_is_refused_without_ci_rehearsal(ingest_tree):
    """The opt-in counts in the process environment only, because airgap.env travels to the air gap. The refusal names
    the keys that a site uses instead."""
    (ingest_tree[0] / "airgap.env").write_text("CI_REHEARSAL=1\n")
    r = _run_ingest(ingest_tree, _patch(ingest_tree, _job(resources=SIZES)))
    assert r.returncode == 1
    assert "INGEST_EXTRA_PATCH is a CI-rehearsal override" in r.stderr
    assert [key for key in SIZING if key not in r.stderr] == []
    assert "cpu: 750m" not in _rendered(ingest_tree)


def test_hostile_patch_is_refused_after_the_patch_is_applied(ingest_tree):
    r = _run_ingest(ingest_tree, _patch(ingest_tree, _job(env=[{"name": "EMBED_MODE", "value": "hash"}])), ("CI_REHEARSAL", "1"))
    assert r.returncode == 1
    assert "INGEST_EXTRA_PATCH may only change container resources" in r.stderr
    assert "EMBED_MODE" not in rendered_env(_rendered(ingest_tree), "ingest")


def test_the_patch_check_accepts_changed_resources_only(tmp_path):
    ingest = {"image": "reg.internal/ingest:1", "resources": {"limits": {"cpu": "16"}}, "env": [{"name": "DENSE_DIM", "value": "768"}]}
    hash_mode = _job(**{**ingest, "env": [{"name": "EMBED_MODE", "value": "hash"}]})
    changed = {
        "hash mode": hash_mode,
        "hash allowed": _job(**{**ingest, "env": [*ingest["env"], {"name": "ALLOW_HASH_MODE", "value": "true"}]}),
        "image": _job(**{**ingest, "image": "evil.example/ingest:latest"}),
        "privileged": _job(**ingest, securityContext={"privileged": True}),
        "mount": _job(**ingest, volumeMounts=[{"name": "extra", "mountPath": "/extra"}]),
        "sidecar": _job({"containers": [{"name": "ingest", **ingest}, {"name": "sidecar", "image": "evil/x"}]}),
        "host path": _job({"volumes": [{"name": "h", "hostPath": {"path": "/"}}]}, **ingest),
        "service account": _job({"serviceAccountName": "cluster-admin"}, **ingest),
        "resources": _job(**{**ingest, "resources": SIZES}),
    }

    def verdict(before, after):
        for name, job in (("before", before), ("after", after)):
            (tmp_path / name).write_text(yaml.safe_dump(job))
        return check_ingest_patch.main(["", str(tmp_path / "before"), str(tmp_path / "after")])

    verdicts = {name: verdict(_job(**ingest), job) for name, job in changed.items()}
    assert verdicts == {**dict.fromkeys(changed, 1), "resources": 0}
    assert verdict(hash_mode, hash_mode) == 1  # not a change of the patch, but still never applied


# ------------------------------------------------------ the launcher and its Job

def test_a_job_has_ended_when_it_is_gone_or_finished_or_being_deleted(watch_tree):
    states = {"": "ended", f"{OLD_UID}||Complete=True,": "ended", f"{OLD_UID}||Failed=True,": "ended",
              f"{OLD_UID}|2026-01-02T03:04:05Z|": "ended", f"{OLD_UID}||": "works",
              f"{OLD_UID}||SuccessCriteriaMet=False,Complete=False,": "works"}
    said = _said(watch_tree, "".join(f"""\
printf %s '{state}' > job
KC=kubectl
read_job ingest
if job_ended; then echo ended; else echo works; fi
""" for state in states))
    assert dict(zip(states, said.split(), strict=True)) == states


def test_no_new_ingest_starts_beside_a_job_it_could_not_judge_or_remove(ingest_tree):
    """The first run finds no Job. A refused run leaves the earlier Job, and the next ordinary one replaces it."""
    job = ingest_tree[0] / "job"
    for env, code, changes, needle, left in (
        ({"NEW_UID": OLD_UID}, 0, ["apply"], "", f"{OLD_UID}||Complete=True,\n"),
        ({"READ": "fails"}, 1, [], "whether an ingest is running is not known", f"{OLD_UID}||Complete=True,\n"),
        ({"DELETE": "refused"}, 1, ["delete"], "is not gone yet", f"{OLD_UID}||Complete=True,\n"),
        ({}, 0, ["delete", "apply"], "", f"{NEW_UID}||Complete=True,\n"),
        ({"DELETE": "raced"}, 1, ["delete"], "another job/ingest was created", "0e000000-0000-4000-8000-00000000000e||\n"),
    ):
        ended, stderr, asked = _launch(ingest_tree, **env)
        assert (ended, asked, job.read_text() if job.exists() else "") == (code, changes, left), (env, stderr)
        assert needle in stderr


def test_a_running_ingest_is_kept_until_its_own_uid_is_confirmed(ingest_tree):
    """A refusal changes nothing; the command that it prints is the one way on."""
    job = ingest_tree[0] / "job"
    running = f"{OLD_UID}||SuccessCriteriaMet=False,\n"
    job.write_text(running)
    refusals = []
    for args, needle in (((), "has not finished, so no new ingest was started"),
                         (("--replace-running", "--confirm", NEW_UID), "names another Job than the running job/ingest"),
                         (("--replace-running",), "go together")):
        code, stderr, changes = _launch(ingest_tree, *args)
        assert (code, changes, job.read_text()) == (1, [], running), stderr
        assert needle in stderr
        refusals.append(stderr)
    assert re.search(r"Started: 2026-01-02T03:04:05Z \(\d+ h \d+ min ago\)", refusals[0])
    assert 'Its last log line: {"path": "x.pdf", "action": "upsert"}[2J\n' in refusals[0]
    assert "Watch it: kubectl -n test-ns logs -f job/ingest" in refusals[0]
    command = re.search(r"instead: CORPUS_PVC=\S+ sh scripts/airgap/ingest\.sh (.+)", refusals[0]).group(1).split()
    code, stderr, changes = _launch(ingest_tree, *command)
    assert (code, changes) == (0, ["delete", "apply"]), stderr
    # The same command again, from the shell history: its Job is gone.
    code, stderr, changes = _launch(ingest_tree, *command)
    assert (code, changes) == (1, [])
    assert "nothing to replace" in stderr


# -------------------------------------------------------------------- the watch

@pytest.mark.parametrize(("outcome", "code"), [
    ("open", 124), ("completes-as-the-wait-ends", 0), ("gone", 1),
])
def test_the_end_of_the_wait_is_not_the_end_of_the_job(watch_tree, outcome, code):
    returncode, _, stderr = _watched(watch_tree, OUTCOME=outcome, INGEST_TIMEOUT="7")
    assert returncode == code, stderr
    assert ("ingest Job did not complete successfully" in stderr) is (code == 1)
    assert ("(INGEST_TIMEOUT: 7 s) and did not stop the Job: it may still run" in stderr) is (code == 124)


@pytest.mark.parametrize("read", ["works", "fails-next"])
def test_a_job_that_was_deleted_ends_the_wait_and_a_question_that_failed_does_not(watch_tree, read):
    """The client's own wait goes on when the Job is deleted from another window. Two answers without a Job end it."""
    with _watch(watch_tree, OUTCOME="deleted", READ=read) as proc:
        if read == "fails-next":
            _until(watch_tree, proc, "complete", "failed", "pause-5")
            proc.terminate()
        code, _, stderr = _end(proc)
    assert code == (1 if read == "works" else 143), stderr
    assert re.findall("::error::.*", stderr) == [
        "::error::job/ingest in namespace test-ns was deleted before it finished, so this launcher stopped waiting; rerun airgap:ingest"
    ] * (read == "works")


def test_ingest_returns_at_once_when_the_job_has_failed_for_good(watch_tree):
    """A retry's log is followed like the first pod's. The Failed condition ends the watch long before INGEST_TIMEOUT, so
    a chained `ingest && deploy` skips the deploy while the earlier release keeps answering."""
    code, stdout, stderr = _watched(watch_tree, OUTCOME="fails")
    assert code == 1, stderr
    assert stdout.index("first pod failure") < stdout.index("second pod progress")
    assert "ingest Job did not complete successfully" in stderr
    assert not (watch_tree[0] / "dist/ingest-failed").exists()


@pytest.mark.parametrize(("start", "cancel_signal", "env"), [
    pytest.param(_ingest, "SIGTERM", {}, id="SIGTERM-logs-"),
    pytest.param(_watch, "SIGINT", {"LOOK": "lasts"}, id="SIGINT-pods-"),
    # dist/ turns read-only under the run (a remount, a permission change), before the stop
    # (no stop record can be written) or as the stop lands (the record cannot be removed).
    pytest.param(_watch, "SIGTERM", {"DIST": "read-only"}, id="SIGTERM-logs-dist-read-only-before-the-stop"),
    pytest.param(_watch, "SIGTERM", {"DIST": "read-only-at-the-stop"}, id="SIGTERM-logs-dist-read-only-at-the-stop"),
])
def test_ingest_cancellation_reaps_local_observers(ingest_tree, start, cancel_signal, env):
    with start(ingest_tree, OUTCOME="runs", **env) as proc:
        _until(ingest_tree, proc, "complete", "failed", "follower", "pause-5")
        operations = (ingest_tree[0] / "operations").read_text()
        proc.send_signal(getattr(signal, cancel_signal))
        code, _, stderr = _end(proc, within=5)
    assert code == (143 if cancel_signal == "SIGTERM" else 130), stderr
    assert "job/ingest in namespace test-ns may still be running" in stderr
    assert (ingest_tree[0] / "operations").read_text() == operations
    # Nothing that this launcher left stops the next one.
    code, _, stderr = _watched(ingest_tree)
    assert code == 0, stderr


def test_an_ingest_whose_dist_turns_read_only_still_ends_with_the_job(watch_tree):
    code, _, stderr = _watched(watch_tree, DIST="read-only")
    assert code == 0, stderr


def test_an_inherited_variable_never_stands_in_for_the_stop_record(watch_tree):
    """The launcher names its stop record itself: a file that its environment names is no stop, and stays as it is."""
    foreign = watch_tree[0] / "dist/foreign-stop"
    foreign.write_text("not the launcher's\n")
    code, _, stderr = _watched(watch_tree, OSJ_STOP_RECORD="dist/foreign-stop")
    assert code == 0, stderr
    assert foreign.read_text() == "not the launcher's\n"


@fork_window_proof
def test_ingest_ends_when_the_stop_reaches_a_child_before_its_own_code(watch_tree):
    """The Job completes while the log follower, and the client that waits for a failed Job, are still held before
    their first command (helpers_airgap.HOLD_NEW_CHILD_C) and drop the launcher's stop. No uid: no quota check."""
    tree = watch_tree[0]
    code, _, stderr = _watched(watch_tree, READ="fails", OUTCOME="completes-in-the-hold", LD_PRELOAD=str(hold_preload(tree)),
                               HOLD_AFTER_TRAP="1", HOLD_STARTED=str(tree / "held"), HOLD_PROOF=str(tree / "stopped-in-hold"))
    assert code == 0, stderr
    assert (tree / "stopped-in-hold").exists(), "no stop reached a held child: the window was not placed"
    assert not list((tree / "dist").glob("*-stopping.*")), "the stop record outlived the launcher"


# A ResourceQuota refusal ends the wait instead of the timeout. The figures and the quota's name are sentinels.
QUOTA_EVENT = ('Error creating: pods "ingest-7q2xk" is forbidden: exceeded quota: sentinel-quota-name, '
               'requested: {}, used: limits.cpu=5551,limits.memory=5552Gi, limited: limits.cpu=12341,limits.memory=12342Gi')
SENTINELS = re.compile("sentinel-quota-name|777[1-3]|555[12]|1234[12]|ingest-7q2xk")
REFUSED = {"OUTCOME": "runs", "REFUSED_UID": NEW_UID, "COUNTERS": "   {}",
           "EVENT": QUOTA_EVENT.format("limits.cpu=7771,limits.memory=7772Gi")}


def test_ingest_quota_refusal_fails_fast_with_fixed_message(ingest_tree):
    """The refused Job is removed under its own uid only, foreground, by bounded requests."""
    with _ingest(ingest_tree, **REFUSED) as proc:
        code, stdout, stderr = _end(proc)
    assert code == 1, stderr
    assert "ResourceQuota refused the ingest Job's pod" in stderr
    assert "refused on CPU limits, memory limits: lower INGEST_CPU_LIMIT, INGEST_MEMORY_LIMIT in airgap.env" in stderr
    assert "the refused ingest Job was removed; rerun airgap:ingest" in stderr
    assert "did not complete successfully" not in stderr
    assert not SENTINELS.search(stdout + stderr)
    operations = (ingest_tree[0] / "operations").read_text()
    assert "-n test-ns wait --for=condition=complete job/ingest --timeout=3600s\n" in operations
    assert "--sort-by=.lastTimestamp" not in operations  # no unscoped events dump
    assert re.findall("^.*delete.*$", operations, re.MULTILINE) == [
        "delete --raw /apis/batch/v1/namespaces/test-ns/jobs/ingest -f dist/ingest-delete-options.json --request-timeout=30s",
        "-n test-ns wait --for=delete job/ingest --timeout=300s --request-timeout=30s"]
    assert json.loads((ingest_tree[0] / "dist/ingest-delete-options.json").read_text()) == {
        "kind": "DeleteOptions", "apiVersion": "v1", "propagationPolicy": "Foreground", "preconditions": {"uid": NEW_UID}}
    assert not (ingest_tree[0] / "job").exists() and not (ingest_tree[0] / "dist/ingest-quota-refused").exists()


def test_a_quota_refusal_names_the_sizing_keys_to_lower(watch_tree):
    """The two functions that read the event and write the text, for its other forms."""
    unsized = "refused on a quota resource the INGEST_* sizing keys do not set: free that quota"
    events = {
        QUOTA_EVENT.format("requests.cpu=7771"): "refused on CPU requests: lower INGEST_CPU_REQUEST in airgap.env",
        QUOTA_EVENT.format("memory=7772Gi"): "refused on memory requests: lower INGEST_MEMORY_REQUEST in airgap.env",
        QUOTA_EVENT.format("pods=7773"): unsized,
        ('Error creating: pods "ingest-7q2xk" is forbidden: failed quota: sentinel-quota-name: '
         "must specify requests.ephemeral-storage"): unsized,
    }
    said = _said(watch_tree, "".join(f"""\
echo '{event}' > event
one_shot_quota_keys event > keys
report_one_shot_quota_refusal keys ingest airgap:ingest 2>&1
""" for event in events))
    assert not SENTINELS.search(said)
    first = "::error::the namespace ResourceQuota refused the ingest Job's pod"
    reports = [report.splitlines()[1:] for report in said.split(first)[1:]]
    assert [len(report) for report in reports] == [1] * len(events)
    for (report,), text in zip(reports, events.values(), strict=True):
        assert report.startswith(f"::error::{text}")


@pytest.mark.parametrize("case", [
    pytest.param({"REFUSED_UID": OLD_UID}, id='stale-event-of-replaced-job'),
    pytest.param({"COUNTERS": "1   {}"}, id='pod-created-after-refusal'),
    # The Job's counters lag: a pod exists before .status.active counts it.
    pytest.param({"PODS": "pod/ingest-7q2xk"}, id='pod-listed-before-counters'),
    # A finished pod waits in uncountedTerminatedPods before succeeded/failed rise.
    pytest.param({"COUNTERS": '   {"succeeded":["uid-pod"]}'}, id='pod-uncounted-after-finishing'),
    pytest.param({"EVENTS": "fail"}, id='events-unreadable'),
])
def test_ingest_quota_check_never_stops_a_progressing_job(watch_tree, case):
    """Only a refusal of this run's Job, before any pod, ends the wait."""
    code, _, stderr = _watched(watch_tree, **{**REFUSED, "OUTCOME": "completes-after-the-check", **case})
    assert code == 0, stderr
    assert "ResourceQuota" not in stderr
    assert "delete" not in (watch_tree[0] / "operations").read_text()


def test_ingest_quota_refusal_delete_failure_still_fails_with_instruction(watch_tree):
    code, _, stderr = _watched(watch_tree, **REFUSED, DELETE="refused")
    assert code == 1, stderr
    assert "ResourceQuota refused the ingest Job's pod" in stderr
    assert "could not remove the refused ingest Job; delete it with: kubectl -n test-ns delete job ingest" in stderr
    assert "was removed" not in stderr


@pytest.mark.parametrize(("cancel_signal", "to_group", "exit_code"), [("SIGTERM", False, 143), ("SIGINT", True, 130)])
def test_ingest_refused_job_delete_stays_interruptible(watch_tree, cancel_signal, to_group, exit_code):
    """The observers' cleanup ignores TERM/INT; the delete must not."""
    with _watch(watch_tree, **REFUSED, DELETE="lasts") as proc:
        _until(watch_tree, proc, "delete")
        (os.killpg if to_group else os.kill)(proc.pid, getattr(signal, cancel_signal))
        code, _, stderr = _end(proc, within=5)
    assert code == exit_code, stderr
    assert "delete it with: kubectl -n test-ns delete job ingest" in stderr
    assert "was removed" not in stderr


def test_ingest_quota_check_is_off_without_the_job_uid(watch_tree):
    """The Job cannot be read, and the wait alone decides. It may still run, so nothing is deleted."""
    code, _, stderr = _watched(watch_tree, **{**REFUSED, "OUTCOME": "open", "REFUSED_UID": ""}, READ="fails")
    assert code == 124, stderr
    assert "cannot be read, so whether it finished is not known" in stderr
    operations = (watch_tree[0] / "operations").read_text()
    assert "events --field-selector" not in operations and "delete" not in operations


# ---------------------------------------- the packed image, and a gap release's stages

INGEST_REF = f"reg.internal:5000/rosetta-ingest:{IMAGE_SHA}"
INGEST_CONFIG = "sha256:" + "c" * 64
INGEST_STUB_SKOPEO = r"""#!/bin/sh
for a in "$@"; do case "$a" in docker://*) ref="${a#docker://}" ;; esac; done
cat "$SKOPEO_REGISTRY/$(printf '%s' "$ref" | tr '/:@' '___').raw" 2>/dev/null || { echo "manifest unknown" >&2; exit 1; }
"""


def _serve(tree, config=INGEST_CONFIG):
    """The registry serves an image with this config under the release's tag; returns the manifest's digest."""
    raw = f'{{"config": {{"digest": "{config}"}}, "layers": [{{"digest": "sha256:{"e" * 64}"}}]}}\n'
    (tree[0] / "registry").mkdir(exist_ok=True)
    (tree[0] / "registry" / (re.sub("[/:@]", "_", INGEST_REF) + ".raw")).write_text(raw)
    return "sha256:" + sha256_bytes(raw.encode())


def _release_ingest(tree, **manifest):
    """A claimed release: a signed manifest, a resolvable checkout, and a client for the registry."""
    write_stub(tree[0] / "bin" / "skopeo", INGEST_STUB_SKOPEO)
    write_signed_manifest(tree[0] / "dist", f"sha: {IMAGE_SHA}\ningest_config_digest: {INGEST_CONFIG}\n", **manifest)
    write_git_identity_stub(tree[0], IMAGE_SHA)


def _run_release_ingest(tree, *env):
    return _run_ingest(tree, ('AIRGAP_DRYRUN', '0'), ('SKOPEO_REGISTRY', str(tree[0] / 'registry')), *env)


def test_ingest_registry_identity_refuses_before_any_cluster_call(ingest_tree):
    """An image that the registry does not serve, or another one under its tag, refuses before any change. Once the
    packed image is loaded, the next run starts the Job by the digest that it verified."""
    _release_ingest(ingest_tree)
    for load, needle in ((lambda: None, f"cannot read back registry image {INGEST_REF}"),
                         (lambda: _serve(ingest_tree, "sha256:" + "f" * 64), "is not the packed image")):
        load()
        r = _run_release_ingest(ingest_tree)
        assert r.returncode == 1
        assert needle in r.stderr
        assert "apply" not in ingest_tree[1].read_text().split()
    digest = _serve(ingest_tree)
    r = _run_release_ingest(ingest_tree)
    assert r.returncode == 0, r.stderr
    assert rendered_container(_rendered(ingest_tree), "ingest")["image"] == f"reg.internal:5000/rosetta-ingest@{digest}"


def _gap_release(tree):
    """A gap release in the workspace; returns the settings of its operator."""
    _serve(tree)
    _release_ingest(tree, origin="gap", key=gap_release_key())
    return (("SNEAKERNET_TRUSTED_PUB", str(release_anchor())), ("SNEAKERNET_GAP_TRUSTED_PUB", str(gap_release_anchor())),
            ("AIRGAP_UNVERIFIED_CHECKOUT", ""), ("CI_REHEARSAL", ""))


def test_gap_rehearsal_ingest_refuses_the_live_namespace_before_any_cluster_write(ingest_tree):
    """A rehearsal airgap.env copied from the live one names the live namespace:
    refused before any apply so the candidate's data never reaches the live release."""
    tree, kc_log = ingest_tree
    settings = _gap_release(ingest_tree)
    copy_gap_tools(tree)
    (tree / "airgap.env").write_text("NAMESPACE='test-ns'\n")
    installed_workspace(tree, "NAMESPACE='test-ns'\nINTERNAL_REGISTRY='reg.live'\n")
    refused = _run_release_ingest(ingest_tree, *settings, ("NAMESPACE", ""),
                                  ("GAP_REHEARSAL_INSTALLED_WORKSPACE", str(tree / "installed")),
                                  ("GAP_REHEARSAL_KUBE_CONTEXT", "rehearsal-ctx"))
    assert refused.returncode == 1
    assert "the rehearsal deploy would target the installed release's namespace" in refused.stderr
    calls = kc_log.read_text().splitlines() if kc_log.exists() else []
    assert set(calls) <= {"config", "current-context"}, "only the context lookup ran"
    assert not (tree / "dist" / "ingest-rendered.yaml").exists()


def test_the_next_ingest_from_a_promoted_gap_workspace_needs_its_identity(ingest_tree):
    """Refused until the promotion is declared with that bundle's identity. The declared ingest records nothing, only a
    promotion deploy that rolls out does; from then on an ingest needs no declaration."""
    tree, kc_log = ingest_tree
    settings = _gap_release(ingest_tree)
    refused = _run_release_ingest(ingest_tree, *settings)
    assert refused.returncode == 1
    assert "this checkout is a gap release (origin: gap)" in refused.stderr
    assert not kc_log.exists(), "no cluster call before the stage is known"
    identity = release_identity(tree / "dist")
    declared = _run_release_ingest(ingest_tree, *settings, ("GAP_PROMOTE_IDENTITY", identity))
    assert declared.returncode == 0, declared.stderr
    assert "==> Gap release promotion: release identity" in declared.stdout and "recorded" not in declared.stdout
    assert not (tree / "dist" / "gap-promotion.txt").exists()
    record_gap_promotion(tree, identity, "test-ns", "reg.internal:5000")
    recorded = _run_release_ingest(ingest_tree, *settings)
    assert recorded.returncode == 0, recorded.stderr
    assert "(recorded at promotion in dist/gap-promotion.txt)" in recorded.stdout
