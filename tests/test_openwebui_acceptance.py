"""Open WebUI dev environment and acceptance lane: the pure rules and the script invariants.

checks.py holds every acceptance judgement, exercised here with synthetic inputs and the
counterexample that must fail; the cluster itself runs in the e2e workflow's openwebui lane.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from scripts.airgap import decompiler_image

from tests.helpers_eval_local import free_port

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "scripts" / "openwebui"


def _load(name):
    sys.path.insert(0, str(DIR))
    try:
        spec = importlib.util.spec_from_file_location(f"owui_{name}", DIR / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(DIR))


checks = _load("checks")
client = _load("client")

GOOD_ANSWER = {"done": True, "content_chars": 120, "status_events": 2, "source_chips": 3, "source_documents": 3}
UID = 1000712345


def test_trial_directory_is_gone_and_pins_are_complete():
    assert not (ROOT / "scripts" / "ci" / "openwebui-trial").exists()
    pins = dict(line.split("=", 1) for line in (DIR / "pins.txt").read_text().splitlines()
                if line and not line.startswith("#"))
    assert set(pins) == {"NODE_IMAGE", "DEX_PIN", "SKOPEO_IMAGE"}  # the Open WebUI digest lives in images.txt only
    assert all("@sha256:" in v for v in pins.values())


def test_dev_environment_reads_the_working_tree_not_git_refs():
    dev = (DIR / "dev.sh").read_text() + (DIR / "lib.sh").read_text()
    assert "CHART_REF" not in dev and "PIPE_REF" not in dev and "git archive" not in dev
    assert "charts/rosetta/files/openwebui/docs_pipe.py" in dev and "charts/rosetta" in dev


def test_lock_conflict_is_reported_not_silent():
    dev = (DIR / "dev.sh").read_text()
    assert "exec flock" not in dev
    assert "flock -E 99" in dev and "is held by another job" in dev


# ------------------------------------------------------------------ identity and pod
def test_uid_must_be_the_namespace_uid_in_group_zero():
    assert checks.check_uid(f"{UID}\n0\n", UID, 1000).ok
    assert not checks.check_uid("1000\n0\n", UID, 1000).ok  # the image's own USER
    assert not checks.check_uid(f"{UID}\n1000\n", UID, 1000).ok  # not group 0
    assert not checks.check_uid("0\n0\n", 0, 1000).ok  # root, even when "expected"
    assert not checks.check_uid("garbage", UID, 1000).ok


def _pod(**over):
    container = {"name": "openwebui", "securityContext": {
        "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}}}
    pod = {"spec": {"securityContext": {"runAsNonRoot": True, "runAsUser": UID,
                                        "seccompProfile": {"type": "RuntimeDefault"}},
                    "containers": [container]}}
    for path, value in over.items():
        node = pod
        *head, last = path.split(".")
        for part in head:
            node = node[int(part)] if part.isdigit() else node[part]
        node[last] = value
    return pod


def test_pod_security_restricted_shape():
    assert checks.check_pod_security(_pod()).ok
    assert not checks.check_pod_security(_pod(**{"spec.securityContext.runAsNonRoot": False})).ok
    assert not checks.check_pod_security(_pod(**{"spec.containers.0.securityContext.privileged": True})).ok
    assert not checks.check_pod_security(_pod(**{"spec.containers.0.securityContext.readOnlyRootFilesystem": False})).ok
    assert not checks.check_pod_security(_pod(**{"spec.containers.0.securityContext.capabilities": {"drop": []}})).ok
    assert not checks.check_pod_security({"spec": {"containers": []}}).ok


def test_harness_model_ids_are_the_pipe_entries():
    """v0.13.4 lists the manifold Pipe as one `<Function id>.<entry id>` model per entry."""
    from tests.helpers_openwebui import docs_pipe

    spec = importlib.util.spec_from_file_location(
        "owui_provision_pipe", ROOT / "charts" / "rosetta" / "files" / "openwebui" / "provision_pipe.py")
    provision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(provision)
    entries = [(f"{provision.PIPE_ID}.{e['id']}", e["name"]) for e in docs_pipe.Pipe().pipes()]
    assert client.DOCS_FUNCTION == checks.DOCS_FUNCTION == provision.PIPE_ID
    assert list(client.DOCS_MODELS) == entries
    assert client.DOCS_MODEL == entries[1][0] == "mainframe_rag_docs.standard"
    assert sorted(i for i, _name in entries) == checks.DOCS_MODELS
    # What an admin types by hand, and the line that sends them there, name the entries as the Pipe does.
    steps = (ROOT / "docs" / "deploy.md").read_text(encoding="utf-8").partition('<a id="owui-model-rows"></a>')[2]
    assert all(name in provision.PICKER_NOTICE and f"| `{model}` | {name} |" in steps for model, name in entries)


def test_access_grants_every_entry_under_its_own_name(monkeypatch, capsys):
    """v0.13.4 shows the row's name over the entry's: one shared name would merge the levels."""
    calls = []

    class FakeSession:
        def __init__(self, _state):
            pass

        def login(self, _user):
            return {"signed_in": True}

        def group_ids(self):
            return {g: f"gid-{g}" for g in client.DOCS_GROUPS}

        def api(self, user, method, path, body=None):
            calls.append((user, method, path, body))
            return 200, {}

    monkeypatch.setattr(client, "Session", FakeSession)
    client.cmd_access("unused-state")
    grants = [{"principal_type": "group", "principal_id": f"gid-{g}", "permission": "read"}
              for g in client.DOCS_GROUPS]
    assert [(c[1], c[2], c[3]) for c in calls] == [
        ("POST", "/api/v1/models/model/access/update", {"id": i, "name": n, "access_grants": grants})
        for i, n in client.DOCS_MODELS]
    assert json.loads(capsys.readouterr().out)["docs_model_access_update"] == {
        i: 200 for i, _n in client.DOCS_MODELS}


def _legacy(**over):
    """A chat created before the Pipe offered depths, continued after the upgrade. Observed live:
    Open WebUI rewrites the stored model list to the turn's model, so it names the default entry."""
    base = {"listed": list(checks.DOCS_MODELS), "default_models": "mainframe_rag_docs.standard",
            "turn": {"done": True, "content_chars": 40, "source_chips": 1, "source_documents": 1,
                     "completion_status": 200, "chat_models_created": ["mainframe_rag_docs"],
                     "chat_models": ["mainframe_rag_docs.standard"],
                     "model": "mainframe_rag_docs.standard"}}
    return {**base, **over}


def test_legacy_chat_answers_through_the_default_entry():
    assert checks.check_legacy_chat(**_legacy()).ok
    for bad in (
        {"listed": [*checks.DOCS_MODELS, "mainframe_rag_docs"]},  # the bare id is still a model
        {"default_models": None},  # no default: the frontend falls to the first listed model
        {"default_models": "mainframe_rag_docs"},  # a default that is not listed
        {"listed": []},  # no grant yet: the frontend keeps the old id and cannot send
    ):
        assert not checks.check_legacy_chat(**_legacy(**bad)).ok, bad
    for turn in ({"done": False}, {"content_chars": 0}, {"source_chips": 0}, {"completion_status": 400},
                 {"chat_models_created": ["mainframe_rag_docs.standard"]},  # not a pre-depths chat
                 {"chat_models_created": None},  # the create response carried no model list
                 {"model": "mainframe_rag_docs.quick"}):  # not the model the frontend resolves
        assert not checks.check_legacy_chat(**_legacy(turn={**_legacy()["turn"], **turn})).ok, turn


def test_models_groups_and_sso_only():
    assert checks.check_models({"a": checks.DOCS_MODELS, "b": list(checks.DOCS_MODELS)}).ok
    assert not checks.check_models({"a": [*checks.DOCS_MODELS, "other"]}).ok
    # The pre-depths single model alone is a failed upgrade (no depth entries).
    assert not checks.check_models({"a": [checks.DOCS_FUNCTION]}).ok
    assert not checks.check_models({"a": checks.DOCS_MODELS[:1]}).ok
    assert not checks.check_models({"a": []}).ok and not checks.check_models({}).ok
    assert checks.check_groups({"a": ["internal-team"]}, {"a": "internal-team"}).ok
    assert not checks.check_groups({"a": []}, {"a": "internal-team"}).ok
    assert checks.check_refusals(403, False, 403).ok
    assert not checks.check_refusals(200, False, 403).ok  # signup open
    assert not checks.check_refusals(403, True, 403).ok  # login form on
    assert not checks.check_refusals(403, None, 403).ok  # unknown is not off


# ------------------------------------------------------------------ answers and paths
def test_answer_needs_source_events_with_documents():
    assert checks.check_answer(GOOD_ANSWER).ok
    assert not checks.check_answer({**GOOD_ANSWER, "source_chips": 0}).ok
    assert not checks.check_answer({**GOOD_ANSWER, "source_documents": 0}).ok
    assert not checks.check_answer({**GOOD_ANSWER, "done": False}).ok
    assert not checks.check_answer({"chat_create": 500}).ok
    assert checks.check_answer(GOOD_ANSWER, name="x").name == "x"


def test_blocked_paths_need_the_allow_list_403_or_the_sidecars_own_nul_refusal():
    assert checks.classify_blocked(403, b"denied\n", "/api/v1/files/") == "proxy-403"
    assert checks.classify_blocked(403, b'{"detail":"Forbidden"}', "/x") == "HTTP 403"  # Open WebUI's own 403
    assert checks.classify_blocked(404, b"denied\n", "/x") == "HTTP 404"
    nginx_400 = b"<html><center>nginx</center></html>"
    # A 400 from nginx is no refusal by the allow-list; only the NUL path may use it.
    assert checks.classify_blocked(400, nginx_400, "/api/v1/files/") == "HTTP 400"
    assert checks.classify_blocked(400, nginx_400, "/api/v1/files%00") == "sidecar-nul-400"
    assert checks.classify_blocked(400, b'{"detail":"bad"}', "/api/v1/files%00") == "HTTP 400"
    ok = {"/api/v1/files/": "proxy-403", "/api/v1/files%00": "sidecar-nul-400"}
    assert checks.check_blocked(ok, 200).ok
    assert not checks.check_blocked({**ok, "/x": "HTTP 200"}, 200).ok
    assert not checks.check_blocked({**ok, "/y": "HTTP 400"}, 200).ok
    assert not checks.check_blocked(ok, 502).ok  # the allowed control path must still work
    assert not checks.check_blocked({}, 200).ok


def test_dev_smoke_judges_blocked_paths_with_the_acceptance_rules():
    """nginx answers a NUL byte in the path with its own 400 before the allow-list."""
    nginx_400 = b"<html><center>nginx</center></html>"
    answers = [("/api/v1/files/", 403, b"denied\n"), ("/api/v1/files%00", 400, nginx_400)]
    blocked, ok = client.smoke_blocked(answers, 200)
    assert blocked == {"/api/v1/files/": "proxy-403", "/api/v1/files%00": "sidecar-nul-400"} and ok
    assert not client.smoke_blocked(answers, 502)[1]
    assert not client.smoke_blocked([*answers, ("/x", 400, nginx_400)], 200)[1]
    assert not client.smoke_blocked([*answers, ("/y", 403, b'{"detail":"Forbidden"}')], 200)[1]


def test_client_blocked_list_covers_the_proxy_acceptance_list():
    assert {"/api/v1/files/", "/api/v1/files%00", "/api/v1/%2566iles/", "/openai/chat/completions"} <= set(client.BLOCKED)
    assert len(set(client.BLOCKED)) == len(client.BLOCKED)


# ------------------------------------------------------------------ egress
DNS = ('[INFO] 10.244.0.9:41234 - 1 "A IN dex.localhost.owui.svc.cluster.local. udp 50 false 512" NXDOMAIN\n'
       '[INFO] 10.244.0.9:41235 - 2 "A IN rag-agent.owui.svc.cluster.local. udp 50 false 512" NOERROR\n'
       '[INFO] 10.244.0.7:41236 - 3 "A IN pypi.org. udp 50 false 512" NOERROR\n')


SEARCH = ["rag-kind-1.svc.cluster.local", "svc.cluster.local", "cluster.local"]


def test_dns_names_are_judged_for_the_pod_ips_only_and_matched_exactly():
    lines = DNS.splitlines()
    names = checks.dns_names(lines, {"10.244.0.9"})
    assert names == {"dex.localhost.owui.svc.cluster.local", "rag-agent.owui.svc.cluster.local"}
    search = ["owui.svc.cluster.local", "svc.cluster.local", "cluster.local"]
    assert checks.check_dns(names, checks.count_queries(lines, {"10.244.0.9"}), search).ok
    other = checks.dns_names(lines, {"10.244.0.7"})
    assert checks.check_dns(other, 1, search).detail["stray_names"] == ["pypi.org"]
    assert not checks.check_dns(other, 1, search).ok
    # Zero queries or no resolver search line means the log or the pod was wrong: not a pass.
    assert not checks.check_dns(set(), 0, search).ok
    assert not checks.check_dns({"dex.localhost"}, 1, []).ok
    # Substring matches are not allowed names.
    for stray in ("dex.localhost.attacker.example", "rag-agent.attacker.example", "xdex.localhost",
                  "host.docker.internal"):
        assert not checks.check_dns({stray}, 1, SEARCH).ok, stray
    assert checks.check_dns({"dex.localhost", "rag-agent", "rag-agent.rag-kind-1.svc.cluster.local"}, 1, SEARCH).ok
    assert checks.parse_search_domains("nameserver 10.96.0.10\nsearch A.svc.cluster.local. cluster.local\n") == [
        "a.svc.cluster.local", "cluster.local"]


def test_egress_probe_exit_codes():
    assert checks.check_egress_probes(0, 0).ok
    assert not checks.check_egress_probes(0, 1).ok  # something outside the allow-list connected
    assert not checks.check_egress_probes(1, 0).ok  # the agent or the IdP is unreachable


# ------------------------------------------------------------------ DATA_DIR
CLEAN = {"data_dir_files": [["webui.db", 4096]], "vector_store_paths": [], "uploads": 0,
         "vector_like_tables": {}, "retrieval_content_rows": {"file": 0, "memory": 0}}


def test_data_dir_clean_and_each_counterexample():
    assert checks.check_data_dir(CLEAN).ok
    assert not checks.check_data_dir({**CLEAN, "vector_store_paths": ["vector_db"]}).ok
    assert not checks.check_data_dir({**CLEAN, "uploads": 1}).ok
    assert not checks.check_data_dir({**CLEAN, "vector_like_tables": {"document_chunk": 2}}).ok
    assert not checks.check_data_dir({**CLEAN, "retrieval_content_rows": {"file": 1}}).ok
    assert not checks.check_data_dir({}).ok  # an empty report (the inspector failed) is not a pass


def test_inspect_data_flags_a_vector_directory(tmp_path, monkeypatch):
    import sqlite3
    sqlite3.connect(tmp_path / "webui.db").execute("CREATE TABLE chat (id TEXT)").connection.close()
    (tmp_path / "vector_db").mkdir()
    (tmp_path / "vector_db" / "chroma.sqlite3").write_bytes(b"x")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    proc = subprocess.run([sys.executable, "-I", str(DIR / "inspect_data.py"), "CANARY"],
                          capture_output=True, text=True, check=False)
    report = json.loads(proc.stdout)
    assert proc.returncode == 1 and any("vector_db" in p for p in report["vector_store_paths"])
    assert not checks.check_data_dir(report).ok


# ------------------------------------------------------------------ restart, C1, S2, S4
def test_admin_edit_must_take_effect_not_persist_and_revert():
    assert checks.check_admin_edit_reverts("8h", "4w", "8h", 0).ok
    assert not checks.check_admin_edit_reverts("8h", "8h", "8h", 0).ok  # the edit never took effect: proves nothing
    assert not checks.check_admin_edit_reverts("8h", "4w", "4w", 0).ok  # survived the restart
    assert not checks.check_admin_edit_reverts("8h", "4w", "8h", 1).ok  # reached the database


def _snap(**over):
    base = {"chat_ids": ["a", "b"], "function_sha256": "f" * 64, "models": checks.DOCS_MODELS, "pod_uid": "u1"}
    return {**base, **over}


def test_persistence_needs_a_new_pod_and_nothing_lost():
    assert checks.check_persistence(_snap(), _snap(pod_uid="u2", chat_ids=["a", "b", "c"])).ok
    assert not checks.check_persistence(_snap(), _snap(pod_uid="u1")).ok  # no restart happened
    assert not checks.check_persistence(_snap(), _snap(pod_uid="u2", chat_ids=["a"])).ok
    assert not checks.check_persistence(_snap(), _snap(pod_uid="u2", function_sha256="0" * 64)).ok
    assert not checks.check_persistence(_snap(), _snap(pod_uid="u2", models=[])).ok
    assert checks.check_function_hash("a" * 64, "a" * 64).ok and not checks.check_function_hash(None, "a" * 64).ok


PURGE_OK = {"consecutive_failures": 0, "last_success": 1760000000, "last_counts": {"chats": 1}}


def _purge(**over):
    args = {"old_chat_present_after": False, "fresh_chat_present_after": True, "orphan_upload_present_after": False,
            "canary_files_after": [], "purge_status": PURGE_OK, "next_chat": GOOD_ANSWER}
    return checks.check_purge(**{**args, **over})


def test_purge_removes_aged_data_keeps_fresh_and_the_next_chat_works():
    assert _purge().ok
    assert not _purge(old_chat_present_after=True).ok
    assert not _purge(fresh_chat_present_after=False).ok  # deleted too much
    assert not _purge(orphan_upload_present_after=True).ok  # rows gone, bytes left
    assert not _purge(canary_files_after=["webui.db-wal"]).ok  # text still on the claim
    assert not _purge(purge_status={"consecutive_failures": 2, "last_success": 1}).ok
    assert not _purge(next_chat={**GOOD_ANSWER, "source_chips": 0}).ok  # cleanup broke the next operation
    assert checks.parse_purge_status("not json") == {} and checks.parse_purge_status("[1]") == {}


def test_log_scan_finds_every_canary_and_never_prints_it():
    logs = {"owui": "GET /health 200\n", "agent": "retrieval ok count=3\n"}
    canaries = {"q": "ZQ123abc", "pw": "s3cretvalue"}
    assert checks.scan_logs(logs, canaries).ok
    leaked = checks.scan_logs({**logs, "agent": "query=ZQ123abc"}, canaries)
    assert not leaked.ok and leaked.detail["leaks"] == {"agent": ["q"]}
    assert "ZQ123abc" not in json.dumps(leaked.as_json())
    assert not checks.scan_logs({}, canaries).ok  # nothing collected is not a pass
    assert not checks.scan_logs({"owui": ""}, canaries).ok


GOOD_API = {"healthz": 200, "chat": 200, "finish_reason_stop": True, "content_chars": 40, "citations": 2,
            "citations_inferred": False}


def test_api_alongside_and_overall():
    assert checks.check_api_alongside(GOOD_API).ok
    for bad in ({"healthz": 503}, {"chat": 502}, {"finish_reason_stop": False}, {"content_chars": 0},
                {"citations": 0}, {"citations_inferred": True}, {"citations_inferred": None}):
        assert not checks.check_api_alongside({**GOOD_API, **bad}).ok, bad
    assert not checks.check_api_alongside({}).ok  # nothing collected is not a pass
    assert checks.overall([checks.Verdict("a", True)]) and not checks.overall([])
    assert not checks.overall([checks.Verdict("a", True), checks.Verdict("b", False)])


# ------------------------------------------------------------------ certificates
@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is required")
def test_local_ca_is_name_constrained(tmp_path):
    script = f"""
set -eu
HERE={DIR}; REPO={ROOT}; STATE={tmp_path}; APP_NS=owui; OWUI_HOST=owui.localhost; DEX_HOST=dex.localhost
say() {{ :; }}; die() {{ echo "$*" >&2; exit 1; }}
. $HERE/lib.sh
pki
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj /CN=example.com \\
    -keyout $STATE/x.key -out $STATE/x.csr 2>/dev/null
printf 'subjectAltName=DNS:example.com\\nextendedKeyUsage=serverAuth\\n' > $STATE/x.ext
openssl x509 -req -in $STATE/x.csr -CA $STATE/pki/ca.crt -CAkey $STATE/pki/ca.key -CAcreateserial -days 5 \\
    -extfile $STATE/x.ext -out $STATE/x.crt 2>/dev/null
if openssl verify -CAfile $STATE/pki/ca.crt $STATE/x.crt >/dev/null 2>&1; then echo VERIFIED; else echo REFUSED; fi
"""
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "REFUSED"


# ------------------------------------------------------------------ test IdP config
def test_dex_config_uses_the_issuer_and_one_hash_per_user(tmp_path, capsys):
    (tmp_path / "secrets.json").write_text(json.dumps({"webui": "w", "client": "c"}))
    hashes = tmp_path / "hashes.txt"
    hashes.write_text("\n".join(f"$2y$10$h{i}" for i in range(len(client.USERS))))
    client.cmd_dex_config(str(tmp_path), str(hashes))
    text = capsys.readouterr().out
    assert f"issuer: {client.DEX_ISSUER}" in text
    assert text.count("staticPasswords") == 1 and text.count("userID:") == len(client.USERS)
    hashes.write_text("one")
    with pytest.raises(SystemExit):
        client.cmd_dex_config(str(tmp_path), str(hashes))


def _np(name, selector, types=("Egress",)):
    return {"metadata": {"name": name}, "spec": {"podSelector": selector, "policyTypes": list(types)}}


def test_only_the_chart_policy_may_select_the_front_end_for_egress():
    labels = {"app": "rag-openwebui"}
    chart = _np("rag-openwebui", {"matchLabels": {"app": "rag-openwebui"}}, ("Ingress", "Egress"))
    lane = _np("rehearsal-default-deny-egress",
               {"matchExpressions": [{"key": "app", "operator": "NotIn", "values": ["rag-openwebui"]}]})
    probes = _np("kind-kubelet-probes", {"matchLabels": {"app": "rag-openwebui"}}, ("Ingress",))
    assert checks.check_policies_selecting(labels, [chart, lane, probes]).ok
    wide = _np("rehearsal-default-deny-egress", {})  # an empty selector re-opens the pod
    bad = checks.check_policies_selecting(labels, [chart, wide])
    assert not bad.ok and bad.detail["egress_policies"] == ["rag-openwebui", "rehearsal-default-deny-egress"]
    assert not checks.check_policies_selecting(labels, [lane]).ok  # the chart policy must exist


def test_gated_deploy_never_pulls_and_uses_the_digest_pinned_image():
    lib = (DIR / "lib.sh").read_text()
    hashing = lib[lib.index("bcrypt_hashes() {"):]
    assert "--pull=never" in hashing and "owui_pinned" in hashing  # no daemon pull behind the boundary
    for text in ((DIR / "client.py").read_text(), lib, (DIR / "acceptance.sh").read_text()):
        assert "seed" not in text.lower()  # the installer's real first install is what the lane proves
    assert "OWUI_SEED_FUNCTION" not in (ROOT / ".github" / "workflows" / "e2e.yml").read_text()


def test_a_user_in_neither_role_list_must_get_no_session():
    assert checks.check_revoked_user(False, False).ok
    assert not checks.check_revoked_user(True, True).ok
    assert not checks.check_revoked_user(False, True).ok  # a token cookie was issued
    other = client.USERS["other-user"][0]
    values = (DIR / "values.yaml").read_text()
    assert other not in values  # neither allowedRoles nor adminRoles contains it
    for line in values.splitlines():
        if "allowedRoles" in line or "adminRoles" in line:
            assert "*" not in line and "signed-in" not in line


def _owui_pinned(tmp_path, images_txt: str | None):
    """Run lib.sh's owui_pinned against a REPO whose images.txt is the given text (None: the real one)."""
    repo = ROOT
    if images_txt is not None:
        (tmp_path / "images.txt").write_text(images_txt)
        repo = tmp_path
    script = f"HERE={DIR}; REPO={repo}; . $HERE/lib.sh; owui_pinned"
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)


def test_the_lane_image_is_the_images_txt_row_and_fails_closed_while_pending(tmp_path):
    digest = "sha256:" + "ab" * 32
    row = f"ghcr.io/example/rosetta-openwebui:v0.13.4-slim    {digest}\n"
    ok = _owui_pinned(tmp_path, "# c\nghcr.io/open-webui/open-webui:v0.13.4-slim  sha256:" + "cd" * 32 + "\n" + row)
    assert ok.returncode == 0 and ok.stdout.strip() == f"ghcr.io/example/rosetta-openwebui@{digest}"
    pending = _owui_pinned(tmp_path, row.replace(digest, "sha256:PENDING"))
    assert pending.returncode != 0 and pending.stdout == "" and "OWUI_BUILD=1" in pending.stderr
    assert _owui_pinned(tmp_path, "# no row\n").returncode != 0

    # The real images.txt is the only digest source; a pending row fails closed.
    row = next(line.split() for line in (ROOT / "images.txt").read_text().splitlines()
               if "/rosetta-openwebui:" in line and not line.startswith("#"))
    proc = _owui_pinned(None, None)
    if row[1] == "sha256:PENDING":
        assert proc.returncode != 0
    else:
        assert proc.stdout.strip() == f"{row[0].split(':')[0]}@{row[1]}"


# ------------------------------------------------------------------ operator-deploy lane
def test_first_pass_proves_no_pipe_yet_and_an_admin_for_step_four():
    assert checks.check_pipe_absent_before_key(None, "admin").ok
    assert not checks.check_pipe_absent_before_key("a" * 64, "admin").ok  # the deploy's notice would be false
    assert not checks.check_pipe_absent_before_key(None, "user").ok  # the IdP admin role did not arrive
    assert not checks.check_pipe_absent_before_key(None, None).ok  # the admin could not sign in


def test_rollback_off_needs_every_object_gone_the_same_claim_and_the_agent_api():
    assert checks.check_rollback_recorded(["a"], "pvc-1").ok
    assert not checks.check_rollback_recorded([], "pvc-1").ok  # nothing to lose: the later check could not fail
    assert not checks.check_rollback_recorded(["a"], "").ok
    assert checks.check_rollback_off([], "pvc-1", "pvc-1", 0, True).ok
    assert not checks.check_rollback_off(["route.route.openshift.io/rag-openwebui"], "pvc-1", "pvc-1", 0, True).ok
    assert not checks.check_rollback_off([], "pvc-1", "pvc-2", 0, True).ok  # recreated under the same name
    assert not checks.check_rollback_off([], "pvc-1", "", 0, True).ok  # deleted
    assert not checks.check_rollback_off([], "", "", 0, True).ok
    assert not checks.check_rollback_off([], "pvc-1", "pvc-1", 1, True).ok  # a pod still runs
    assert not checks.check_rollback_off([], "pvc-1", "pvc-1", 0, False).ok  # the agent API broke
    assert checks.check_rollback_off([], "pvc-1", "pvc-1", 0, True).detail["api_ok"] is True


_CITED_CHAT = {"choices": [{"finish_reason": "stop", "message": {"content": "synthetic answer [1]"}}],
               "citations": ["synthetic, p. 1"], "citations_inferred": False}


@pytest.fixture
def acceptance(monkeypatch):
    monkeypatch.setenv("KIND_NAME", "unit")
    monkeypatch.setenv("APP_NS", "unit")
    # acceptance.py puts its directory on sys.path and imports bare checks/client: undo both at teardown.
    monkeypatch.setattr(sys, "path", list(sys.path))
    for name in ("checks", "client", "owui_acceptance"):
        if name in sys.modules:
            monkeypatch.setitem(sys.modules, name, sys.modules[name])
        else:
            monkeypatch.delitem(sys.modules, name, raising=False)
    return _load("acceptance")


@pytest.mark.parametrize("chat_status, chat_body, ok", [
    (200, _CITED_CHAT, True),
    (502, {"code": "upstream_error", "message": "answer failed"}, False),
    (200, {**_CITED_CHAT, "citations": []}, False),
    (200, {**_CITED_CHAT, "choices": [{"finish_reason": "length", "message": {"content": "cut"}}]}, False),
], ids=["answered", "upstream-error", "no-citations", "cut-off"])
def test_api_alongside_asks_the_agent_api_and_never_the_console(tmp_path, monkeypatch, acceptance, chat_status, chat_body, ok):
    """The in-pod probe, run against a stand-in agent with no console mounted (every /ui path 404)."""
    from tests.helpers_airgap import FakeHttpServer

    def respond(request):
        if (request["method"], request["path"]) == ("GET", "/healthz"):
            return 200, {"status": "ok"}
        if (request["method"], request["path"]) == ("POST", "/v1/chat"):
            return chat_status, chat_body
        return 404, {"code": "not_found", "message": "not found"}

    server = FakeHttpServer(respond)
    monkeypatch.setattr(acceptance, "AGENT_URL", server.url)
    monkeypatch.setattr(acceptance, "agent_exec", lambda code: subprocess.run(
        [sys.executable, "-"], input=code.encode(), capture_output=True, timeout=60, check=False, env={"PYTHONPATH": str(ROOT / "src")}))
    run = acceptance.Acceptance(str(tmp_path))
    try:
        verdict = run.api_alongside("rollback-off")
    finally:
        server.close()
    assert verdict.name == "api-alongside:rollback-off" and verdict.ok is ok, verdict.as_json()
    assert run.verdicts == [verdict]
    assert [(r["method"], r["path"]) for r in server.requests] == [("GET", "/healthz"), ("POST", "/v1/chat")]
    assert server.requests[1]["body"] == {"messages": [{"role": "user", "content": acceptance.QUESTION}]}
    assert "synthetic answer" not in json.dumps(verdict.as_json())


def test_rollback_on_needs_the_kept_claim_its_chats_the_grant_the_pipe_and_a_next_chat():
    sha = "a" * 64
    before = {"chat_ids": ["a", "b"], "claim_uid": "pvc-1"}
    after = {"chat_ids": ["a", "b", "c"], "claim_uid": "pvc-1", "function_sha256": sha, "models": checks.DOCS_MODELS}
    assert checks.check_rollback_on(before, after, sha, True).ok
    for bad in ({"chat_ids": ["a"]}, {"claim_uid": "pvc-2"}, {"function_sha256": None},
                {"function_sha256": "b" * 64}, {"models": []}):
        assert not checks.check_rollback_on(before, {**after, **bad}, sha, True).ok, bad
    assert not checks.check_rollback_on(before, after, sha, False).ok
    assert not checks.check_rollback_on({**before, "chat_ids": []}, after, sha, True).ok


def test_rollback_off_list_is_every_chart_open_webui_object_but_the_kept_claim():
    rendered = set()
    for path in (ROOT / "charts" / "rosetta" / "templates").glob("openwebui-*.yaml"):
        text = path.read_text()
        kind = re.search(r"^kind: (\w+)$", text, re.MULTILINE).group(1)
        name = re.search(r"^  name: (\S+)$", text, re.MULTILINE).group(1)
        rendered.add((kind, name))
    plural = {"Deployment": "deployment.apps", "Service": "service", "Route": "route.route.openshift.io",
              "NetworkPolicy": "networkpolicy.networking.k8s.io", "ConfigMap": "configmap",
              "PersistentVolumeClaim": "persistentvolumeclaim"}
    expected = {f"{plural[k]}/{n}" for k, n in rendered} - {"persistentvolumeclaim/rag-openwebui-data"}
    assert ("PersistentVolumeClaim", "rag-openwebui-data") in rendered
    assert set(checks.OPENWEBUI_OBJECTS) == expected


def _platform(ns="ns1"):
    text = (DIR / "kind-platform.yaml").read_text().replace("@OWUI_UID@", str(UID)).replace("@APP_NS@", ns)
    return [d for d in yaml.safe_load_all(text) if d]


def test_platform_stand_ins_are_the_route_api_and_the_uid_assignment_for_the_front_end_and_its_copy_pod():
    docs = {d["kind"]: d for d in _platform()}
    assert sorted(docs) == ["CustomResourceDefinition", "MutatingAdmissionPolicy", "MutatingAdmissionPolicyBinding"]
    crd = docs["CustomResourceDefinition"]["spec"]
    assert docs["CustomResourceDefinition"]["metadata"]["name"] == "routes.route.openshift.io"
    assert crd["group"] == "route.openshift.io" and crd["names"]["kind"] == "Route" and crd["scope"] == "Namespaced"
    assert [(v["name"], v["served"], v["storage"]) for v in crd["versions"]] == [("v1", True, True)]
    tls = crd["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]["tls"]["properties"]
    assert "reencrypt" in tls["termination"]["enum"]
    policy = docs["MutatingAdmissionPolicy"]["spec"]
    assert policy["matchConstraints"]["resourceRules"] == [
        {"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["pods"]}]
    assert [c["expression"] for c in policy["matchConditions"]] == [(
        "(has(object.metadata.labels) && 'app' in object.metadata.labels"
        " && object.metadata.labels['app'] == 'rag-openwebui')"
        " || (has(object.metadata.name) && object.metadata.name == 'rag-openwebui-copy')")]
    expr = policy["mutations"][0]["applyConfiguration"]["expression"]
    assert f"runAsUser: {UID}" in expr and "runAsGroup: 0" in expr and f"fsGroup: {UID}" in expr
    assert UID >= checks.UID_RANGE_START
    binding = docs["MutatingAdmissionPolicyBinding"]["spec"]
    assert binding["policyName"] == docs["MutatingAdmissionPolicy"]["metadata"]["name"]
    assert binding["matchResources"]["namespaceSelector"] == {"matchLabels": {"kubernetes.io/metadata.name": "ns1"}}


def test_platform_stand_ins_never_reach_a_product_path():
    product = [*(ROOT / "charts").rglob("*"), *(ROOT / "scripts" / "airgap").rglob("*"), ROOT / "images.txt",
               ROOT / "airgap.env.example"]
    for path in product:
        if path.is_file() and path.suffix not in (".tgz",):
            text = path.read_text(errors="replace")
            assert "kind-platform" not in text and "rehearsal-stand-in" not in text, path


def _shell(script, tmp_path, env=None):
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False,
                          env={**os.environ, **(env or {})}, cwd=tmp_path)


HTPASSWD_STUB = """#!/bin/sh
# stub: argv is recorded, the password must arrive on stdin
echo "$*" >> "$ARGV_LOG"
pw=$(cat)
[ -n "$pw" ] || exit 9
[ "${STUB_EMPTY:-0}" = 1 ] && exit 0
printf '%s:$2y$10$%s\\n' "$3" "$(printf %s "$pw" | sha256sum | cut -c1-53)"
"""


def test_operator_hasher_reads_each_password_on_stdin_and_gives_dex_one_2b_hash_per_user(tmp_path):
    stub = tmp_path / "bin" / "htpasswd"
    stub.parent.mkdir()
    stub.write_text(HTPASSWD_STUB)
    stub.chmod(0o755)
    state = tmp_path / "state"
    script = f"""
set -eu
HERE={DIR}; REPO={ROOT}; STATE={state}; PYH="python3 -I {DIR}/client.py"
die() {{ echo "$*" >&2; exit 1; }}
. $HERE/lib.sh
$PYH secrets "$STATE" >/dev/null
OWUI_HASHER=htpasswd bcrypt_hashes
"""
    env = {"PATH": f"{stub.parent}:{os.environ['PATH']}", "ARGV_LOG": str(tmp_path / "argv.log")}
    proc = _shell(script, tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    hashes = (state / "hashes.txt").read_text().split()
    assert len(hashes) == len(client.USERS) and all(h.startswith("$2b$10$") for h in hashes)
    assert (state / "dex-config.yaml").read_text().count("$2b$10$") == len(client.USERS)
    argv = (tmp_path / "argv.log").read_text()
    for user in client.USERS:
        assert (state / f"{user}.password").read_text().strip() not in argv  # never on argv
    assert argv.splitlines() == [f"-niBC 10 {u}" for u in client.USERS]
    env["STUB_EMPTY"] = "1"
    bad = _shell(script, tmp_path, env)
    assert bad.returncode != 0 and "one bcrypt hash per user" in bad.stderr


def _acceptance(tmp_path, *args, env=None):
    base = {"KIND_NAME": "b3-none", "APP_NS": "ns1", "OWUI_STATE": str(tmp_path / "state"),
            "KUBECTL": str(tmp_path / "no-kubectl")}
    return subprocess.run(["sh", str(DIR / "acceptance.sh"), *args], capture_output=True, text=True, check=False,
                          env={**os.environ, **base, **(env or {})})


def test_site_env_is_a_complete_site_configuration_the_product_validator_accepts(tmp_path):
    proc = _acceptance(tmp_path, "operator", "site-env")
    assert proc.returncode == 0, proc.stderr
    values = dict(line.split("=", 1) for line in proc.stdout.splitlines())
    spec = importlib.util.spec_from_file_location("b3_model_config", ROOT / "scripts" / "airgap" / "model_config.py")
    model_config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(model_config)
    config = model_config.openwebui_config(values)
    assert config["enabled"] is True and config["host"] == "owui.localhost"
    # The chart's redirect (https://HOST/oauth/oidc/callback, no port) is the one the test IdP allows.
    assert f"https://{config['host']}" == client.OWUI_URL
    assert config["oidc"]["providerUrl"] == client.DEX_ISSUER + "/.well-known/openid-configuration"
    roles = set(config["oidc"]["allowedRoles"].split(",")) | set(config["oidc"]["adminRoles"].split(","))
    assert client.USERS["other-user"][0] not in roles  # the revocation check keeps its counterexample
    assert config["oidc"]["adminRoles"] == client.USERS[client.ADMIN][0]
    example = (ROOT / "airgap.env.example").read_text()
    assert all(f"# {key}=" in example for key in values), "every key is a documented operator key"
    assert values["OPENWEBUI_IDP_CA_FILE"] == str(tmp_path / "state" / "pki" / "ca.crt")


def test_operator_mode_refuses_a_port_the_chart_cannot_render_and_a_missing_workspace(tmp_path):
    proc = _acceptance(tmp_path, "operator", "prepare", env={"OWUI_WORKSPACE": str(ROOT), "OWUI_PORT": "8443"})
    assert proc.returncode != 0 and "OWUI_PORT=443" in proc.stderr
    proc = _acceptance(tmp_path, "operator", "prepare", env={"OWUI_WORKSPACE": str(tmp_path)})
    assert proc.returncode != 0 and "no chart Pipe" in proc.stderr
    assert _acceptance(tmp_path, "operator", "bogus").returncode == 2


def test_the_kind_lane_values_pass_the_chart_schema(tmp_path):
    """The lane renders the chart with values.yaml; a key the schema no longer has
    (the retired console Route and sidecar image, ADR-0018) would stop it."""
    out = tmp_path / "values.yaml"
    env = {**os.environ, "OWUI_IMAGE": "owui.local/openwebui:v1", "NGINX_IMAGE": "owui.local/nginx:v1",
           "OWUI_HOST": "owui.localhost", "POD_CIDR": "10.244.0.0/16", "DEX_ISSUER": "https://dex.localhost"}
    script = f'HERE={DIR}; REPO={ROOT}; . {DIR}/lib.sh; render_values {out}'
    assert subprocess.run(["sh", "-c", script], env=env, check=False).returncode == 0
    proc = subprocess.run(["helm", "template", "rag", str(ROOT / "charts" / "rosetta"), "--namespace", "ns1",
                           "-f", str(out), "--show-only", "templates/openwebui-route.yaml"],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    values = yaml.safe_load(out.read_text())
    assert "oauthProxy" not in values["images"] and "enabled" not in values["route"]


def _route_json(tmp_path, *sets):
    proc = subprocess.run(["helm", "template", "rag", str(ROOT / "charts" / "rosetta"), "--namespace", "ns1",
                           "-f", str(ROOT / "charts" / "rosetta" / "ci" / "openwebui-site-values.yaml"),
                           "--set", "openwebui.host=owui.localhost", *sets,
                           "--show-only", "templates/openwebui-route.yaml"],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    path = tmp_path / "route.json"
    path.write_text(json.dumps(yaml.safe_load(proc.stdout)))
    return path


def _router(tmp_path, route):
    out = tmp_path / "ca.crt"
    script = f'HERE={DIR}; . {DIR}/lib.sh; route_for_router {route} owui.localhost {out}'
    return _shell(script, tmp_path), out


def test_router_stand_in_takes_host_ca_and_timeout_from_the_charts_route(tmp_path):
    proc, out = _router(tmp_path, _route_json(tmp_path))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "300"
    assert "FAKE-TEST-CA-NOT-A-CERTIFICATE" in out.read_text()
    proc, _ = _router(tmp_path, _route_json(tmp_path, "--set", "route.timeoutSeconds=120"))
    assert proc.stdout.strip() == "120"


def test_router_stand_in_refuses_a_route_it_would_serve_differently(tmp_path):
    good = json.loads(_route_json(tmp_path).read_text())
    for mutate in (lambda r: r["spec"].__setitem__("host", "other.localhost"),
                   lambda r: r["spec"]["tls"].__setitem__("termination", "edge"),
                   lambda r: r["spec"]["to"].__setitem__("name", "rag-agent"),
                   lambda r: r["spec"]["tls"].pop("destinationCACertificate"),
                   lambda r: r["metadata"]["annotations"].clear()):
        route = json.loads(json.dumps(good))
        mutate(route)
        path = tmp_path / "bad.json"
        path.write_text(json.dumps(route))
        (tmp_path / "ca.crt").unlink(missing_ok=True)
        proc, out = _router(tmp_path, path)
        assert proc.returncode != 0 and "cannot serve Route rag-openwebui" in proc.stderr
        assert not out.exists()


def _kind_job():
    return yaml.safe_load((ROOT / ".github" / "workflows" / "e2e.yml").read_text())["jobs"]["kind-live-rehearsal"]


GATED = "sh rehearsal-infra/scripts/ci/egress_gate.sh run bash -e {0}"
OPERATOR_IF = "matrix.lane == 'openwebui-operator'"


def test_operator_lane_runs_the_site_commands_behind_the_gate_and_never_applies_chart_objects():
    job = _kind_job()
    assert "openwebui-operator" in job["strategy"]["matrix"]["lane"]
    # Empty is unset for common.sh: the lane's airgap.env decides; every other lane opts out.
    assert job["env"]["OPENWEBUI_ENABLED"] == "${{ matrix.lane != 'openwebui-operator' && 'false' || '' }}"
    steps = job["steps"]
    names = [s.get("name", "") for s in steps]
    boundary = names.index("Close the network boundary (block public egress, prove it)")
    own = [(i, s) for i, s in enumerate(steps) if s.get("if") == OPERATOR_IF]
    text = "\n".join(s["run"] for _, s in own)
    assert "acceptance.sh deploy" not in text and "helm " not in text and "kubectl apply" not in text
    assert text.count("sh scripts/tools/run-task.sh airgap:pipeline") == 1
    assert text.count("sh scripts/tools/run-task.sh airgap:deploy") == 8
    order = []
    for i, step in own:
        order += re.findall(r"(?:acceptance\.sh operator|\$OWUI) ([a-z-]+)", step["run"])
        if "operator images" in step["run"]:
            assert i < boundary and "shell" not in step
        else:
            assert i > boundary and step["shell"] == GATED, step["name"]
    assert order == ["images", "site-env", "prepare", "admin", "run", "paced", "record", "off", "on",
                     "record", "copy-out", "copy-later", "restore", "restored",
                     "tools-prepare", "tools-env", "paced-tools", "menu-file", "menu", "goals-prepare", "goals-file", "goals"]
    pipeline = next(s for _, s in own if "airgap:pipeline" in s["run"])
    assert names.index(pipeline["name"]) > names.index(next(s["name"] for _, s in own if "operator prepare" in s["run"]))
    # The chart-objects lane's deploy never runs in the operator lane, nor does the --skip-load pipeline.
    for step in steps:
        if "acceptance.sh deploy" in step.get("run", ""):
            assert step.get("if") == "matrix.lane == 'openwebui'", step["name"]
    skip_load = next(s for s in steps if s.get("name", "").startswith("airgap-pipeline LIVE"))
    assert "pipeline.sh --skip-load" in skip_load["run"] and skip_load["if"] == "matrix.lane != 'openwebui-operator'"


def test_only_the_operator_lane_cluster_serves_the_alpha_admission_api(tmp_path):
    job = _kind_job()
    step = next(s for s in job["steps"] if s.get("name") == "Start authenticated TLS registry + Kind")
    code = step["run"].split("<<'PY_KIND'\n", 1)[1].split("\nPY_KIND", 1)[0]
    for lane in job["strategy"]["matrix"]["lane"]:
        out = tmp_path / f"{lane}.json"
        proc = subprocess.run([sys.executable, "-", str(out), "/trust", lane], input=code, text=True,
                              capture_output=True, check=False)
        assert proc.returncode == 0, proc.stderr
        config = json.loads(out.read_text())
        if lane == "openwebui-operator":
            assert config["featureGates"] == {"MutatingAdmissionPolicy": True}
            assert config["runtimeConfig"] == {"admissionregistration.k8s.io/v1alpha1": "true"}
            assert [n["role"] for n in config["nodes"]] == ["control-plane"]  # acceptance.sh's NODE
        else:
            assert "featureGates" not in config and "runtimeConfig" not in config, lane



# ------------------------------------------------------------------ slow model
PACED = {"paced_marker": "ZQPACEDSTANDIN", "paced_ttft_ms": 150000.0, "paced_stream_ms": 90000.0}


def test_paced_config_needs_a_marker_a_long_silence_a_long_stream_and_room_under_the_deadline():
    assert checks.check_paced_config(PACED, 270).ok
    for bad, deadline in (({**PACED, "paced_marker": ""}, 270), ({**PACED, "paced_ttft_ms": 119000.0}, 270),
                          ({**PACED, "paced_stream_ms": 59000.0}, 270), (PACED, 0), (PACED, 259), ({}, 270)):
        assert not checks.check_paced_config(bad, deadline).ok, (bad, deadline)


def _paced(path, **over):
    base = {"path": path, "completion_status": 200, **GOOD_ANSWER, "max_gap_s": 240.5, "end_s": 241.0,
            "saved_content_s": 160.0, "done_s": 243.0}
    if path == "api-stream":
        base = {"path": path, "completion_status": 200, "reply": "sse", "content_chars": 300, "cited_lines": 1,
                "finish": "stop", "done_frame": True, "first_content_s": 170.2, "last_content_s": 240.4,
                "max_gap_s": 170.0, "end_s": 240.5}
    return {**base, **over}


@pytest.mark.parametrize("path,bad", [
    ("ui-task", {"source_chips": 0}), ("ui-task", {"saved_content_s": 140.0}), ("ui-task", {"done_s": 235.0}),
    ("ui-task", {"done": False}), ("ui-task", {"completion_status": 500}),
    ("api-chat", {"max_gap_s": 3.0}), ("api-chat", {"end_s": 200.0}), ("api-chat", {"source_documents": 0}),
    ("api-stream", {"cited_lines": 0}), ("api-stream", {"finish": None}), ("api-stream", {"done_frame": False}),
    ("api-stream", {"first_content_s": 20.0}), ("api-stream", {"max_gap_s": 10.0}),
    ("api-stream", {"last_content_s": 230.0}), ("api-stream", {"content_chars": 0}),
])
def test_a_paced_answer_must_complete_cited_and_take_the_paced_time(path, bad):
    good = checks.check_paced_chat(_paced(path), 150.0, 90.0)
    assert good.ok and good.name == f"paced-{path}", good.detail
    assert not checks.check_paced_chat(_paced(path, **bad), 150.0, 90.0).ok
    assert not checks.check_paced_chat(_paced(path), 0.0, 90.0).ok
    assert not checks.check_paced_chat(_paced("other"), 150.0, 90.0).ok


def test_answer_verdicts_carry_the_client_timings_and_never_text():
    verdict = checks.check_answer({**GOOD_ANSWER, "path": "api-chat", "end_s": 12.5, "max_gap_s": 12.4,
                                   "done_s": 14.0, "content": "never copied"})
    assert verdict.detail["end_s"] == 12.5 and verdict.detail["path"] == "api-chat"
    assert "content" not in verdict.detail


def _mock(tag, env):
    import threading
    from http.server import ThreadingHTTPServer
    keys = ("MOCK_PACED_MARKER", "MOCK_PACED_TTFT_MS", "MOCK_PACED_STREAM_MS", "MOCK_PACED_PLAN_MS",
            "MOCK_PACED_FAULT_MARKER")
    saved = {k: os.environ.pop(k, None) for k in keys}
    os.environ.update(env)
    try:
        spec = importlib.util.spec_from_file_location(f"mock_vllm_paced_{tag}", ROOT / "scripts" / "mock_vllm.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for k in keys:
            os.environ.pop(k, None)
            if saved[k] is not None:
                os.environ[k] = saved[k]
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _stream(url, question):
    import http.client
    import time
    host, port = url.removeprefix("http://").split(":")
    body = json.dumps({"model": "mock-reasoning", "stream": True, "messages": [
        {"role": "system", "content": "x"},
        {"role": "user", "content": f"{question}\n[1] SA22-0000-00 outline, p. 3\nIEA500I means a test."}]})
    t0 = time.monotonic()
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    conn.request("POST", "/v1/chat/completions", body=body, headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    headers_s = time.monotonic() - t0
    first = None
    data = b""
    while line := resp.readline():
        if first is None and line.startswith(b"data: {"):
            first = time.monotonic() - t0
        data += line
    return headers_s, first, time.monotonic() - t0, data


def test_slow_model_stand_in_paces_only_the_marked_question_and_keeps_the_reply_body():
    import urllib.request

    paced, paced_url = _mock("on", {"MOCK_PACED_MARKER": "ZQTESTMARK1", "MOCK_PACED_TTFT_MS": "600",
                                    "MOCK_PACED_STREAM_MS": "600"})
    plain, plain_url = _mock("off", {})
    try:
        headers_s, first, total, body = _stream(paced_url, "What is IEA500I? ZQTESTMARK1")
        # Headers first, then the silent first-token wait, then a stream spread over its time.
        assert headers_s < 0.4 and first >= 0.6 and total >= 1.2, (headers_s, first, total)
        assert body == _stream(plain_url, "What is IEA500I? ZQTESTMARK1")[3]  # same bytes as unpaced
        quick = _stream(paced_url, "What is IEA500I?")  # no marker: instant
        assert quick[2] < 0.5 and quick[3] == _stream(plain_url, "What is IEA500I?")[3]
        health = json.loads(urllib.request.urlopen(paced_url + "/healthz", timeout=5).read())
        assert {k: health[k] for k in PACED} == {"paced_marker": "ZQTESTMARK1", "paced_ttft_ms": 600.0,
                                                 "paced_stream_ms": 600.0}
        off = json.loads(urllib.request.urlopen(plain_url + "/healthz", timeout=5).read())
        assert not checks.check_paced_config(off, 270).ok  # the default is off
    finally:
        for server in (paced, plain):
            server.shutdown()
            server.server_close()


def _post(url, messages, stream):
    import http.client
    import time
    host, port = url.removeprefix("http://").split(":")
    body = json.dumps({"model": "mock-reasoning", "stream": stream, "messages": messages})
    t0 = time.monotonic()
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    conn.request("POST", "/v1/chat/completions", body=body, headers={"Content-Type": "application/json"})
    data = conn.getresponse().read()
    return time.monotonic() - t0, data


def _content(data, stream):
    if not stream:
        return json.loads(data)["choices"][0]["message"]["content"]
    frames = [json.loads(line[6:]) for line in data.decode().splitlines()
              if line.startswith("data: {")]
    return "".join(frame["choices"][0]["delta"].get("content", "") for frame in frames)


@pytest.mark.parametrize("stream", [False, True])
def test_slow_model_stand_in_answers_the_selection_call_at_once_in_retrieval_order(stream):
    """Candidate selection is on by default: the stand-in answers the selection call at once, even
    when paced, in retrieval order, so no lane answer moves; the answer call stays paced."""
    from rosetta.agent.answer_select import (
        build_select_messages,
        order_selection,
        parse_selection,
    )
    from tests.helpers_agent_local import agent_hit

    candidates = [agent_hit(f"Step {n} text.", chunk_id=f"c{n}", page_label=str(n)) for n in range(1, 7)]
    question = "What does the operator do next? ZQTESTMARK1"
    messages = [{"role": m.role, "content": m.content}
                for m in build_select_messages(question, None, candidates, 4)]
    by_need = [{"role": m.role, "content": m.content}
               for m in build_select_messages(question, None, candidates, 4, by_need=True)]
    every = [{"role": m.role, "content": m.content}  # a limit above the count: every candidate
             for m in build_select_messages(question, None, candidates, 6)]
    paced, paced_url = _mock("select", {"MOCK_PACED_MARKER": "ZQTESTMARK1", "MOCK_PACED_TTFT_MS": "1500",
                                        "MOCK_PACED_STREAM_MS": "0"})
    try:
        elapsed, data = _post(paced_url, messages, stream)
        reply = _content(data, stream)
        assert elapsed < 1.0, elapsed
        assert reply == "[1, 2, 3, 4]"
        picked = parse_selection(reply, len(candidates))
        assert order_selection(candidates, picked, 4) == candidates[:4]
        assert _content(_post(paced_url, by_need, stream)[1], stream) == reply
        assert _content(_post(paced_url, every, stream)[1], stream) == "[1, 2, 3, 4, 5, 6]"
        answer = [{"role": "system", "content": "x"},
                  {"role": "user", "content": f"{question}\n[1] SA22-0000-00 outline, p. 3\nIEA500I means a test."}]
        slow, _ = _post(paced_url, answer, stream)
        assert slow >= 1.5, slow
    finally:
        paced.shutdown()
        paced.server_close()


@pytest.mark.parametrize("env", [{"MOCK_PACED_MARKER": "short"}, {"MOCK_PACED_MARKER": "has space 12"},
                                 {"MOCK_PACED_TTFT_MS": "-1"}, {"MOCK_PACED_STREAM_MS": "inf"}])
def test_slow_model_stand_in_refuses_a_bad_setting(env):
    with pytest.raises(ValueError):
        _mock("bad", env)


def _timed_client(tmp_path, monkeypatch, handler_body):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            handler_body(self)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    monkeypatch.setattr(client, "OWUI_URL", f"http://127.0.0.1:{server.server_address[1]}")
    session = object.__new__(client.Session)
    session.state, session.ctx = str(tmp_path), None
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "docs-user.token").write_text("t")
    return server, session


def test_client_times_an_sse_reply_and_counts_its_cited_lines_without_keeping_text(tmp_path, monkeypatch):
    import time

    def sse(h):
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.end_headers()
        h.wfile.flush()
        time.sleep(0.5)
        for text in ("The answer ", "SECRETWORD.\n\n**Citations:**\n- Manual A, p. 3\n- Manual B, p. 4"):
            h.wfile.write(b"data: " + json.dumps({"choices": [{"delta": {"content": text}}]}).encode() + b"\n\n")
            h.wfile.flush()
            time.sleep(0.3)
        h.wfile.write(b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n')

    server, session = _timed_client(tmp_path, monkeypatch, sse)
    try:
        result = session.stream_completion("docs-user", "m", "q")
    finally:
        server.shutdown()
        server.server_close()
    assert result["reply"] == "sse" and result["completion_status"] == 200
    assert result["cited_lines"] == 2 and result["finish"] == "stop" and result["done_frame"] is True
    assert result["first_content_s"] >= 0.5 and result["max_gap_s"] >= 0.5 and result["last_content_s"] >= 0.8
    assert "SECRETWORD" not in json.dumps(result)


def test_client_times_a_json_reply_as_one_silence(tmp_path, monkeypatch):
    import time

    def late_json(h):
        time.sleep(0.6)
        data = b'{"choices": []}'
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    server, session = _timed_client(tmp_path, monkeypatch, late_json)
    try:
        status, timing = session._post_timed("docs-user", "/api/chat/completions", {}, 10)
    finally:
        server.shutdown()
        server.server_close()
    assert status == 200 and timing["reply"] == "json"
    assert timing["max_gap_s"] >= 0.6 and timing["end_s"] >= 0.6 and timing["first_content_s"] is None


def test_lane_paces_only_the_operator_lane_within_the_charts_agent_deadline():
    job = _kind_job()
    step = next(s for s in job["steps"] if s.get("name", "").startswith("Deploy mock vLLM"))
    env = dict(re.findall(r'\{name: (MOCK_PACED_\w+), value: "([^"]*)"\}', step["run"]))
    assert env["MOCK_PACED_MARKER"] == "${{ matrix.lane == 'openwebui-operator' && 'ZQPACEDSTANDIN' || '' }}"
    deadline = yaml.safe_load((ROOT / "charts" / "rosetta" / "values.yaml").read_text())["requestDeadlineSeconds"]
    state = {"paced_marker": "ZQPACEDSTANDIN", "paced_ttft_ms": float(env["MOCK_PACED_TTFT_MS"]),
             "paced_stream_ms": float(env["MOCK_PACED_STREAM_MS"])}
    assert checks.check_paced_config(state, deadline).ok
    paced = next(s for s in job["steps"] if s.get("name", "").startswith("Open WebUI under a slow model"))
    assert "acceptance.sh operator paced" in paced["run"]
    assert paced["if"] == OPERATOR_IF and paced["shell"] == GATED


def _forward_shell(tmp_path, kubectl_body, script):
    """acceptance.sh's forward helpers under dash (CI's sh), with a fake kubectl."""
    text = (DIR / "acceptance.sh").read_text()
    helpers = text[text.index('PF_PIDS=""\n'):text.index("\nrun() {")]
    fake = tmp_path / "kubectl"
    fake.write_text("#!/bin/sh\n" + kubectl_body)
    fake.chmod(0o755)
    (tmp_path / "logs").mkdir()
    prelude = (f'KUBECTL={fake}; KIND_NAME=t; STATE={tmp_path}\n'
               'say() { echo "==> $*"; }; die() { echo "ERROR: $*" >&2; exit 1; }\n'
               # The real one asks the cluster for seconds, and the router's forward has written its words by then.
               'stand_ins_kept() { set -- $PF_PIDS; wait "$1"; echo "stand-ins kept" >&2; }\n')
    shell = shutil.which("dash") or "sh"
    return subprocess.run([shell, "-c", prelude + helpers + "\n" + script], capture_output=True, text=True,
                          check=False, timeout=30)


def test_stopping_the_forwards_ends_kubectl_itself_so_the_next_phase_can_bind(tmp_path):
    pids = tmp_path / "pids"
    proc = _forward_shell(tmp_path, f'echo $$ >> {pids}\nexec sleep 300\n',
                          "forward ns a 1 2; forward ns b 3 4; sleep 0.5; forwards_alive; stop_forwards")
    assert proc.returncode == 0, proc.stderr
    started = pids.read_text().split()
    assert len(started) == 2
    for pid in started:
        assert not Path(f"/proc/{pid}").exists(), "a port-forward outlived stop_forwards"


# start_forwards as every phase calls it, without its two seconds between tries; HEALTH stands in for client.py.
def _start_forwards(tmp_path, router, health):
    probe = tmp_path / "health"
    probe.write_text("#!/bin/sh\n" + health)
    probe.chmod(0o755)
    body = f'echo "$8 $9" >> {tmp_path}/calls\ncase "$8" in svc/router)\n{router}\nesac\nexec sleep 300\n'
    return _forward_shell(tmp_path, body, "OWUI_PORT=443; DEX_PORT=5556; sleep() { command sleep 0.02; }; "
                                          f"PYH={probe}; start_forwards; echo connected")


def test_a_forward_that_ends_while_the_start_waits_is_started_again(tmp_path):
    """kubectl ends a forward when the pod refuses one connection, as it does before its program listens."""
    proc = _start_forwards(tmp_path, f"""if [ ! -e {tmp_path}/once ]; then : > {tmp_path}/once; echo "error: lost connection to pod" >&2; exit 1; fi
: > {tmp_path}/held ;;""", f"[ -e {tmp_path}/held ]\n")
    assert proc.returncode == 0 and "connected" in proc.stdout, proc.stderr
    assert "lost connection to pod" in proc.stderr  # why it ended: the log itself is written anew
    assert (tmp_path / "calls").read_text().count("svc/router 443:8443") == 2


def test_a_forward_that_always_ends_fails_after_the_tries_and_shows_its_log(tmp_path):
    words = ["an error occurred forwarding 443 -> 8443", "error: lost connection to pod"]
    proc = _start_forwards(tmp_path, f'printf "%s\\n" "{words[0]}" "{words[1]}" >&2; exit 1 ;;', "exit 1\n")
    assert proc.returncode != 0 and "connected" not in proc.stdout
    _, kept, said = proc.stderr.partition("stand-ins kept\n")
    assert kept, proc.stderr
    *log, last = said.splitlines()  # what the tries before said stands above, and is no proof of this
    assert log == words and "not reachable through the port-forwards" in last, proc.stderr
    assert 2 < (tmp_path / "calls").read_text().count("svc/router") <= 60


def test_a_port_that_cannot_be_taken_fails_at_once_and_is_named(tmp_path):
    proc = _start_forwards(tmp_path, 'echo "Unable to listen on port 443: Listeners failed to create"; exit 1 ;;', "exit 1\n")
    assert proc.returncode != 0 and "Unable to listen on port 443" in proc.stderr
    assert (tmp_path / "calls").read_text().count("svc/router") == 1


def test_a_stand_in_is_rolled_out_only_when_it_listens():
    """Every phase forwards to both right after their rollouts, and one refused connection ends a forward."""
    docs = yaml.safe_load_all(re.sub(r"@\w+@", "1", (DIR / "kind-support.yaml").read_text()))
    asked = {}
    for pod in (d["spec"]["template"]["spec"] for d in docs if d["kind"] == "Deployment"):
        (container,) = pod["containers"]
        (probe,) = (v for v in container["readinessProbe"].values() if isinstance(v, dict))
        asked[container["name"]] = probe["port"] == container["ports"][0]["containerPort"]
    assert asked == {"dex": True, "router": True}


def test_a_stand_in_that_is_not_ready_leaves_its_state_in_a_file_that_the_job_uploads(tmp_path):
    (tmp_path / "logs").mkdir()
    kept = tmp_path / "logs" / "apply-support.log"
    kept.write_text("deployment.apps/router created\n")
    script = f"""set -eu
STATE={tmp_path}; . {DIR}/lib.sh
die() {{ echo "ERROR: $*" >&2; exit 1; }}
k() {{ case "$*" in
    *"rollout status"*) return 1 ;;
    *"-o name") echo pod/one ;;
    *--previous*) echo "SAID $*"; return 1 ;;
    *) echo "SAID $*" ;;
esac; }}
stand_in_ready owui-router router
echo went on"""
    proc = _shell(script, tmp_path)
    assert proc.returncode != 0 and "went on" not in proc.stdout and "router is not Ready" in proc.stderr
    text = kept.read_text()
    assert text.startswith("deployment.apps/router created\n")
    for ns in ("owui-idp", "owui-router"):
        for said in ("get pods -o wide", "describe pods", "logs pod/one --tail=50", "logs pod/one --tail=50 --previous"):
            assert f"SAID -n {ns} {said}\n" in text
    step = next(s for s in _kind_job()["steps"] if s.get("name", "").startswith("Open WebUI acceptance evidence"))
    assert "logs/apply-support.log" in step["run"] and step["if"].startswith("always()")


# ------------------------------------------------------------------ copy-out and restore
def test_copy_later_needs_an_answered_chat_the_copy_lacks():
    assert checks.check_copy_later(["c9"], True).ok
    assert not checks.check_copy_later([], True).ok  # nothing written after the copy: restored could not fail
    assert not checks.check_copy_later(["c9"], False).ok


def test_restored_needs_the_later_chat_gone():
    assert checks.check_restored(["c9"], ["a", "b", "n"]).ok
    assert not checks.check_restored(["c9"], ["a", "b", "c9"]).ok  # the restore left B's data
    assert not checks.check_restored([], ["a"]).ok


_COPY_KUBECTL = r"""#!/bin/sh
# Fake kubectl for the deploy.md copy-out and restore blocks: /data is the directory $VOL.
echo "$*" >> "$STUB_LOG"
[ "$1" = --context ] && shift 2
[ "$1" = -n ] && shift 2
verb=$1; shift
case "$verb" in
    get)
        case "$*" in
            *imagePullSecrets*) printf '%s' "$STUB_PULL" ;;
            *jsonpath*) printf '%s' example.invalid/owui:v1 ;;
            *rag-openwebui-copy*) [ -z "${STUB_LEFT:-}" ] || echo pod/rag-openwebui-copy ;;
            *) [ -z "${STUB_GET_FAIL:-}" ] || exit 1 ;;
        esac ;;
    scale|wait|delete) ;;
    apply) cp "$2" "$STUB_APPLIED" ;;
    exec)
        [ "$1" = -i ] && shift
        shift 2  # the pod and --
        case "$*" in *sha256sum*) [ -z "${STUB_BAD_SHA:-}" ] || { echo "$(printf '0%.0s' $(seq 64))  webui.db"; exit 0; } ;; esac
        n=$#
        for a; do set -- "$@" "$(printf '%s' "$a" | sed "s|/data|$VOL|g")"; done
        shift "$n"
        exec "$@" ;;
    *) echo "unexpected kubectl $verb" >&2; exit 9 ;;
esac
"""


def _copy_lane(tmp_path):
    ws = tmp_path / "ws"
    (ws / "docs").mkdir(parents=True)
    shutil.copy(ROOT / "docs" / "deploy.md", ws / "docs" / "deploy.md")
    pipe = ws / "charts" / "rosetta" / "files" / "openwebui" / "docs_pipe.py"
    pipe.parent.mkdir(parents=True)
    pipe.write_text("")
    vol = tmp_path / "vol"
    (vol / "uploads").mkdir(parents=True)
    (vol / "webui.db").write_bytes(os.urandom(4096))
    (vol / "uploads" / "a.txt").write_text("a")
    (vol / "lost+found").mkdir()
    (vol / "lost+found").chmod(0o000)  # root-only on a block volume: unreadable to the pod
    stub = tmp_path / "kubectl"
    stub.write_text(_COPY_KUBECTL)
    stub.chmod(0o755)
    env = {"KUBECTL": str(stub), "OWUI_WORKSPACE": str(ws), "VOL": str(vol), "STUB_LOG": str(tmp_path / "kubectl.log"),
           "STUB_APPLIED": str(tmp_path / "applied.yaml"), "STUB_PULL": ""}
    return vol, env


@pytest.mark.parametrize("pull", ["", "internal-registry-pull-secret"])
def test_deploy_md_copy_out_and_restore_blocks_run_as_written_and_round_trip_the_volume(tmp_path, pull):
    """The operator's blocks against a fake kubectl exec on a local directory: the copy skips
    lost+found and is 0600; the restore drops B's writes and restores A's exact bytes."""
    vol, env = _copy_lane(tmp_path)
    env["STUB_PULL"] = pull
    original = (vol / "webui.db").read_bytes()
    try:
        out = _acceptance(tmp_path, "operator", "copy-out", env=env)
        assert out.returncode == 0, out.stdout + out.stderr
        pod = yaml.safe_load((tmp_path / "applied.yaml").read_text())
        spec = pod["spec"]
        assert pod["metadata"]["name"] == "rag-openwebui-copy"
        assert spec["imagePullSecrets"] == ([{"name": pull}] if pull else [])
        assert spec["containers"][0]["image"] == "example.invalid/owui:v1"
        assert spec["automountServiceAccountToken"] is False
        assert spec["containers"][0]["securityContext"]["readOnlyRootFilesystem"] is True
        assert spec["volumes"] == [{"name": "data", "persistentVolumeClaim": {"claimName": "rag-openwebui-data"}}]
        copy = tmp_path / "state" / "owui-copy" / "owui-data-A.tar"
        assert copy.stat().st_mode & 0o777 == 0o600
        assert "./lost+found" not in subprocess.run(["tar", "-tf", str(copy)], capture_output=True, text=True,
                                                     check=True).stdout.split()
        # B starts: it migrates the database and writes files A never had.
        (vol / "webui.db").write_bytes(b"migrated by B")
        (vol / "b-only").mkdir()
        (vol / "b-only" / "x").write_text("x")
        out = _acceptance(tmp_path, "operator", "restore", env=env)
        assert out.returncode == 0, out.stdout + out.stderr
        assert (vol / "webui.db").read_bytes() == original
        assert not (vol / "b-only").exists()
        assert (vol / "uploads" / "a.txt").read_text() == "a"
        assert (vol / "lost+found").is_dir()
    finally:
        (vol / "lost+found").chmod(0o700)


def test_copy_out_and_restore_refuse_a_hash_that_does_not_match(tmp_path):
    vol, env = _copy_lane(tmp_path)
    try:
        bad = _acceptance(tmp_path, "operator", "copy-out", env={**env, "STUB_BAD_SHA": "1"})
        assert bad.returncode != 0 and "differs from the pod's" in bad.stderr
        assert _acceptance(tmp_path, "operator", "copy-out", env=env).returncode == 0
        (tmp_path / "state" / "owui-copy" / "owui-db-A.sha256.pod").write_text("1" * 64 + "  webui.db\n")
        bad = _acceptance(tmp_path, "operator", "restore", env=env)
        assert bad.returncode != 0 and "restored webui.db differs from the copy" in bad.stderr
        # No copy: refuse before any change to the volume or the cluster.
        none = tmp_path / "fresh"
        (tmp_path / "kubectl.log").write_text("")
        before = (vol / "webui.db").read_bytes()
        bad = _acceptance(none, "operator", "restore", env=env)
        assert bad.returncode != 0 and "no copy in" in bad.stderr
        assert (vol / "webui.db").read_bytes() == before
        assert (tmp_path / "kubectl.log").read_text() == ""
    finally:
        (vol / "lost+found").chmod(0o700)


def test_a_missing_sh_fence_never_runs_the_next_anchors_block(tmp_path):
    vol, env = _copy_lane(tmp_path)
    doc = Path(env["OWUI_WORKSPACE"]) / "docs" / "deploy.md"
    text = doc.read_text()
    anchor = text.index('<a id="owui-copy-out"></a>')
    fence = text.index("```sh\n", anchor)
    doc.write_text(text[:fence] + "```bash\n" + text[fence + len("```sh\n"):])
    try:
        bad = _acceptance(tmp_path, "operator", "copy-out", env=env)
        assert bad.returncode != 0 and "no sh block after #owui-copy-out" in bad.stderr
        assert not (tmp_path / "kubectl.log").exists()  # the restore block below it did not run
    finally:
        (vol / "lost+found").chmod(0o700)


@pytest.mark.parametrize("stub", [{"STUB_LEFT": "1"}, {"STUB_GET_FAIL": "1"}])
def test_copy_out_fails_when_a_pod_is_left_or_the_pod_list_is_unreadable(tmp_path, stub):
    vol, env = _copy_lane(tmp_path)
    try:
        bad = _acceptance(tmp_path, "operator", "copy-out", env={**env, **stub})
        assert bad.returncode != 0 and ("the helper pod is left" in bad.stderr or "cannot list" in bad.stderr)
    finally:
        (vol / "lost+found").chmod(0o700)


# ------------------------------------------------------------------ team tools (ADR-0010 T4)
TEAM_TEMPLATES = ["errors_by_host", "job_runs"]
DOCS = sorted(m for m, _name in client.DOCS_MODELS)


def _start_line(**over):
    line = {"action": "splunk_gateway_start", "decision": "ok", "protocol": "2025-06-18",
            "session_issued": True, "templates": 2, "macros": None, "agent_tools": 2}
    return json.dumps({**line, **over})


def test_the_gateway_start_verdict_needs_its_own_ok_line_the_agents_tools_and_readiness():
    log = "\n".join(["not json", _start_line(decision="backend_refused"), _start_line()])
    assert checks.check_gateway_start(log, True, 2).ok  # the last start line decides (a restart that recovered)
    assert not checks.check_gateway_start(log, False, 2).ok
    assert not checks.check_gateway_start(_start_line(agent_tools=1), True, 2).ok
    assert not checks.check_gateway_start(_start_line() + "\n" + _start_line(decision="config_error"), True, 2).ok
    assert not checks.check_gateway_start("", True, 2).ok


def test_the_agents_call_needs_its_tools_framed_redacted_rows_and_a_refusal_of_any_other_secret():
    good = {"tools": TEAM_TEMPLATES, "rows": 2, "framed": True, "redacted": True, "raw_secret_seen": False,
            "other_secret": "unauthorized"}
    assert checks.check_agent_call(good, TEAM_TEMPLATES).ok
    for change in ({"rows": 0}, {"rows": None}, {"framed": False}, {"redacted": False}, {"raw_secret_seen": True},
                   {"tools": ["errors_by_host"]}, {"other_secret": TEAM_TEMPLATES}, {"other_secret": "upstream_error"}):
        assert not checks.check_agent_call({**good, **change}, TEAM_TEMPLATES).ok, change
    assert not checks.check_agent_call({"error": "ConnectError"}, TEAM_TEMPLATES).ok


def test_no_user_sees_a_model_beside_the_docs_models_or_a_tool_server():
    models, tools = {"team-user": DOCS, "owui-admin": DOCS}, {"team-user": [], "owui-admin": ["workspace-tool"]}
    assert checks.check_front_end_has_no_source(models, tools).ok
    for bad in ({"owui-admin": [*DOCS, "team.mock-reasoning"]}, {"team-user": []}):
        assert not checks.check_front_end_has_no_source({**models, **bad}, tools).ok, bad
    for bad in ({"team-user": ["server:mcp:splunk"]}, {"team-user": None}):  # None: the listing was not read
        assert not checks.check_front_end_has_no_source(models, {**tools, **bad}).ok, bad
    assert not checks.check_front_end_has_no_source({}, {}).ok


def test_a_team_model_left_in_the_database_must_be_stored_and_refused():
    refused = {"completion_status": 400, "content_chars": 0}
    assert checks.check_leftover_team_model(200, refused).ok
    assert not checks.check_leftover_team_model(401, refused).ok  # no row: the refusal proves nothing
    for turn in ({"completion_status": 200, "content_chars": 0}, {**refused, "content_chars": 5}, {}):
        assert not checks.check_leftover_team_model(200, turn).ok, turn


def test_the_surfaces_that_could_add_a_source_stay_closed():
    closed = {"/api/v1/configs/tool_servers": "proxy-403", "/api/v1/tasks/config/update": "proxy-403"}
    assert checks.check_closed_surfaces(closed, [checks.DOCS_FUNCTION], 401).ok
    assert checks.check_closed_surfaces(closed, [checks.DOCS_FUNCTION, checks.RATING_ACTION], 401).ok
    for bad in (({**closed, "/openai/config/update": "HTTP 200"}, [checks.DOCS_FUNCTION], 401), ({}, [checks.DOCS_FUNCTION], 401),
                (closed, [checks.RATING_ACTION], 401), (closed, [checks.DOCS_FUNCTION, "community_tool"], 401),
                (closed, [checks.DOCS_FUNCTION], 200)):  # the last: a user created a model
        assert not checks.check_closed_surfaces(*bad).ok, bad


def test_every_team_network_probe_must_meet_its_expectation():
    assert checks.check_team_network({"intruder->gateway-pod-ip:blocked": 0, "agent->gateway:reachable": 0}).ok
    assert not checks.check_team_network({"intruder->gateway-pod-ip:blocked": 1}).ok
    assert not checks.check_team_network({}).ok


def _team_step(steps, name):
    return next(i for i, s in enumerate(steps) if s.get("name", "").startswith(name))


def test_the_openwebui_lane_runs_team_tools_after_the_acceptance_behind_the_gate_and_keeps_evidence():
    job = _kind_job()
    steps = job["steps"]
    acceptance = _team_step(steps, "Open WebUI acceptance (ADR-0007")
    team = _team_step(steps, "Team tools acceptance")
    assert team == acceptance + 1
    step = steps[team]
    assert step["if"] == "matrix.lane == 'openwebui'" and step["shell"] == GATED
    assert step["run"].strip().endswith("sh rehearsal-infra/scripts/openwebui/acceptance.sh team-tools")
    evidence = steps[_team_step(steps, "Open WebUI acceptance evidence")]["run"]
    for item in ("logs/team-tools.json", "splunk-gateway.log", "fake-splunk.log"):
        assert item in evidence
    assert "/team/" not in evidence  # the state directory holds the Secret values
    # Only the chart's policies govern the gateway's egress, as for Open WebUI (a namespace-wide allow
    # would be unioned into them and the gateway's blocked probes would prove nothing).
    boundary = steps[_team_step(steps, "Close the network boundary")]["run"]
    assert "values: [rag-openwebui, rag-splunk-gateway, rag-mcp-ftp, rag-decompiler]" in boundary


def test_the_openwebui_lane_runs_zos_read_after_team_tools_behind_the_gate_and_keeps_evidence():
    steps = _kind_job()["steps"]
    team = _team_step(steps, "Team tools acceptance")
    zos = _team_step(steps, "z/OS dataset reads acceptance")
    assert zos == team + 1
    for step, phase in ((steps[zos], "zos-read"), (steps[zos + 1], "zos-c")):
        assert step["if"] == "matrix.lane == 'openwebui'" and step["shell"] == GATED
        assert step["run"].strip().endswith(f"sh rehearsal-infra/scripts/openwebui/acceptance.sh {phase}")
    # The decompiler's image of this lane is built before the boundary and goes to the lane's own registry alone.
    own = _team_step(steps, "Decompiler image of this lane")
    assert steps[own - 2]["if"] == "matrix.lane == 'openwebui'" and own < _team_step(steps, "Close the network boundary")
    assert re.findall(r"docker://([^/]+)/", steps[own]["run"]) == ["kind-registry:5000"] and "docker push" not in steps[own]["run"]
    evidence = steps[_team_step(steps, "Open WebUI acceptance evidence")]["run"]
    for item in ("logs/zos-read.json", "logs/apply-zos-bridge.log", "zos-bridge.log", "logs/zos-c.json", "decompiler.log"):
        assert item in evidence
    # The state directories hold the bridge's and the decompiler's token.
    assert "/zos/" not in evidence and "render-zos" not in evidence and "/zos-c/" not in evidence


def test_the_kind_splunk_stand_ins_render_every_placeholder_and_are_restricted():
    text = (DIR / "kind-splunk.yaml").read_text()
    script = (DIR / "acceptance.sh").read_text()
    team = script[script.index("team_tools() {"):]
    team = team[:team.index("\n}\n")]
    used = {p for line in text.splitlines() if not line.lstrip().startswith("#") for p in re.findall(r"@[A-Z_]+@", line)}
    assert sorted(used) == sorted(set(re.findall(r's#(@[A-Z_]+@)#', team)))
    for name, value in {"@APP_NS@": "rag-kind-x", "@NODE_IP@": "172.18.0.2", "@AGENT_IMAGE@": "r/agent:1",
                        "@FAKE_UID@": "1000712345", "@INTRUDER_UID@": "1000712346"}.items():
        text = text.replace(name, value)
    docs = [d for d in yaml.safe_load_all(text) if d]
    pods = {d["metadata"]["name"]: (d["spec"]["template"] if d["kind"] == "Deployment" else d)
            for d in docs if d["kind"] in ("Deployment", "Pod")}
    assert sorted(pods) == ["fake-splunk", "team-tools-intruder"]
    for name, pod in pods.items():
        verdict = checks.check_pod_security(pod)
        assert verdict.ok, (name, verdict.detail)
    probe = next(d for d in docs if d["kind"] == "NetworkPolicy")
    assert probe["spec"]["podSelector"] == {"matchLabels": {"app": "rag-splunk-gateway"}}
    assert probe["spec"]["ingress"] == [{"from": [{"ipBlock": {"cidr": "172.18.0.2/32"}}],
                                         "ports": [{"protocol": "TCP", "port": 8080}]}]
    intruder = pods["team-tools-intruder"]["metadata"]["labels"]
    assert intruder["app"] not in ("rag-openwebui", "rag-splunk-gateway")


def test_the_lane_fake_splunk_served_over_https_passes_the_gateways_start_up_check(tmp_path):
    """The pod's server (scripts/ci/fake_splunk_mcp_server.py) is the shared unit-test fake behind real
    HTTPS; the real gateway's start-up check (initialize, initialized, tools/list) passes through it."""
    import asyncio
    import socket

    from rosetta.gateways import splunk

    pki = tmp_path / "pki"
    pki.mkdir()
    ext = pki / "ext"
    ext.write_text("subjectAltName=DNS:localhost\nbasicConstraints=critical,CA:FALSE\n"
                   "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n")
    for cmd in (
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "1",
         "-subj", "/CN=lane test CA", "-keyout", str(pki / "ca.key"), "-out", str(pki / "ca.crt"),
         "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign"],
        ["openssl", "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
         "-subj", "/CN=localhost", "-keyout", str(pki / "tls.key"), "-out", str(pki / "tls.csr")],
        ["openssl", "x509", "-req", "-in", str(pki / "tls.csr"), "-CA", str(pki / "ca.crt"), "-CAkey",
         str(pki / "ca.key"), "-CAcreateserial", "-days", "1", "-extfile", str(ext), "-out", str(pki / "tls.crt")],
    ):
        subprocess.run(cmd, check=True, capture_output=True)
    token = "lane-token-" + "7" * 30
    (pki / "token").write_text(token)
    port = free_port()
    server = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "ci" / "fake_splunk_mcp_server.py"), "--port", str(port),
         "--cert", str(pki / "tls.crt"), "--key", str(pki / "tls.key"), "--module-dir", str(ROOT / "tests")],
        env={**os.environ, "FAKE_SPLUNK_TOKEN_FILE": str(pki / "token")},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(100):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        config = json.loads((ROOT / "deploy" / "gateways" / "splunk-gateway.example.json").read_text())
        config["backend"].update(base_url=f"https://localhost:{port}", ca_file=str(pki / "ca.crt"))
        path = tmp_path / "gateway.json"
        path.write_text(json.dumps(config))
        (names := tmp_path / "smf.json").write_text("{}")
        env = {"GATEWAY_CONFIG_FILE": str(path), "SPLUNK_MCP_TOKEN": token, "SPLUNK_GATEWAY_AGENT_SECRET": "a" * 40,
               "SPLUNK_SMF_NAMES_FILE": str(names)}
        with pytest.MonkeyPatch.context() as mp:
            for key, value in env.items():
                mp.setenv(key, value)
            report = asyncio.run(splunk._checked(splunk.build_gateway()))
        assert report.protocol == "2025-06-18" and report.session_issued is True
    finally:
        server.terminate()
        out, _ = server.communicate(timeout=10)
    lines = [json.loads(line) for line in out.decode().splitlines() if line.startswith("{")]
    assert [line["rpc"] for line in lines][:3] == ["initialize", "notifications/initialized", "tools/list"]
    assert all(line["status"] in (200, 202) for line in lines)
    assert token not in out.decode()


def test_team_tools_renders_the_gateway_alone_for_the_agent_and_reaches_its_phase(tmp_path):
    """The script's own steps up to the phase, with the chart really rendered: only the gateway's objects are
    applied, without a Secret value, and no argument holds one."""
    stub = tmp_path / "kubectl"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    script = f"""set -eu
HERE={DIR}; REPO={ROOT}; STATE={tmp_path}/state; APP_NS=rag-kind-x; POD_CIDR=10.244.0.0/16
OWUI_HOST=owui.localhost DEX_HOST=dex.localhost OWUI_PORT=8443 DEX_PORT=5556
OWUI_URL=https://owui.localhost:8443 DEX_ISSUER=https://dex.localhost:5556/dex
OWUI_IMAGE=example.invalid/owui:v1 NGINX_IMAGE=example.invalid/nginx:v1 HELM=helm PY={sys.executable} KUBECTL={stub}
say() {{ echo "==> $*"; }}; die() {{ echo "ERROR: $*" >&2; exit 1; }}
. "$HERE/lib.sh"
eval "$(sed -n '/^team_[a-z_]*() {{/,/^}}$/p; /^check_team_render() {{/,/^}}$/p' "$HERE/acceptance.sh")"
TEAM_GROUP=internal-team
prepare_state() {{ mkdir -p "$STATE/logs" "$STATE/render"; }}
k() {{
    echo "$*" >> "$STATE/kubectl.log"
    case "$*" in *'containers[0].image'*) echo kind-registry:5000/rosetta-agent:0123456789abcdef0123456789abcdef01234567 ;; esac
}}
kind_net() {{ echo "172.18.0.1 172.18.0.2"; }}
start_forwards() {{ :; }}; phase() {{ echo "PHASE $1"; }}
prepare_state; pki; team_tools
"""
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False, cwd=tmp_path)
    assert proc.returncode == 0 and "PHASE team-tools" in proc.stdout, proc.stderr
    assert "team render: 4 objects of rag-splunk-gateway" in proc.stdout
    state = tmp_path / "state"
    policy = next(d for d in yaml.safe_load_all((state / "team" / "gateway.yaml").read_text()) if d and d["kind"] == "NetworkPolicy")
    assert [rule["from"] for rule in policy["spec"]["ingress"]] == [[{"podSelector": {"matchLabels": {"app": "rag-agent"}}}]]
    calls = (state / "kubectl.log").read_text()
    assert f"apply -f {state}/team/gateway.yaml" in calls
    for name in ("splunk-mcp-token", "agent-secret"):
        assert (state / "team" / name).read_text() not in calls + proc.stdout
    rendered = (state / "render" / "splunk.yaml").read_text()
    assert "@" not in "".join(line for line in rendered.splitlines() if not line.lstrip().startswith("#"))


# ------------------------------------------------------------------ z/OS dataset reads (ADR-0012)
ZOS_TARGET = "LANEZOS.NOTES(OPSNOTE)"
ZOS_DENIED = "LANEZOS.NOTES(HIDDEN)"
ZOS_TAG = "ab" * 32


def _zos_notice(target, outcome, code=None, body=""):
    """The agent's own first line for an observation (the real ZosObservation, not a copy of its wording)."""
    from rosetta.agent.live_state import ZosObservation

    return ZosObservation(target=target, outcome=outcome, code=code, acquired_at="2026-11-28T10:00:00Z",
                          body=body, byte_count=len(body.encode())).notice()


def _zos_turn(**over):
    turn = {"status": 200, "done": True, "finish_reason": "stop", "first_line": _zos_notice(ZOS_TARGET, "complete",
            body="x" * 149), "marker_in_content": True, "fixture_seen": [], "content_chars": 300, "citations": 1,
            "zos_observation": {"target": ZOS_TARGET, "acquired_at": "2026-11-28T10:00:00Z", "observed_at": None,
                                "outcome": "complete", "code": None, "truncated": False, "bytes": 149},
            "feedback_suppressed": True, "pipe_secret": "file"}
    return {**turn, **over}


def _zos_obs(**over):
    return {**_zos_turn()["zos_observation"], **over}


def test_lane_marker_is_the_agents_citation_marker():
    from rosetta.agent.live_state import ZOS_OBSERVATION_MARKER

    assert checks.ZOS_MARKER == ZOS_OBSERVATION_MARKER
    assert (DIR / "zos_chat.py").read_text().count(repr(checks.ZOS_MARKER)) == 1


def test_an_allowlisted_read_is_complete_cited_and_carries_the_fixtures_bytes():
    assert checks.check_zos_read(_zos_turn(), ZOS_TARGET, 149).ok
    for bad in ({"status": 502}, {"done": False}, {"finish_reason": None}, {"citations": 0},
                {"feedback_suppressed": None},  # the turn would reach the feedback store
                {"first_line": ""}, {"first_line": _zos_notice(ZOS_DENIED, "complete", body="x")},
                {"first_line": _zos_notice(ZOS_TARGET, "truncated", "byte_cap", body="x")},
                {"zos_observation": None}, {"zos_observation": _zos_obs(outcome="truncated", truncated=True)},
                {"zos_observation": _zos_obs(bytes=0)}, {"zos_observation": _zos_obs(bytes=148)},
                {"zos_observation": _zos_obs(target=ZOS_DENIED)}, {"zos_observation": _zos_obs(acquired_at=None)},
                {"zos_observation": _zos_obs(code="byte_cap")},
                # The turn must have carried the Pipe's secret from the pod's mount
                {"pipe_secret": "none"}, {"pipe_secret": "wrong"}, {"pipe_secret": None},
                {"error": "pipe_secret_unreadable"}):
        assert not checks.check_zos_read(_zos_turn(**bad), ZOS_TARGET, 149).ok, bad
    verdict = checks.check_zos_read(_zos_turn(), ZOS_TARGET, 149)
    assert verdict.name == "zos-read-complete" and "first_line" not in verdict.detail


def _denied(**over):
    turn = _zos_turn(first_line=_zos_notice(ZOS_DENIED, "denied", "denied"), marker_in_content=False,
                     zos_observation=_zos_obs(target=ZOS_DENIED, outcome="denied", code="denied", bytes=0))
    return {**turn, **over}


def test_a_target_off_the_allowlist_is_denied_with_no_content_and_says_so():
    assert checks.check_zos_denied(_denied(), ZOS_DENIED).ok
    for bad in ({"marker_in_content": True},  # an observation citation on a denied read
                {"fixture_seen": ["MARKER ZOSLANE9X1"]},  # the member's text reached the answer
                {"zos_observation": _zos_obs(target=ZOS_DENIED, outcome="complete", bytes=40)},
                {"zos_observation": _zos_obs(target=ZOS_DENIED, outcome="denied", code="denied", bytes=3)},
                {"zos_observation": _zos_obs(target=ZOS_DENIED, outcome="unavailable", code="unauthorized", bytes=0)},
                {"first_line": _zos_notice(ZOS_DENIED, "unavailable", "unauthorized")},
                {"first_line": _zos_notice(ZOS_DENIED, "not_found", "not_found")},
                {"first_line": ""}, {"feedback_suppressed": None}, {"status": 500}, {"done": False},
                {"citations": 0}, {"pipe_secret": "none"}):
        assert not checks.check_zos_denied(_denied(**bad), ZOS_DENIED).ok, bad


def test_a_live_turn_is_expected_to_be_suppressed_only_while_the_agent_keeps_none():
    key = "FEEDBACK_LIVE_AND_FAILED_ENABLED"
    for env, kept in (([{"name": key, "value": "true"}], True), ([{"name": key, "value": "false"}], False), ([], False)):
        assert checks.keeps_live_turns(env) is kept
        for suppressed in (True, None):
            fits = suppressed is (None if kept else True)
            assert checks.check_zos_read(_zos_turn(feedback_suppressed=suppressed), ZOS_TARGET, 149, kept=kept).ok is fits
            assert checks.check_zos_denied(_denied(feedback_suppressed=suppressed), ZOS_DENIED, kept=kept).ok is fits


def _ordinary(**over):
    turn = _zos_turn(first_line="", marker_in_content=False, zos_observation=None, feedback_suppressed=None)
    return {**turn, **over}


def test_the_next_ordinary_request_is_a_plain_cited_manuals_answer():
    assert checks.check_zos_ordinary(_ordinary()).ok
    for bad in ({"zos_observation": _zos_obs()}, {"feedback_suppressed": True}, {"marker_in_content": True},
                {"first_line": _zos_notice(ZOS_DENIED, "denied", "denied")}, {"status": 503}, {"done": False},
                {"citations": 0}, {"content_chars": 0}, {"finish_reason": None}, {"pipe_secret": "none"}):
        assert not checks.check_zos_ordinary(_ordinary(**bad)).ok, bad


def _bypass(secret, **over):
    return _ordinary(**{"pipe_secret": secret, **over})


def test_the_read_question_without_the_pipes_secret_is_answered_as_with_reads_off():
    for secret, name in (("none", "zos-bypass-no-secret"), ("wrong", "zos-bypass-wrong-secret")):
        verdict = checks.check_zos_bypass(_bypass(secret), secret)
        assert verdict.ok and verdict.name == name, verdict.detail
        for bad in ({"zos_observation": _zos_obs()},  # the agent read without the secret
                    {"zos_observation": _zos_obs(target=ZOS_TARGET, outcome="denied", code="denied", bytes=0)},
                    {"first_line": _zos_notice(ZOS_TARGET, "complete", body="x")},
                    {"first_line": _zos_notice(ZOS_TARGET, "unavailable", "unauthorized")},
                    {"feedback_suppressed": True},  # reveals reads are possible
                    {"feedback_suppressed": False},
                    {"marker_in_content": True}, {"marker_in_content": None},
                    {"fixture_seen": ["CHECKPOINT MARKER ZOSLANE7Q3"]},  # the member's text reached the answer
                    {"status": 401}, {"status": 403}, {"status": None}, {"done": False}, {"finish_reason": None},
                    {"citations": 0}, {"content_chars": 0}, {"error": "URLError"},
                    # the client did not send what this turn claims (the real secret or the other mode)
                    {"pipe_secret": "file"}, {"pipe_secret": "wrong" if secret == "none" else "none"},
                    {"pipe_secret": None}):
            assert not checks.check_zos_bypass(_bypass(secret, **bad), secret).ok, (secret, bad)
    assert not checks.check_zos_bypass(_bypass("file"), "file").ok  # only the two bypass modes
    verdict = checks.check_zos_bypass(_bypass("none"), "none")
    assert "first_line" not in verdict.detail and verdict.detail["pipe_secret"] == "none"


def _refused_line(**over):
    record = {"request_id": "r1", "action": "tool_permission", "outcome": "refused", "source": "zos",
              "reason": "not_in_group", "audit_tag": ZOS_TAG}
    return json.dumps({**record, **over})


def test_a_user_outside_the_groups_gets_the_documentation_answer_for_that_reason_alone():
    """The turn sends the right secret, so only the agent's own line tells a refused group from a statement
    that was not proven (no_groups): the second would pass for any user."""
    groups = ["docs-readers"]
    turn = _bypass("file", groups=groups)
    log = "\n".join(["not json", _refused_line(), _refused_line(audit_tag="cd" * 32, reason="no_groups")])
    assert checks.check_zos_outside_groups(turn, groups, log, ZOS_TAG).ok
    for bad in ({"zos_observation": _zos_obs()}, {"fixture_seen": ["CHECKPOINT MARKER ZOSLANE7Q3"]},
                {"feedback_suppressed": True}, {"content_chars": 0}, {"pipe_secret": "none"},
                {"groups": ["internal-team"]}, {"groups": None}):
        assert not checks.check_zos_outside_groups({**turn, **bad}, groups, log, ZOS_TAG).ok, bad
    for lines in ("", _refused_line(reason="no_groups"), f"{log}\n{_refused_line(reason='no_groups')}"):
        assert not checks.check_zos_outside_groups(turn, groups, lines, ZOS_TAG).ok, lines


def _audit_line(**over):
    record = {"ts": "t", "level": "INFO", "logger": "agent", "request_id": "r1", "action": "live_fetch",
              "route": "hybrid", "tools": ["dataset_read"], "targets": [ZOS_TARGET], "bytes": 278, "degraded": None,
              "audit_tag": ZOS_TAG}
    return json.dumps({**record, **over})


def _audit_log(*extra):
    return "\n".join(["not json", _audit_line(),
                      _audit_line(tools=[], targets=[ZOS_DENIED], bytes=0, degraded="denied"), *extra])


def test_the_agents_audit_lines_name_both_reads_with_their_bytes_and_nothing_else():
    # The audit counts the bridge's framed reply (278 for a 149-byte member), never less than the member.
    assert checks.check_zos_audit(_audit_log(), ZOS_TAG, ZOS_TARGET, ZOS_DENIED, 149).ok
    assert checks.check_zos_audit(_audit_log(), ZOS_TAG, ZOS_TARGET, ZOS_DENIED, 278).ok
    assert not checks.check_zos_audit(_audit_log(), ZOS_TAG, ZOS_TARGET, ZOS_DENIED, 279).ok
    other_run = _audit_line(audit_tag="cd" * 32, bytes=7)
    assert checks.check_zos_audit(_audit_log(other_run), ZOS_TAG, ZOS_TARGET, ZOS_DENIED, 149).ok
    for log in (_audit_log(_audit_line()),  # a third read in this run (the ordinary request read z/OS)
                "\n".join([_audit_line(bytes=12), _audit_line(tools=[], targets=[ZOS_DENIED], bytes=0,
                                                              degraded="denied")]),
                "\n".join([_audit_line(), _audit_line(tools=["dataset_read"], targets=[ZOS_DENIED], bytes=40,
                                                       degraded=None)]),
                _audit_line(), ""):
        assert not checks.check_zos_audit(log, ZOS_TAG, ZOS_TARGET, ZOS_DENIED, 149).ok


def test_the_bridge_answers_the_agents_bearer_only():
    good = {"healthz": 200, "no-bearer": 401, "wrong-bearer": 401, "agent-bearer": 200}
    assert checks.check_zos_bridge_auth(good).ok
    for bad in ({"no-bearer": 200}, {"wrong-bearer": 200}, {"agent-bearer": 401}, {"no-bearer": 0},
                {"healthz": 0}):
        assert not checks.check_zos_bridge_auth({**good, **bad}).ok, bad
    assert not checks.check_zos_bridge_auth({}).ok


def _bridge(**over):
    spec = {"metadata": {"name": "rag-mcp-ftp", "labels": {"app": "rag-mcp-ftp"}},
            "spec": {"template": {"metadata": {"labels": {"app": "rag-mcp-ftp"}}, "spec": {
                "containers": [{"name": "bridge", "image": "r/agent:1",
                                "command": ["python3", "-m", "rosetta.mcp", "--transport", "http"],
                                "env": [{"name": "MCP_FTP_HOST", "value": "zos.lane.invalid"}],
                                "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}]}],
                "volumes": [{"name": "tmp", "emptyDir": {}}]}}}}
    for path, value in over.items():
        node = spec
        keys = path.split(".")
        for key in keys[:-1]:
            node = node[int(key)] if key.isdigit() else node[key]
        node[keys[-1]] = value
    return spec


def _mocked():
    live = _bridge()
    pod = live["spec"]["template"]["spec"]
    pod["containers"][0]["args"] = ["--mock", checks.ZOS_MOCK_DIR]
    pod["containers"][0]["volumeMounts"].append({"name": "zos-mock", "mountPath": checks.ZOS_MOCK_DIR,
                                                 "readOnly": True})
    pod["volumes"].append({"name": "zos-mock", "configMap": {"name": "zos-mock-fixtures"}})
    return live


def test_the_running_bridge_is_the_charts_with_only_the_lanes_mock_args_and_fixtures():
    assert checks.check_zos_bridge_mock(_mocked(), _bridge(), True).ok
    assert not checks.check_zos_bridge_mock(_mocked(), _bridge(), False).ok
    assert not checks.check_zos_bridge_mock(_bridge(), _bridge(), True).ok  # live mode: no fixture tree
    for path, value in (("spec.template.spec.containers.0.command", ["python3", "-m", "other"]),
                        ("spec.template.spec.containers.0.env", [])):
        live = _mocked()
        node = live["spec"]["template"]["spec"]["containers"][0]
        node[path.rsplit(".", 1)[1]] = value
        assert not checks.check_zos_bridge_mock(live, _bridge(), True).ok, path
    relabeled = _mocked()
    relabeled["spec"]["template"]["metadata"]["labels"] = {"app": "rag-mcp-ftp-lane"}  # not the chart's policy
    assert not checks.check_zos_bridge_mock(relabeled, _bridge(), True).ok
    extra = _mocked()
    extra["spec"]["template"]["spec"]["volumes"].append({"name": "more", "emptyDir": {}})
    assert not checks.check_zos_bridge_mock(extra, _bridge(), True).ok


def test_the_agent_carries_the_charts_zowe_entries_and_reached_the_bridge_at_start():
    rendered = [{"name": "QDRANT_URL", "value": "http://q:6333"}, {"name": "ZOWE_MCP_ENABLED", "value": "true"},
                {"name": "ZOWE_MCP_BASE_URL", "value": "http://rag-mcp-ftp:8081"},
                {"name": "ZOWE_MCP_AUTH_TOKEN", "valueFrom": {"secretKeyRef": {"name": "rag-zos-bridge",
                                                                              "key": "bridge-token"}}},
                {"name": "ZOWE_MCP_PIPE_SECRET", "valueFrom": {"secretKeyRef": {"name": "rag-zos-pipe",
                                                                               "key": "pipe-secret"}}},
                *({"name": name, "valueFrom": {"secretKeyRef": {"name": "rag-group-statement", "key": key}}}
                  for name, key in (("GROUP_STATEMENT_KEY", "statement-key"),
                                    ("PREVIOUS_GROUP_STATEMENT_KEY", "statement-key-previous"))),
                {"name": "ZOS_TOOL_GROUPS", "value": "internal-team,owui-admins"},
                {"name": "ZOWE_MCP_DRY_RUN", "value": "false"}]
    live = [{"name": "QDRANT_URL", "value": "http://other:6333"}, *rendered[1:]]
    assert checks.check_zos_agent_env(live, rendered, 0).ok
    # A render without the Pipe's secret, or without the groups that may read, is not the chart's reads-on agent
    for name in ("ZOWE_MCP_PIPE_SECRET", "ZOS_TOOL_GROUPS"):
        without = [e for e in rendered if e["name"] != name]
        assert not checks.check_zos_agent_env(without, without, 0).ok, name
    assert not checks.check_zos_agent_env([e for e in live if e["name"] != "ZOWE_MCP_PIPE_SECRET"], rendered, 0).ok
    assert not checks.check_zos_agent_env(live, rendered, 1).ok  # zowe_mcp_unreachable at start-up
    assert not checks.check_zos_agent_env(live[:-1], rendered, 0).ok
    dry = [*live[:-1], {"name": "ZOWE_MCP_DRY_RUN", "value": "true"}]
    assert not checks.check_zos_agent_env(dry, rendered, 0).ok
    assert not checks.check_zos_agent_env([], [], 0).ok


def test_every_zos_network_probe_must_meet_its_expectation():
    assert checks.check_zos_network({"client->bridge-service:blocked": 0, "agent->bridge:reachable": 0}).ok
    assert not checks.check_zos_network({"client->bridge-service:blocked": 1}).ok
    assert not checks.check_zos_network({}).ok


def _kind_zos(text=None):
    text = text or (DIR / "kind-zos.yaml").read_text()
    for name, value in {"@APP_NS@": "rag-kind-x", "@NODE_IP@": "172.18.0.2", "@AGENT_IMAGE@": "r/agent:1",
                        "@CLIENT_UID@": "1000712347"}.items():
        text = text.replace(name, value)
    return [d for d in yaml.safe_load_all(text) if d]


def test_the_kind_zos_stand_ins_render_every_placeholder_and_are_restricted():
    text = (DIR / "kind-zos.yaml").read_text()
    script = (DIR / "acceptance.sh").read_text()
    body = script[script.index("zos_read() {"):]
    body = body[:body.index("\n}\n")]
    used = {p for line in text.splitlines() if not line.lstrip().startswith("#") for p in re.findall(r"@[A-Z_]+@", line)}
    assert sorted(used) == sorted(set(re.findall(r's#(@[A-Z_]+@)#', body)))
    docs = _kind_zos()
    kinds = sorted(f"{d['kind']}/{d['metadata']['name']}" for d in docs)
    assert kinds == ["ConfigMap/zos-mock-fixtures", "NetworkPolicy/kind-kubelet-probes-decompiler",
                     "NetworkPolicy/kind-kubelet-probes-mcp-ftp", "Pod/zos-read-client"]
    pod = next(d for d in docs if d["kind"] == "Pod")
    verdict = checks.check_pod_security(pod)
    assert verdict.ok, verdict.detail
    # The Docs-path caller is outside the agent and the bridge: the agent admits it, the bridge must not.
    assert pod["metadata"]["labels"]["app"] not in ("rag-agent", "rag-mcp-ftp")
    # It holds the Pipe's two secrets and its statement key as Open WebUI does, each its own Secret's
    # one key: the z/OS read's (rag-zos-pipe), tool research's own (rag-tools-pipe) and the group
    # statement's (rag-group-statement), read-only files at acceptance.py's ZOS_PIPE_SECRET_FILE,
    # TOOLS_PIPE_SECRET_FILE and STATEMENT_KEY_FILE, readable by the pod's group 0 only (no fsGroup,
    # not optional).
    volumes, mounts = pod["spec"]["volumes"], pod["spec"]["containers"][0]["volumeMounts"]
    assert volumes == [
        {"name": name, "secret": {"secretName": secret, "defaultMode": 0o440,
                                  "items": [{"key": key, "path": key}]}}
        for name, secret, key in (("zos-pipe", "rag-zos-pipe", "pipe-secret"),
                                  ("tools-pipe", "rag-tools-pipe", "pipe-secret"),
                                  ("group-statement", "rag-group-statement", "statement-key"))]
    assert [(m["name"], m["readOnly"]) for m in mounts] == [("zos-pipe", True), ("tools-pipe", True),
                                                            ("group-statement", True)]
    acceptance_py = (DIR / "acceptance.py").read_text()
    assert f'ZOS_PIPE_SECRET_FILE = "{mounts[0]["mountPath"]}/pipe-secret"' in acceptance_py
    assert f'TOOLS_PIPE_SECRET_FILE = "{mounts[1]["mountPath"]}/pipe-secret"' in acceptance_py
    assert f'STATEMENT_KEY_FILE = "{mounts[2]["mountPath"]}/statement-key"' in acceptance_py
    assert len({m["mountPath"] for m in mounts}) == 3
    # Every turn straight to the agent states groups, z/OS chats and stream probes alike.
    assert acceptance_py.count('"statement_file": STATEMENT_KEY_FILE') == 2
    # A tool-research turn straight to the agent sends tool research's secret, every z/OS chat the read's.
    assert acceptance_py.count('"secret_file": TOOLS_PIPE_SECRET_FILE') == 1
    assert acceptance_py.count('"secret_file": ZOS_PIPE_SECRET_FILE') == 1
    probe_turn = acceptance_py[acceptance_py.index("    def stream_probe("):]
    assert '"secret_file": TOOLS_PIPE_SECRET_FILE' in probe_turn[:probe_turn.index("\n    def ", 1)]
    assert pod["spec"]["securityContext"]["runAsGroup"] == 0 and "fsGroup" not in pod["spec"]["securityContext"]
    probes = [d["spec"] for d in docs if d["kind"] == "NetworkPolicy"]
    assert probes == [{"podSelector": {"matchLabels": {"app": app}}, "policyTypes": ["Ingress"],
                       "ingress": [{"from": [{"ipBlock": {"cidr": "172.18.0.2/32"}}], "ports": [{"protocol": "TCP", "port": port}]}]}
                      for app, port in (("rag-mcp-ftp", 8081), ("rag-decompiler", 8080))]


def test_the_lane_fixture_through_the_real_bridge_and_agent_reads_whole_and_denies_the_other_member(tmp_path):
    """Expected values come from the real bridge and agent: the allowlisted member is framed whole,
    the other member is refused before any read."""
    from rosetta.agent import live_state
    from rosetta.mcp import bridge, server
    from rosetta.mcp.mock import mock_session_factory

    fixtures = next(d for d in _kind_zos() if d["kind"] == "ConfigMap")["data"]
    script = (DIR / "acceptance.sh").read_text()
    items = json.loads(re.search(r"^ZOS_FIXTURES='(.*)'$", script, re.MULTILINE).group(1))
    assert sorted(items) == sorted(fixtures)
    for key, path in items.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(fixtures[key], encoding="utf-8")
    allow = json.loads(re.search(r"^ZOS_ALLOWLIST='(.*)'$", script, re.MULTILINE).group(1))
    assert allow == [ZOS_TARGET]
    config = bridge.FTPConfig(host="zos.lane.invalid", user="u", password="p", transport_mode="plain",
                              plain_ftp_accepted=True, dataset_allowlist=bridge.parse_dataset_allowlist(allow),
                              enabled_tools=bridge.parse_enabled_tools("dataset_read"))
    connect = mock_session_factory(tmp_path)
    read = server._run_tool("dataset_read", {"dataset": ZOS_TARGET}, config, connect)
    assert read["isError"] is False
    result = live_state.LiveResult(route="live", texts=(read["content"][0]["text"],), tools_used=("dataset_read",),
                                   targets=(ZOS_TARGET,), acquired_at="t")
    observation = live_state.ZosObservation.of(live_state.dataset_request({"dataset": ZOS_TARGET}), result)
    assert observation.outcome == "complete"
    assert observation.byte_count == len(fixtures[checks.zos_fixture_key(items, ZOS_TARGET)].encode())
    denied = server._run_tool("dataset_read", {"dataset": ZOS_DENIED}, config, connect)
    assert denied["isError"] is True and denied["content"][0]["text"].startswith("denied:")
    assert (tmp_path / items[checks.zos_fixture_key(items, ZOS_DENIED)]).is_file()  # the deny is the allowlist
    # Both questions name their target the way the agent's Docs grammar takes it.
    acceptance_py = (DIR / "acceptance.py").read_text()
    for target in (ZOS_TARGET, ZOS_DENIED):
        assert live_state._docs_target(f"Explain the IEA500I operator message and compare it with {target}.") == (
            target, None)
    assert f'ZOS_TARGET = "{ZOS_TARGET}"' in acceptance_py and f'ZOS_DENIED = "{ZOS_DENIED}"' in acceptance_py


def test_zos_read_reaches_its_phase_with_the_charts_objects_and_the_lane_patches(tmp_path):
    """The applied bridge objects are the chart's render without mock mode or secret values;
    mock mode comes only from the lane's patch; the agent patch has only the read's entries: the bridge's,
    the groups that may read and the statement key."""
    stub = tmp_path / "kubectl"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    # The chart refuses reads unless its docs Pipe carries the z/OS audit tag: drive the
    # phase with a chart copy whose Pipe has the marker; the shipped chart is covered in the next test.
    repo = tmp_path / "repo"
    shutil.copytree(ROOT / "charts" / "rosetta", repo / "charts" / "rosetta")
    pipe = repo / "charts" / "rosetta" / "files" / "openwebui" / "docs_pipe.py"
    if '"RAG_ZOS_AUDIT_TAG"' not in pipe.read_text(encoding="utf-8"):
        pipe.write_text('class Pipe:\n    pass\n\nZOS_AUDIT_ENV = "RAG_ZOS_AUDIT_TAG"\n', encoding="utf-8")
    image = "kind-registry:5000/rosetta-agent:0123456789abcdef0123456789abcdef01234567"
    script = f"""set -eu
HERE={DIR}; REPO={repo}; STATE={tmp_path}/state; APP_NS=rag-kind-x; POD_CIDR=10.244.0.0/16
OWUI_HOST=owui.localhost DEX_HOST=dex.localhost OWUI_PORT=8443 DEX_PORT=5556
OWUI_URL=https://owui.localhost:8443 DEX_ISSUER=https://dex.localhost:5556/dex
OWUI_IMAGE=example.invalid/owui:v1 NGINX_IMAGE=example.invalid/nginx:v1 HELM=helm PY={sys.executable} KUBECTL={stub}
say() {{ echo "==> $*"; }}; die() {{ echo "ERROR: $*" >&2; exit 1; }}
. "$HERE/lib.sh"
eval "$(sed -n '/^ZOS_[A-Z_]*=/p; /^zos_[a-z_]*() {{/,/^}}$/p; /^render_zos() {{/,/^}}$/p; /^check_zos_render() {{/,/^}}$/p; /^group_statement_secret() {{/,/^}}$/p' "$HERE/acceptance.sh")"
prepare_state() {{ mkdir -p "$STATE/logs" "$STATE/render"; }}
k() {{
    echo "$*" >> "$STATE/k.log"
    case "$*" in
        *'containers[0].image'*) echo {image} ;;
        *' patch '*) echo "PATCH $*" >> "$STATE/patches.log"
                     for a in "$@"; do case "$a" in deploy/*) d=${{a#deploy/}} ;; esac; last=$a; done
                     cp "$last" "$STATE/patched-$d.json" ;;
        *'apply -f -'*) cat >> "$STATE/applied-secrets.yaml" ;;
    esac
    return 0
}}
kind_net() {{ echo "172.18.0.1 172.18.0.2"; }}
phase() {{ echo "PHASE $1"; }}
prepare_state; zos_read
"""
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False, cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "zos render: 4 objects" in proc.stdout
    assert proc.stdout.rstrip().endswith("PHASE zos-read")
    state = tmp_path / "state"
    bridge_objs = [d for d in yaml.safe_load_all((state / "render-zos" / "bridge.yaml").read_text()) if d]
    assert sorted(f"{d['kind']}/{d['metadata']['name']}" for d in bridge_objs) == [
        "Deployment/rag-mcp-ftp", "NetworkPolicy/rag-mcp-ftp", "Service/rag-mcp-ftp"]
    text = (state / "render-zos" / "bridge.yaml").read_text()
    assert "--mock" not in text and "MCP_MOCK_DIR" not in text
    for name in ("bridge-token", "ftp-password", "audit-key", "pipe-secret", "tools-pipe-secret"):
        value = (state / "zos" / name).read_text()
        assert len(value) >= 32 and value not in text and value not in proc.stdout + proc.stderr
        assert re.fullmatch(r"[A-Za-z0-9_-]{32,}", value), name  # the bridge bearer's and the Pipe secrets' shape
    assert (state / "zos" / "pipe-secret").read_text() != (state / "zos" / "tools-pipe-secret").read_text()
    # The Pipe's two Secrets (each key pipe-secret, from its own file) and the group statement's exist
    # before the client pod that mounts them is applied.
    calls = (state / "k.log").read_text().splitlines()
    pipe = [i for i, c in enumerate(calls) if c.startswith(f"-n rag-kind-x create secret generic rag-zos-pipe "
                                                           f"--from-file={state}/zos/pipe-secret ")]
    tools_pipe = [i for i, c in enumerate(calls) if c.startswith(
        f"-n rag-kind-x create secret generic rag-tools-pipe --from-file=pipe-secret={state}/zos/tools-pipe-secret ")]
    kind_apply = [i for i, c in enumerate(calls) if c == f"apply -f {state}/render/zos.yaml"]
    assert len(pipe) == 1 and len(kind_apply) == 1 and pipe[0] < kind_apply[0], calls
    assert len(tools_pipe) == 1 and tools_pipe[0] < kind_apply[0], calls
    statement = [i for i, c in enumerate(calls) if c.startswith(
        f"-n rag-kind-x create secret generic rag-group-statement --from-file=statement-key={state}/group-statement-key ")]
    assert len(statement) == 1 and statement[0] < kind_apply[0], calls
    key = (state / "group-statement-key").read_text()
    assert re.fullmatch(r"[A-Za-z0-9_-]{32,}", key) and key not in text + proc.stdout + proc.stderr
    assert (state / "group-statement-key").stat().st_mode & 0o077 == 0
    assert not any(c.startswith("-n rag-kind-x create secret") for c in calls[kind_apply[0]:])
    mock = json.loads((state / "patched-rag-mcp-ftp.json").read_text())
    (container,) = mock["spec"]["template"]["spec"]["containers"]
    assert container["name"] == "bridge" and container["args"] == ["--mock", checks.ZOS_MOCK_DIR]
    agent = json.loads((state / "patched-rag-agent.json").read_text())
    (container,) = agent["spec"]["template"]["spec"]["containers"]
    assert container["name"] == "agent"
    assert sorted(e["name"] for e in container["env"]) == sorted(checks.ZOS_AGENT_ENV)
    (pipe_env,) = [e for e in container["env"] if e["name"] == "ZOWE_MCP_PIPE_SECRET"]
    assert pipe_env["valueFrom"]["secretKeyRef"]["name"] == "rag-zos-pipe"
    assert pipe_env["valueFrom"]["secretKeyRef"]["key"] == "pipe-secret" and "value" not in pipe_env
    # Who may read: the groups the lane names (one sign-in role is outside) and the key that proves them.
    named = {e["name"]: e for e in container["env"]}
    assert named["ZOS_TOOL_GROUPS"]["value"] == "internal-team,owui-admins"
    assert named["GROUP_STATEMENT_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "rag-group-statement",
                                                                         "key": "statement-key"}
    rendered = json.loads((state / "render-zos" / "agent-env.json").read_text())
    assert container["env"] == rendered
    assert "--patch-file" in (state / "patches.log").read_text()
    rendered_kind = (state / "render" / "zos.yaml").read_text()
    assert "@" not in "".join(line for line in rendered_kind.splitlines() if not line.lstrip().startswith("#"))
    from rosetta.mcp import bridge, server
    from rosetta.mcp.mock import mock_session_factory

    # After it, zos-c: the image that the load of the bundle put beside the agent's, and a member that the bridge reads.
    for name in ("scripts", "tests"):
        (repo / name).symlink_to(ROOT / name)
    proc = subprocess.run(["sh", "-c", script.replace("prepare_state; zos_read", "prepare_state; zos_c")], capture_output=True,
                          text=True, check=False, cwd=tmp_path)
    assert proc.returncode == 0 and proc.stdout.rstrip().endswith("PHASE zos-c"), proc.stderr
    applied = {(d["kind"], d["metadata"]["name"]): d for d in yaml.safe_load_all((state / "zos-c" / "chart.yaml").read_text()) if d}
    pod = applied["Deployment", "rag-decompiler"]["spec"]["template"]["spec"]
    assert pod["containers"][0]["image"] == f"kind-registry:5000/rosetta-decompiler:{decompiler_image.tag(ROOT)}"
    env = {e["name"]: e.get("value") for e in applied["Deployment", "rag-mcp-ftp"]["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["MCP_PROGRAM_READER"] == "true" and env["MCP_LIBRARY_ALLOWLIST"] == "LANEZOS.LOAD"
    volume = json.loads((state / "patched-rag-mcp-ftp.json").read_text())["spec"]["template"]["spec"]["volumes"][0]
    assert volume["name"] == mock["spec"]["template"]["spec"]["volumes"][0]["name"]
    for item in volume["configMap"]["items"]:
        (tmp_path / item["path"]).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(state / "zos-c" / item["key"], tmp_path / item["path"])
    config = bridge.FTPConfig(host="h", user="u", password="p", transport_mode="plain", plain_ftp_accepted=True, program_reader=True,
                              library_allowlist=bridge.parse_library_allowlist(["LANEZOS.LOAD"]))
    read = server._run_tool("zos_program_text", {"library": "LANEZOS.LOAD", "member": "LANEC", "show": "overview"}, config,
                            mock_session_factory(tmp_path))
    assert "LANEC: a load module of 16 bytes in 1 sections" in read["content"][0]["text"], read


def test_only_the_statement_with_a_check_that_ran_passes_as_c():
    said = "C of X, made by a decompiler\nChecked against the machine code: no difference\n return *(int *)*param_1 + 3;"
    assert checks.check_zos_c(said).ok
    for part in ("made by a decompiler", "+ 3;", "Checked against the machine code: no difference"):
        assert not checks.check_zos_c(said.replace(part, "")).ok, part


def test_zos_chat_sends_the_mounted_pipe_secret_as_the_pipe_does_and_never_prints_it(tmp_path):
    """file mode sends the mount's stripped value as x-zos-pipe-secret, wrong mode another value,
    none no header; an unreadable or blank file sends nothing. No value reaches argv or output. With the
    mounted statement key it states the user's groups as the agent's own check takes them."""
    import http.server
    import threading

    from rosetta.agent.user_groups import GroupStatements

    seen: list[dict] = []
    bodies: list[bytes] = []

    class Agent(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            bodies.append(self.rfile.read(int(self.headers["content-length"])))
            question = json.loads(bodies[-1])["messages"][-1]["content"]
            seen.append({k.lower(): v for k, v in self.headers.items()})
            chunks = [{"choices": [{"delta": {"content": "manuals answer"}}]},
                      {"choices": [{"delta": {}, "finish_reason": "stop", "citations": [{"n": 1}]}]}]
            if question == "fails":  # the turn fails after its headers: status 200, one error frame
                chunks = [{"error": {"code": "deadline_exceeded", "message": "request deadline exceeded"},
                           "verification_state": "generation_incomplete"}]
            if question != "q":  # a keepalive comment and progress frames come before either
                steps = [{"choices": [], "progress": {"step": 1, "kind": "search", "state": state}}
                         for state in ("started", "done")]
                chunks = [*steps, *chunks]
            body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
            if question != "q":
                body = ": keepalive\n\n" + body
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Agent)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    value = "Ab_-" * 9 + "z9"
    (tmp_path / "pipe-secret").write_text(f"  {value}\n", encoding="ascii")
    (tmp_path / "blank").write_text(" \n", encoding="ascii")

    def chat(**extra):
        args = json.dumps({"question": "q", "tag": ZOS_TAG, "markers": [], "url": f"http://127.0.0.1:{server.server_port}",
                           **extra})
        assert value not in args
        before = len(seen)
        proc = subprocess.run([sys.executable, "-I", "-", args], input=(DIR / "zos_chat.py").read_bytes(),
                              capture_output=True, check=False, timeout=60)
        out = proc.stdout.decode() + proc.stderr.decode()
        assert proc.returncode == 0 and value not in out, out
        (line,) = [x for x in proc.stdout.decode().splitlines() if x.startswith("ZOS_CHAT ")]
        return json.loads(line.removeprefix("ZOS_CHAT ")), seen[before:]

    try:
        result, sent = chat(secret="file", secret_file=str(tmp_path / "pipe-secret"))
        assert len(sent) == 1 and sent[0]["x-zos-pipe-secret"] == value and sent[0]["x-zos-audit-tag"] == ZOS_TAG
        assert result["pipe_secret"] == "file" and result["status"] == 200 and result["done"] is True
        assert "error" not in result and result["citations"] == 1
        verdict = checks.check_zos_bypass(result, "none")
        assert not verdict.ok and value not in json.dumps(verdict.detail)

        result, sent = chat(secret="wrong", secret_file=str(tmp_path / "pipe-secret"))
        wrong = sent[0]["x-zos-pipe-secret"]
        assert len(sent) == 1 and wrong != value and re.fullmatch(r"[A-Za-z0-9_-]{32,}", wrong)
        assert sent[0]["x-zos-audit-tag"] == ZOS_TAG and result["pipe_secret"] == "wrong"
        assert wrong not in json.dumps(result)
        assert checks.check_zos_bypass(result, "wrong").ok

        for extra in ({"secret": "none"}, {}):
            result, sent = chat(**extra)
            assert len(sent) == 1 and "x-zos-pipe-secret" not in sent[0] and sent[0]["x-zos-audit-tag"] == ZOS_TAG
            assert result["pipe_secret"] == "none" and checks.check_zos_bypass(result, "none").ok

        for extra in ({"secret": "file", "secret_file": str(tmp_path / "absent")},
                      {"secret": "file", "secret_file": str(tmp_path / "blank")}, {"secret": "file"},
                      {"secret": "other"}):
            result, sent = chat(**extra)
            assert sent == [] and result["status"] is None and result["error"] in (
                "pipe_secret_unreadable", "pipe_secret_mode"), extra
            for check in (lambda r: checks.check_zos_ordinary(r), lambda r: checks.check_zos_bypass(r, "none")):
                verdict = check(result)
                assert not verdict.ok and verdict.detail["error"] == result["error"]

        # Any key of the right shape would do; the pipe's stands in, so chat() checks it is not printed.
        result, sent = chat(groups=["docs-readers"], statement_file=str(tmp_path / "pipe-secret"))
        proven = GroupStatements(value).of([(name.encode(), text.encode()) for name, text in sent[0].items()],
                                           "/v1/chat", bodies[-1])
        assert (proven.names, proven.cause) == ({"docs-readers"}, None) and result["groups"] == ["docs-readers"]
        for unread in ("absent", "blank"):
            result, sent = chat(groups=["docs-readers"], statement_file=str(tmp_path / unread))
            assert sent == [] and result["error"] == "statement_key_unreadable" and result["groups"] is None

        plain, sent = chat()
        assert "x-rosetta-groups" not in sent[0] and plain["groups"] is None
        result, _ = chat(question="progress")
        assert result == plain and checks.check_zos_bypass(result, "none").ok
        result, _ = chat(question="fails")
        assert result["status"] == 200 and result["done"] is True and result["error"] == "deadline_exceeded"
        assert result["content_chars"] == 0 and result["finish_reason"] is None
        for check in (lambda r: checks.check_zos_ordinary(r), lambda r: checks.check_zos_bypass(r, "none")):
            verdict = check(result)
            assert not verdict.ok and verdict.detail["error"] == "deadline_exceeded"
    finally:
        server.shutdown()
        server.server_close()


# ------------------------------------------------------------------ stream-first turns, paced
probe = _load("stream_probe")
PLANNER = {**PACED, "paced_plan_ms": 2000.0, "paced_fault_marker": "ZQFAILSEARCH"}
LANE_QUESTION = "Explain the IEA500I operator message and compare it with LANEZOS.NOTES(OPSNOTE). ZQPACEDSTANDIN"
TAGS = ("1a" * 32, "2b" * 32, "3c" * 32)


def _mock_names(server) -> dict:
    return server.RequestHandlerClass._chat_completions.__globals__


def _stop(*servers) -> None:
    for server in servers:
        server.shutdown()
        server.server_close()


def test_the_lane_and_the_stand_in_use_the_agents_and_the_pipes_own_words():
    """The stand-in knows a planning call by the first sentence of each planning prompt and a
    search already made by the line the prompt lists it with; the probe knows the ledger by
    its header; the lane's tool list, stop reasons and entry are the product's."""
    import typing

    from rosetta import config
    from rosetta.agent import answer_research, answer_tools

    server, _url = _mock("words", {})
    names = _mock_names(server)
    _stop(server)
    tool, research = names["_TOOL_PLAN_PROMPT_PREFIX"], names["_RESEARCH_PLAN_PROMPT_PREFIX"]
    assert answer_tools.PLAN_SYSTEM_PROMPT.startswith(tool) and not answer_tools.PLAN_SYSTEM_PROMPT.startswith(research)
    assert answer_research.PLAN_SYSTEM_PROMPT.startswith(research)
    assert not answer_research.PLAN_SYSTEM_PROMPT.startswith(tool)
    for made in (answer_tools.ManualsSearch(after=0, outcome="complete", hits=2, new_hits=1),
                 answer_tools.ManualsSearch(after=1, outcome="unavailable")):
        assert made.ledger_line().startswith(names["_PLAN_SEARCH_MADE"])
    assert (probe.LEDGER_HEADER, probe.NOT_MADE_START) == (answer_tools.LEDGER_HEADER, answer_tools.NOT_MADE_START)
    # The lane lists every tool of the catalogue but one, named here: the operator path the lane
    # deploys through refuses splunk_search until ADR-0017 D6's precondition holds (the paced check
    # and an operation deadline above 300 s and below the route timeout, which the lane does not set).
    # Nor the GitLab tools: they need the GitLab gateway with the agent as its caller and E4's
    # approved roles, which the lane does not deploy. Nor the member listing: the lane's bridge
    # registers no library list, so it would deny every listing. Nor the data set list: the lane asks
    # for no pattern. Nor the search inside a data set: the lane reads one short member. Nor the z/OS UNIX
    # files: the lane's bridge keeps lists of data sets, which name no path. Nor the job
    # tools: the lane's bridge registers no JES prefix list, so it would deny every job.
    lane_cannot_list = ("splunk_search", "read_file", "read_job_log", "member_list", "job_status", "jes_spool_read", "splunk_explore",
                        "dataset_list", "dataset_lines", "search_code", "list_repository_tree", "list_pipelines", "list_pipeline_jobs",
                        "list_issues", "get_issue", "list_issue_notes", "list_commits", "list_merge_requests", "get_merge_request",
                        "get_merge_request_diffs", "list_projects", "uss_read", "uss_list")
    assert checks.TOOL_RESEARCH_TOOLS + lane_cannot_list == config.TOOL_RESEARCH_TOOL_NAMES
    assert set(checks.TOOL_STOP_REASONS) < set(typing.get_args(answer_tools.ToolStopReason.__value__))
    assert config.Settings.model_fields["tool_research_stage_budget_s"].default == checks.TOOL_STAGE_BUDGET_S


def _plan_call(url, messages, stream):
    took, data = _post(url, [{"role": m.role, "content": m.content} for m in messages], stream)
    return _content(data, stream), took


def _embed_status(url, text):
    import urllib.error
    import urllib.request

    request = urllib.request.Request(url + "/v1/embeddings", data=json.dumps({"input": [text]}).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


@pytest.mark.parametrize("stream", [False, True])
def test_slow_model_stand_in_plans_a_marked_turn_briefly_and_refuses_the_lanes_failing_question(stream):
    """The agent's own planning prompts for the lane's question. Marked: the stand-in waits its
    planning time, not the answer's, and its reply is one the agent's strict parser accepts:
    a manuals search first (a query the agent's screen lets through and that names no dataset),
    done once the prompt lists a search; research mode: done. A question with the second
    marker is refused by the embedder, any case. Unmarked, or with no marker set, a planning call gets the ordinary reply."""
    import urllib.request

    from rosetta.agent import answer_research, answer_tools, live_state
    from rosetta.config import Settings

    settings = Settings(_env_file=None)

    paced, url = _mock(f"plan{stream}", {"MOCK_PACED_MARKER": "ZQPACEDSTANDIN", "MOCK_PACED_TTFT_MS": "60000",
                                          "MOCK_PACED_STREAM_MS": "60000", "MOCK_PACED_PLAN_MS": "300",
                                          "MOCK_PACED_FAULT_MARKER": "ZQFAILSEARCH"})
    plain, plain_url = _mock(f"plan-off{stream}", {})
    token = "ZQFAILSEARCH"
    catalogue = checks.TOOL_RESEARCH_TOOLS

    def tool_prompt(question, searches=()):
        return answer_tools.build_plan_messages(searched=[question], catalogue=catalogue, observations=[],
                                                hits=[], searches=searches)

    def embed(text):
        return _embed_status(url, text)

    try:
        assert live_state._docs_target(LANE_QUESTION) == ("LANEZOS.NOTES(OPSNOTE)", None)
        reply, took = _plan_call(url, tool_prompt(LANE_QUESTION), stream)
        action = answer_tools.parse_action(reply)
        assert (action.kind, action.tool, set(action.args)) == ("tool", "manuals_search", {"query"})
        assert 0.3 <= took < 5, took
        query = action.args["query"]
        searched = {answer_research.normalize_query(LANE_QUESTION)}
        assert answer_research.screen_followup_query(query, searched, settings) is None
        assert live_state._docs_target(query) == (None, None) and token not in query and embed(query) == 200
        made = [answer_tools.ManualsSearch(after=1, outcome="complete", hits=3, new_hits=1)]
        assert answer_tools.parse_action(_plan_call(url, tool_prompt(LANE_QUESTION, made), stream)[0]).kind == "done"

        failing = f"{LANE_QUESTION} {token}"
        for asked in (LANE_QUESTION, failing, "Explain the IEA500I operator message. ZQPACEDSTANDIN"):
            assert answer_research.screen_query(asked) != "trap", "a trap question gets no planning call"
        assert embed(LANE_QUESTION) == 200 and embed(failing) == embed(failing.lower()) == 503

        research = answer_research.build_plan_messages(query=LANE_QUESTION, anchor=None, prior_followups=[],
                                                       hits=[], settings=settings)
        reply, took = _plan_call(url, research, stream)
        assert answer_research.parse_plan_reply(reply).kind == "done" and 0.3 <= took < 5

        unmarked = tool_prompt("Explain the IEA500I operator message.")
        ordinary, took = _plan_call(url, unmarked, stream)
        assert took < 0.3 and answer_tools.parse_action(ordinary).kind == "malformed"
        for prompt in (unmarked, tool_prompt(LANE_QUESTION), research):
            assert _plan_call(plain_url, prompt, stream)[0] == ordinary  # every other lane: as before
        health = json.loads(urllib.request.urlopen(url + "/healthz", timeout=5).read())
        assert (health["paced_plan_ms"], health["paced_fault_marker"]) == (300.0, "ZQFAILSEARCH")
    finally:
        _stop(paced, plain)


@pytest.mark.parametrize("env", [
    {"MOCK_PACED_PLAN_MS": "-1"}, {"MOCK_PACED_PLAN_MS": "nan"},
    {"MOCK_PACED_FAULT_MARKER": "ZQFAILSEARCH"},  # no marker to pace by
    {"MOCK_PACED_MARKER": "ZQPACEDSTANDIN", "MOCK_PACED_FAULT_MARKER": "short"},
    {"MOCK_PACED_MARKER": "ZQPACEDSTANDIN", "MOCK_PACED_FAULT_MARKER": "ZQPACEDSTANDINX"},
    {"MOCK_PACED_MARKER": "ZQPACEDSTANDIN", "MOCK_PACED_FAULT_MARKER": "ZQPACEDS"},
])
def test_slow_model_stand_in_refuses_a_bad_planning_setting(env):
    with pytest.raises(ValueError, match="MOCK_PACED_"):
        _mock("bad-plan", env)


def test_paced_planner_needs_a_measurable_planning_call_the_fault_marker_and_room_for_the_stage():
    assert checks.check_paced_planner(PLANNER, 270).ok
    for bad, deadline in (({**PLANNER, "paced_plan_ms": 0.0}, 270), ({**PLANNER, "paced_plan_ms": 900.0}, 270),
                          ({**PLANNER, "paced_plan_ms": 6000.0}, 299), ({**PLANNER, "paced_fault_marker": ""}, 270),
                          (PLANNER, 263), (PLANNER, 0), (PACED, 270)):
        assert not checks.check_paced_planner(bad, deadline).ok, (bad, deadline)


def _frame(**fields) -> bytes:
    return b"data: " + json.dumps(fields).encode()


def _stated(step, kind, state) -> bytes:
    return _frame(id="c1", object="chat.completion.chunk", created=1, model="m", choices=[],
                  progress={"step": step, "kind": kind, "state": state})


def _delta(text, **extra) -> bytes:
    return _frame(choices=[{"index": 0, "delta": {"content": text} if text else {}, "finish_reason": None, **extra}])


def test_probe_timeline_tells_the_ledger_from_the_first_model_token_and_keeps_no_text():
    """Lines as a client reads them: the agent's ledger is content but not a model token, so the
    comments after it still count as before the token; the timeline holds times, counts and
    closed words only."""
    lines = [
        (0.1, _stated(1, "search", "started")), (0.4, _stated(1, "search", "done")),
        (0.4, _stated(2, "answering", "started")),
        (0.5, _delta("Live reads for this answer:\n1. z/OS read of ZQ1.SECRET.DATA: complete\n\n")),
        (15.4, b": keepalive"), (30.4, b": keepalive"), (41.0, _delta("ZQANSWERCANARY one ")),
        (43.0, _delta("two\n")), (43.1, _delta("\n\n**Citations:**\n- SA22-0000-00 ZQCITECANARY, p. 3")),
        (43.2, _delta("", finish_reason="stop", citations=[{"n": 1}], hits=[{}, {}], request_id="ZQIDCANARY",
                      observations=[{"target": "ZQ1.SECRET.DATA", "outcome": "complete", "bytes": 9}],
                      tool_research={"stop_reason": "model_done", "steps": 2, "source_calls": 1, "searches": 1,
                                     "note": "ZQNOTECANARY"})),
        (43.2, b"data: [DONE]"),
    ]
    turn = probe.summarize(0.05, lines)
    assert turn["ledger"] is True and (turn["first_content_s"], turn["first_token_s"]) == (0.5, 41.0)
    assert (turn["keepalives_before_token"], turn["keepalives_after_token"]) == (2, 0)
    assert turn["max_gap_to_token_s"] == 15.0 and turn["max_gap_s"] == 15.0 and turn["end_s"] == 43.2
    assert turn["progress"] == [{"step": 1, "kind": "search", "state": "started", "at_s": 0.1},
                                {"step": 1, "kind": "search", "state": "done", "at_s": 0.4},
                                {"step": 2, "kind": "answering", "state": "started", "at_s": 0.4}]
    assert (turn["cited_lines"], turn["citations"], turn["hits"], turn["finish"], turn["done_frame"]) == (
        1, 1, 2, "stop", True)
    assert turn["tool_research"] == {"stop_reason": "model_done", "steps": 2, "source_calls": 1, "searches": 1}
    assert turn["observation_outcomes"] == ["complete"] and turn["observations"] == 1
    kept = json.dumps(turn)
    assert not re.search(r"ZQ|Live reads|SA22|IEA500I", kept), kept
    # An answer that read nothing can open with the line on requests that were not carried out alone.
    alone = _delta("Requests by the model that were not carried out: 1. Reasons: the model asked for a tool that is not offered (1).\n\n")
    refused = probe.summarize(0.05, [(at, alone if b"Live reads" in raw else raw) for at, raw in lines])
    assert refused["ledger"] is True and refused["first_token_s"] == 41.0
    # No ledger: the first content is the model's.
    plain = probe.summarize(0.05, [w for w in lines if b"Live reads" not in w[1]])
    assert plain["ledger"] is False and plain["first_token_s"] == 41.0
    # What the contract does not allow is counted, never copied.
    odd = probe.summarize(0.05, [
        (0.1, _frame(choices=[], progress={"step": 1, "kind": "search", "state": "started", "query": "ZQX"})),
        (0.2, _frame(choices=[], progress={"step": 1, "kind": "thinking", "state": "started"})),
        (0.3, b": ZQCOMMENT"), (0.4, b"event: ZQEVENT"), (0.5, b"data: {not json"),
        (0.6, _frame(error={"code": "upstream_error", "message": "retrieval failed"})),
        (0.7, _delta("ZQLATE")), (0.8, b"data: [DONE]"), (0.9, _delta("ZQAFTER")),
    ])
    assert (odd["stray_frames"], odd["other_comments"], odd["other_lines"], odd["unparsed"]) == (2, 1, 1, 1)
    assert (odd["error_frames"], odd["error_code"], odd["frames_after_error"], odd["after_done"]) == (
        1, "upstream_error", 1, 1)
    assert odd["error_message_sha256"] == checks._failure_sha256(checks.STREAM_FAILURE["message"])
    assert "ZQ" not in json.dumps(odd)
    secret = probe.summarize(0.05, [(0.1, _frame(error={"code": "ZQ1.SECRET.DATA", "message": 7}))])
    assert secret["error_code"] is None and secret["error_message_sha256"] is None


def _slow_agent(script):
    """A local HTTP server that answers POST /v1/chat with SCRIPT: (seconds to wait, bytes)."""
    import http.server
    import threading

    seen: list[tuple[dict, dict]] = []

    class Agent(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            seen.append(({k.lower(): v for k, v in self.headers.items()}, body))
            if self.path != "/v1/chat" or body.get("refuse"):
                self.send_response(422)
                self.send_header("content-length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
                return
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            for wait_s, data in script:
                time.sleep(wait_s)
                self.wfile.write(data)
                self.wfile.flush()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Agent)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return server, seen


def _run_probe(server, **extra):
    args = json.dumps({"question": "ZQQUESTIONCANARY", "url": f"http://127.0.0.1:{server.server_port}", **extra})
    proc = subprocess.run([sys.executable, "-I", "-", args], input=(DIR / "stream_probe.py").read_bytes(),
                          capture_output=True, check=False, timeout=60)
    out = proc.stdout.decode() + proc.stderr.decode()
    assert proc.returncode == 0 and "ZQQUESTIONCANARY" not in out, out
    (line,) = [x for x in proc.stdout.decode().splitlines() if x.startswith("STREAM_PROBE ")]
    return json.loads(line.removeprefix("STREAM_PROBE ")), out


def test_probe_times_a_stream_on_its_own_socket_and_sends_what_the_pipe_sends(tmp_path):
    """Run as the lane runs it (the file on stdin, one JSON argument): headers at once, each
    write timed as it arrives, the longest silence measured. A silence longer than the read
    timeout ends the probe with that finding. Tool mode sends the Pipe's body key and its two
    headers, the secret from the mounted file and never in argv or the output; the other modes
    send neither header. With the mounted statement key any mode states the user's groups as the
    agent's own check takes them; without it none does."""
    from rosetta.agent.user_groups import GroupStatements

    stream = [(0.0, _stated(1, "search", "started") + b"\n\n"), (0.3, b": keepalive\n\n"), (0.3, b": keepalive\n\n"),
              (0.5, _delta("ZQANSWERCANARY") + b"\n\n"),
              (0.2, _delta("", finish_reason="stop", citations=[]) + b"\n\ndata: [DONE]\n\n")]
    value = "Ab_-" * 9 + "z9"
    (tmp_path / "pipe-secret").write_text(f"  {value}\n", encoding="ascii")
    server, seen = _slow_agent(stream)
    prompt, prompt_seen = _slow_agent([(0.0, data) for _wait_s, data in stream])
    try:
        turn, out = _run_probe(server, mode="tool", tag=TAGS[0], secret_file=str(tmp_path / "pipe-secret"))
        headers, body = seen[-1]
        assert (headers["x-zos-pipe-secret"], headers["x-zos-audit-tag"]) == (value, TAGS[0])
        assert headers["accept"] == "text/event-stream"
        assert body == {"messages": [{"role": "user", "content": "ZQQUESTIONCANARY"}], "stream": True,
                        "tool_research": True}
        assert value not in out and "ZQANSWERCANARY" not in out and "127.0.0.1" not in out
        assert turn["status"] == 200 and "error" not in turn and turn["headers_s"] < 0.25
        assert 1.0 <= turn["first_token_s"] <= 1.6 and 0.45 <= turn["max_gap_to_token_s"] <= 0.9, turn
        assert turn["keepalives_before_token"] == 2 and turn["done_frame"] is True and turn["finish"] == "stop"
        assert turn["progress"][0]["kind"] == "search" and turn["progress"][0]["at_s"] < 0.25

        # What is sent does not depend on the pace of the reply.
        turn, _out = _run_probe(prompt, mode="research")
        headers, body = prompt_seen[-1]
        assert body["research_mode"] is True and "tool_research" not in body
        assert not any(name.startswith("x-zos") for name in headers)
        turn, _out = _run_probe(prompt, mode="ordinary")
        headers, body = prompt_seen[-1]
        assert set(body) == {"messages", "stream"} and not any(name.startswith("x-zos") for name in headers)
        assert "x-rosetta-groups" not in headers
        for mode in ({"mode": "ordinary"},
                     {"mode": "tool", "tag": TAGS[0], "secret_file": str(tmp_path / "pipe-secret")}):
            _run_probe(prompt, **mode, groups=["internal-team"], statement_file=str(tmp_path / "pipe-secret"))
            headers, body = prompt_seen[-1]
            proven = GroupStatements(value).of([(name.encode(), text.encode()) for name, text in headers.items()],
                                               "/v1/chat", json.dumps(body).encode())
            assert (proven.names, proven.cause) == ({"internal-team"}, None)

        before = len(seen)
        for extra in ({"mode": "tool", "tag": TAGS[0], "secret_file": str(tmp_path / "absent")}, {"mode": "other"},
                      {"mode": "ordinary", "groups": [], "statement_file": str(tmp_path / "absent")}):
            turn, _out = _run_probe(server, **extra)
            assert turn["status"] is None and "error" in turn and len(seen) == before, turn
        turn, _out = _run_probe(server, mode="ordinary", read_timeout_s=0.25)
        assert turn["error"] == "silence" and turn["max_gap_to_token_s"] >= 0.25 and turn["done_frame"] is False
        assert not checks.check_stream_silence("t", turn, 0.2).ok
    finally:
        _stop(server, prompt)


def _turn(**over):
    """The timeline of the lane's tool-research turn at the lane's settings, as the probe
    gives it: steps over 6 s, the ledger, comments through a 150 s wait, a 90 s answer."""
    progress = [{"step": n, "kind": kind, "state": state, "at_s": at} for n, kind, state, at in (
        (1, "search", "started", 0.05), (1, "search", "done", 0.9), (2, "read", "started", 0.9),
        (2, "read", "done", 1.2), (3, "planning", "started", 1.2), (3, "planning", "done", 3.3),
        (4, "search", "started", 3.3), (4, "search", "done", 3.9), (5, "planning", "started", 3.9),
        (5, "planning", "done", 6.0), (6, "answering", "started", 6.0))]
    base = {"mode": "tool", "status": 200, "headers_s": 0.04, "writes": 80, "max_gap_s": 15.1,
            "max_gap_to_token_s": 15.1, "keepalives_before_token": 10, "keepalives_after_token": 0,
            "other_comments": 0, "other_lines": 0, "unparsed": 0, "stray_frames": 0, "ledger": True,
            "first_content_s": 6.1, "first_token_s": 156.4, "last_content_s": 246.6, "end_s": 246.7,
            "finish": "stop", "done_frame": True, "after_done": 0, "error_frames": 0, "error_code": None,
            "error_message_sha256": None, "frames_after_error": 0, "content_chars": 520, "cited_lines": 1,
            "citations": 1, "hits": 4, "observations": 1, "observation_outcomes": ["complete"],
            "tool_research": {"stop_reason": "model_done", "steps": 2, "source_calls": 1, "searches": 1},
            "progress": progress}
    return {**base, **over}


def _restated(*changes, drop=()):
    progress = [dict(p) for i, p in enumerate(_turn()["progress"]) if i not in drop]
    for index, key, value in changes:
        progress[index][key] = value
    return progress


@pytest.mark.parametrize("bad", [{"status": 502}, {"status": None}, {"headers_s": 2.5}, {"headers_s": None}])
def test_a_stream_must_start_at_once(bad):
    assert checks.check_stream_start("agent-tool", _turn()).ok
    verdict = checks.check_stream_start("agent-tool", _turn(**bad))
    assert not verdict.ok and verdict.name == "paced-agent-tool-start"


@pytest.mark.parametrize("bad", [
    {"max_gap_to_token_s": 20.5}, {"max_gap_to_token_s": 151.7}, {"max_gap_to_token_s": None},
    {"first_token_s": 20.0}, {"first_token_s": None}, {"keepalives_before_token": 8},
    {"keepalives_after_token": 1}, {"other_comments": 1}, {"error": "silence"},
])
def test_a_paced_stream_is_never_silent_past_the_keepalive_before_its_first_model_token(bad):
    """150 s of model silence: a write at least every 15 s plus slack, at least nine comments,
    none after the first model token, and a first token that really waited."""
    good = checks.check_stream_silence("agent-tool", _turn(), 150.0)
    assert good.ok and good.detail["bound_s"] == 20.0 and good.detail["max_gap_to_token_s"] == 15.1
    assert not checks.check_stream_silence("agent-tool", _turn(**bad), 150.0).ok
    assert not checks.check_stream_silence("agent-tool", _turn(), 0.0).ok
    # After the first model token the answer's own writes are the traffic: a pause there is not a finding.
    assert checks.check_stream_silence("agent-tool", _turn(max_gap_s=40.0), 150.0).ok


@pytest.mark.parametrize("progress", [
    [], _restated(drop=(1,)), _restated(drop=(10,)), _restated((1, "step", 2)), _restated((1, "kind", "read")),
    _restated((3, "state", "started")), _restated((2, "kind", "planning"), (3, "kind", "planning")),
    _restated((0, "at_s", 2.4)), _restated((5, "at_s", 1.3)), _restated((9, "at_s", 3.9)),
    _restated((10, "at_s", 160.0)), _restated((4, "at_s", 0.5)), "unreadable", [1, 2],
    [*_restated(), {"step": 6, "kind": "answering", "state": "done", "at_s": 246.0}],
])
def test_each_step_is_stated_started_then_done_in_order_and_as_it_happens(progress):
    """The lane's turn: search, read, planning, search, planning, answering. Not passed: no
    frame, a missing done or the answer step missing, a wrong number or kind, a step started
    twice, other steps than the turn's, a first frame after the headers bound, planning frames
    closer than a planning call, a frame after the first token or out of time order, or an
    answering done frame."""
    good = checks.check_stream_steps("agent-tool", _turn(), checks.TOOL_TURN_STEPS, 2.0)
    assert good.ok and good.detail["steps"] == list(checks.TOOL_TURN_STEPS) and good.detail["planning_s"] == [2.1, 2.1]
    verdict = checks.check_stream_steps("agent-tool", _turn(progress=progress), checks.TOOL_TURN_STEPS, 2.0)
    assert not verdict.ok and verdict.detail["problems"], progress


def test_steps_stated_by_a_switch_may_be_absent_but_never_malformed_and_no_stray_frame_passes():
    ordinary = _turn(progress=[], ledger=False)
    assert checks.check_stream_steps("agent-ordinary", ordinary, None).ok
    stated = [p for p in _turn()["progress"] if p["step"] == 1] + [
        {"step": 2, "kind": "answering", "state": "started", "at_s": 1.0}]
    assert checks.check_stream_steps("agent-research", _turn(progress=stated), None).ok
    assert not checks.check_stream_steps("agent-research", _turn(progress=stated[:1]), None).ok
    for key in ("stray_frames", "unparsed", "other_lines"):
        assert not checks.check_stream_steps("agent-ordinary", {**ordinary, key: 1}, None).ok, key
        assert not checks.check_stream_steps("agent-tool", _turn(**{key: 1}), checks.TOOL_TURN_STEPS, 2.0).ok, key


@pytest.mark.parametrize("bad", [
    {"done_frame": False}, {"after_done": 1}, {"finish": None}, {"finish": "length"}, {"error_frames": 1},
    {"content_chars": 0}, {"cited_lines": 0}, {"citations": 0}, {"last_content_s": 200.0},
    {"first_token_s": None}, {"ledger": False},
])
def test_a_paced_answer_arrives_complete_with_its_final_frame_and_done(bad):
    good = checks.check_stream_answer("agent-tool", _turn(), 90.0, "tool")
    assert good.ok and good.detail["end_s"] == 246.7 and "progress" not in good.detail
    assert not checks.check_stream_answer("agent-tool", _turn(**bad), 90.0, "tool").ok
    assert not checks.check_stream_answer("agent-tool", _turn(), 0.0, "tool").ok


def test_only_a_tool_research_answer_carries_the_ledger_and_its_calls():
    plain = {k: v for k, v in _turn(ledger=False, progress=[]).items()
             if k not in ("tool_research", "observations", "observation_outcomes")}
    assert checks.check_stream_answer("agent-ordinary", plain, 90.0, "ordinary").ok
    assert not checks.check_stream_answer("agent-research", plain, 90.0, "research").ok
    assert checks.check_stream_answer("agent-research", {**plain, "research_searches": 1}, 90.0, "research").ok
    for extra in ({"ledger": True}, {"tool_research": {}}, {"observations": 0}):
        assert not checks.check_stream_answer("agent-ordinary", {**plain, **extra}, 90.0, "ordinary").ok, extra
    assert not checks.check_stream_answer("agent-tool", _turn(), 90.0, "other").ok


@pytest.mark.parametrize("bad", [
    {"tool_research": None}, {"observation_outcomes": []}, {"observation_outcomes": ["unavailable"]},
    {"observation_outcomes": ["complete", "complete"]},
    {"tool_research": {"stop_reason": "model_done", "steps": 1, "source_calls": 1, "searches": 0}},
    {"tool_research": {"stop_reason": "model_done", "steps": 2, "source_calls": 0, "searches": 1}},
    {"tool_research": {"stop_reason": "stage_budget", "steps": 2, "source_calls": 1, "searches": 1}},
    {"tool_research": {"stop_reason": "plan_timeout", "steps": 1, "source_calls": 1, "searches": 0}},
    {"tool_research": {"stop_reason": "malformed_reply", "steps": 1, "source_calls": 1, "searches": 0}},
])
def test_the_lane_turn_makes_one_complete_read_and_one_search_inside_its_budget(bad):
    """A planning call paced like the answer ends the stage by its timeout, and one answered
    with ordinary text by its parser: neither is the lane's turn."""
    assert checks.check_stream_calls("agent-tool", _turn()).ok
    ends_on_no_new_hits = {"stop_reason": "no_new_hits", "steps": 1, "source_calls": 1, "searches": 1}
    assert checks.check_stream_calls("agent-tool", _turn(tool_research=ends_on_no_new_hits)).ok
    # The steps expected of a turn follow the stop reason its final frame states.
    assert checks.tool_turn_steps(_turn()) == checks.TOOL_TURN_STEPS == checks.TOOL_STEPS_BY_STOP["model_done"]
    short = checks.tool_turn_steps(_turn(tool_research=ends_on_no_new_hits))
    assert short == ("search", "read", "planning", "search", "answering")
    for stated in (None, {}, {"stop_reason": "stage_budget"}, {"stop_reason": ["model_done"]}):
        assert checks.tool_turn_steps(_turn(tool_research=stated)) == checks.TOOL_TURN_STEPS, stated
    assert checks.PLANNING_CALLS == 2 and checks.TOOL_STOP_REASONS == ("model_done", "no_new_hits")
    assert not checks.check_stream_calls("agent-tool", _turn(**bad)).ok


def _statuses(kinds=checks.TOOL_TURN_STEPS, closing="Sources: 1"):
    return [*checks.pipe_step_texts(kinds), closing]


def _saved(**over):
    return {"path": "ui-task", "completion_status": 200, **GOOD_ANSWER, "headers_s": 0.1, "max_gap_s": 0.1,
            "end_s": 0.1, "saved_content_s": 9.2, "done_s": 249.0, **over}


def test_open_webui_shows_each_step_of_the_tool_turn_as_it_happens_then_the_whole_answer():
    """The saved message's statuses at each poll: every step's text in order, all on show
    long before the first model token, one closing status; the answer complete after the
    paced time. Not passed: a text missing, out of order or repeated, the steps shown only
    with the answer, the failure label, no closing status, an answer that came too soon or
    without sources. The verdict never holds a status text."""
    full = _statuses()
    polls = [(3.1, full[:3]), (6.2, full[:9]), (9.3, full[:11]), (249.0, full)]
    args = ((checks.TOOL_TURN_STEPS,), 150.0, 90.0)
    good = checks.check_owui_steps(_saved(), polls, *args)
    assert good.ok and good.detail["steps_shown_s"] == 9.3 and good.detail["statuses"] == 12
    # The lane's other turn (a search that found nothing new ends the stage): its statuses
    # pass only when the lane offers that turn, whichever it offers first, and never a mix.
    either = tuple(checks.TOOL_STEPS_BY_STOP.values())
    short = _statuses(checks.TOOL_STEPS_BY_STOP["no_new_hits"])
    short_polls = [(3.1, short[:3]), (9.3, short[:9]), (249.0, short)]
    assert len(short) == 10 and short[8].startswith("Step 5: Writing")
    assert not checks.check_owui_steps(_saved(), short_polls, *args).ok
    for offered in (either, either[::-1]):
        fits = checks.check_owui_steps(_saved(), short_polls, offered, 150.0, 90.0)
        assert fits.ok and fits.detail["statuses"] == fits.detail["expected_statuses"] == 10
        assert checks.check_owui_steps(_saved(), polls, offered, 150.0, 90.0).ok
        mixed = [(9.3, short[:9]), (249.0, [*short[:8], full[8], "Sources: 1"])]
        assert not checks.check_owui_steps(_saved(), mixed, offered, 150.0, 90.0).ok
    assert "Step" not in json.dumps(good.detail) and "Sources" not in json.dumps(good.detail)
    assert full[0] == "Searching the documentation\N{HORIZONTAL ELLIPSIS}" and full[10].startswith("Step 6: Writing")
    late = [(3.1, []), (160.0, full[:11]), (249.0, full)]
    for bad_polls in (late, [(249.0, full)], [], None, polls[:3],
                      [(9.3, full[:11]), (249.0, [*full[:11], checks.PIPE_FAILED])],
                      [(9.3, full[:11]), (249.0, full[:11])],
                      [(9.3, full[:11]), (249.0, [*full[:4], *full[5:]])],
                      [(9.3, full[:11]), (249.0, [full[1], full[0], *full[2:]])],
                      [(9.3, full[:11]), (249.0, [full[0], *full])]):
        assert not checks.check_owui_steps(_saved(), bad_polls, *args).ok, bad_polls
    for over in ({"done_s": 200.0}, {"done": False}, {"source_chips": 0}, {"completion_status": 500}, {"done_s": None},
                 {"headers_s": 2.5}, {"headers_s": None}):
        assert not checks.check_owui_steps(_saved(**over), polls, *args).ok, over


def test_open_webui_shows_the_fixed_text_and_request_failed_for_the_failed_retrieval():
    import hashlib

    fixed = hashlib.sha256(checks.PIPE_FAILURE_TEXT.encode()).hexdigest()
    shown = [*checks.pipe_step_texts(checks.TOOL_FAILED_STEPS), "Request failed"]
    assert shown[:-1] == ["Searching the documentation\N{HORIZONTAL ELLIPSIS}"]
    saved = _saved(source_chips=0, source_documents=0, done_s=6.0)
    good = checks.check_owui_failed(saved, [(3.0, shown[:1]), (6.0, shown)], fixed)
    assert good.ok and good.detail["fixed_text"] is True and "Step" not in json.dumps(good.detail)
    other = hashlib.sha256(b"qdrant said no").hexdigest()
    for polls, digest, result in (
            ([(6.0, shown)], other, saved), ([(6.0, shown)], None, saved), ([(6.0, shown[:-1])], fixed, saved),
            ([(6.0, [*shown[:-1], "Sources: 1"])], fixed, saved), ([(6.0, [*shown, "Request failed"])], fixed, saved),
            ([(6.0, [*shown[:-1], "Step 1: Searched the documentation", "Request failed"])], fixed, saved),
            ([(6.0, _statuses())], fixed, saved), ([(6.0, shown)], fixed, {**saved, "done": False}),
            ([(6.0, shown)], fixed, {**saved, "source_chips": 1})):
        assert not checks.check_owui_failed(result, polls, digest).ok


def _deployment(container, **env):
    return {"spec": {"template": {"spec": {"containers": [
        {"name": "other", "env": [{"name": "TOOL_RESEARCH_ENABLED", "value": "true"}]},
        {"name": container, "env": [{"name": k, "value": v} for k, v in env.items()]}]}}}}


def _catalogue(tools=2, listed=2, **extra):
    return "\n".join(["not json", json.dumps({"request_id": "lifespan", "action": "tool_research_catalogue",
                                             "tools": 0, "listed": listed}),
                      json.dumps({"request_id": "lifespan", "action": "tool_research_catalogue", "tools": tools,
                                  "listed": listed, **extra}),
                      json.dumps({"request_id": "r1", "action": "chat"})])


def test_tool_research_is_on_when_both_sides_carry_the_switch_and_every_replica_offers_both_tools():
    """docs/deploy.md's checks after turning it on. The last start-up line of a pod counts; a
    replica that offers nothing, read the bridge with an error or logged no line fails it, as
    does one tool, a missing switch on either side or a model list that is not the three levels."""
    agent = _deployment("agent", TOOL_RESEARCH_ENABLED="true", TOOL_RESEARCH_TOOLS="dataset_read,manuals_search")
    owui = _deployment("openwebui", RAG_TOOL_RESEARCH="true")
    lines = [checks.catalogue_line(_catalogue())] * 3
    models = checks.DOCS_MODELS
    assert lines[0] == {"request_id": "lifespan", "action": "tool_research_catalogue", "tools": 2, "listed": 2}
    good = checks.check_tool_research_on(agent, owui, lines, models)
    assert good.ok and good.detail["replicas"] == 3
    assert checks.catalogue_line("no such line") is None
    for replica in (None, checks.catalogue_line(_catalogue(tools=0)), checks.catalogue_line(_catalogue(tools=1, listed=1)),
                    checks.catalogue_line(_catalogue(error="ConnectError"))):
        assert not checks.check_tool_research_on(agent, owui, [*lines[:2], replica], models).ok, replica
    assert not checks.check_tool_research_on(agent, owui, [], models).ok
    assert not checks.check_tool_research_on(agent, owui, lines, [*models, "mainframe_rag_docs.tool_research"]).ok
    assert not checks.check_tool_research_on(agent, _deployment("openwebui"), lines, models).ok
    assert not checks.check_tool_research_on(agent, _deployment("proxy", RAG_TOOL_RESEARCH="true"), lines, models).ok
    for env in ({"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "dataset_read"},
                {"TOOL_RESEARCH_ENABLED": "false", "TOOL_RESEARCH_TOOLS": "dataset_read,manuals_search"}, {}):
        assert not checks.check_tool_research_on(_deployment("agent", **env), owui, lines, models).ok, env


def _search_audit(tag, degraded=None, **over):
    return json.dumps({"request_id": "r", "action": "live_fetch", "route": "live", "tools": ["manuals_search"],
                       "targets": [], "bytes": 0, "degraded": degraded, "audit_tag": tag, "step": 1,
                       "source": "manuals", **over})


def test_each_tool_turn_made_its_model_written_search_once_and_nothing_was_sent_twice():
    """One complete search under the direct probe's tag, none under the failed probe's, and one
    under the one other tag (the Open WebUI user's). A read's audit line is not a search. Not
    passed: a repeated search, one under the failed probe's tag, a turn that made none, a
    third tag, or the Open WebUI turn missing."""
    good, failed, user = TAGS
    read = _search_audit(user, tools=["dataset_read"], targets=["LANEZOS.NOTES(OPSNOTE)"], bytes=140, source="zos")
    lines = [_search_audit(good), read, "not json", _search_audit(user)]
    verdict = checks.check_search_audit("\n".join(lines), good, failed)
    assert verdict.ok and verdict.detail["tags"] == 2 and user not in json.dumps(verdict.detail)
    for bad in ([*lines, _search_audit(user)], [*lines, _search_audit(failed, "upstream_error")],
                [*lines, _search_audit(good)], lines[1:], lines[:3],
                [*lines, _search_audit("4d" * 32)], [_search_audit(good, "timeout"), *lines[1:]]):
        assert not checks.check_search_audit("\n".join(bad), good, failed).ok, bad


def test_the_tool_research_phase_passes_from_the_model_list_to_the_audit_lines(tmp_path, monkeypatch, acceptance):
    """The whole phase, with stand-ins for kubectl and for Open WebUI's session: each step that runs only
    on a cluster is reached here once, and the first verdict gets the ids of the docs user's models."""
    import hashlib
    from unittest.mock import create_autospec

    good, failed, user = "", "", TAGS[2]
    agent = _deployment("agent", REQUEST_DEADLINE_S="270", TOOL_RESEARCH_ENABLED="true",
                        TOOL_RESEARCH_TOOLS="dataset_read,manuals_search")
    pods = {"items": [{"metadata": {"name": "rag-agent-0"}}]}
    plain = {k: v for k, v in _turn(ledger=False, progress=[]).items()
             if k not in ("tool_research", "observations", "observation_outcomes")}
    broken = _turn(progress=_turn()["progress"][:1], max_gap_s=0.9, error_frames=1, content_chars=0, finish=None,
                   error_code=checks.STREAM_FAILURE["code"],
                   error_message_sha256=hashlib.sha256(checks.STREAM_FAILURE["message"].encode()).hexdigest())

    def probed(args) -> dict:
        nonlocal good, failed
        if args["mode"] != "tool":
            return {**plain, "research_searches": 1} if args["mode"] == "research" else plain
        if PLANNER["paced_fault_marker"] in args["question"]:
            failed = args["tag"]
            return broken
        good = args["tag"]
        return _turn()

    def kc(*args, **_):
        if args[:2] == ("exec", "deploy/vllm-mock"):
            out = json.dumps(PLANNER)
        elif args[:3] == ("exec", "-i", acceptance.ZOS_CLIENT):
            out = "STREAM_PROBE " + json.dumps(probed(json.loads(args[-1])))
        elif args[0] == "logs":
            out = "\n".join([_catalogue(), *([_search_audit(good), _search_audit(user)] if good else [])])
        else:
            out = json.dumps({"rag-agent": agent, "rag-openwebui": _deployment("openwebui", RAG_TOOL_RESEARCH="true"),
                              "-l": pods}[args[2]])
        return subprocess.CompletedProcess(args, 0, out.encode(), b"")

    def chat(_user, _model, text, watch, **_):
        fails = PLANNER["paced_fault_marker"] in text
        shown = [*checks.pipe_step_texts(checks.TOOL_FAILED_STEPS), checks.PIPE_FAILED] if fails else _statuses()
        watch.update(polls=[(3.0, shown[:-1]), (249.0, shown)],
                     content_sha256=hashlib.sha256(checks.PIPE_FAILURE_TEXT.encode()).hexdigest())
        return _saved(source_chips=0) if fails else _saved()

    run = acceptance.Acceptance(str(tmp_path))
    run._session = create_autospec(client.Session, instance=True)
    run._session.login.return_value = {"signed_in": True}
    run._session.api.return_value = (200, {"data": [{"id": i, "name": "shown"} for i in checks.DOCS_MODELS]})
    run._session.chat.side_effect = chat
    monkeypatch.setattr(acceptance, "kc", kc)
    assert run.paced_tools(), [v.as_json() for v in run.verdicts if not v.ok]
    names = [v.name for v in run.verdicts]
    assert names[2] == "tool-research-on" and names[-3:] == [
        "paced-agent-tool-failed", "paced-owui-tool-failed", "paced-tool-audit"] and failed not in ("", good)
    run._session.api.assert_called_once_with("docs-user", "GET", "/api/models")


def test_client_hands_the_saved_statuses_to_the_caller_and_keeps_them_out_of_its_result(tmp_path, monkeypatch):
    """A watched saved turn: the statuses seen at each poll and the hash of the saved text go
    to the caller's dict; the returned record stays counts and times."""
    import hashlib

    history = [{"description": "Step 1: ZQSTATUSCANARY", "done": False}, "odd", {"description": "Request failed", "done": True}]
    replies = iter([{"statusHistory": history[:1]}, {"statusHistory": history, "content": " ZQTEXTCANARY\n", "done": True}])
    session = client.Session.__new__(client.Session)
    message_id: list[str] = []

    def api(user, method, path, body=None, timeout=60):
        if method == "POST":
            message_id.append(body["chat"]["history"]["currentId"])
            return 200, {"id": "chat-1", "chat": {"models": ["m"]}}
        return 200, {"chat": {"history": {"messages": {message_id[0]: next(replies)}}, "models": ["m"]}}

    monkeypatch.setattr(session, "api", api, raising=False)
    monkeypatch.setattr(session, "_post_timed", lambda *a, **k: (200, {"headers_s": 0.1, "max_gap_s": 0.1}), raising=False)
    monkeypatch.setattr(client.time, "sleep", lambda _s: None)
    watch: dict = {}
    result = session.chat("docs-user", client.DOCS_MODEL, "ZQQUESTION", session_id="s1", watch=watch)
    assert [texts for _at, texts in watch["polls"]] == [["Step 1: ZQSTATUSCANARY"], ["Step 1: ZQSTATUSCANARY", "Request failed"]]
    assert watch["content_sha256"] == hashlib.sha256(b"ZQTEXTCANARY").hexdigest()
    assert result["status_events"] == 3 and result["done"] is True and "ZQ" not in json.dumps(result)


def _model_config():
    spec = importlib.util.spec_from_file_location("b3_model_config_tools", ROOT / "scripts" / "airgap" / "model_config.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tools_env_is_the_site_configuration_for_tool_research_the_product_validators_accept(tmp_path):
    """The lines the lane appends to airgap.env, read as common.sh reads the file (sourced by
    sh), on top of the lane's Open WebUI lines: z/OS reads against the lane's stand-ins and
    tool research with both tools, accepted by the operator scripts' own validators at the
    chart's request deadline. Every key is a documented operator key."""
    site, tools = _acceptance(tmp_path, "operator", "site-env"), _acceptance(tmp_path, "operator", "tools-env")
    assert site.returncode == 0 and tools.returncode == 0, site.stderr + tools.stderr
    keys = [line.split("=", 1)[0] for line in tools.stdout.splitlines()]
    env_file = tmp_path / "airgap.env"
    env_file.write_text(site.stdout + tools.stdout)
    read = _shell(f'. "{env_file}"; ' + "; ".join(f'printf "%s\\n" "${k}"' for k in keys), tmp_path)
    assert read.returncode == 0, read.stderr
    values = {**dict(line.split("=", 1) for line in site.stdout.splitlines()),
              **dict(zip(keys, read.stdout.splitlines(), strict=True))}
    acceptance_py = (DIR / "acceptance.py").read_text()
    assert f'ZOS_TARGET = "{values["ZOS_READ_DATASET_ALLOWLIST"]}"' in acceptance_py
    assert values["TOOL_RESEARCH_TOOLS"] == ",".join(checks.TOOL_RESEARCH_TOOLS)
    assert (values["ZOS_READ_ENABLED"], values["TOOL_RESEARCH_ENABLED"], values["RESEARCH_MODE_ENABLED"]) == ("true",) * 3
    roles = set(values["OPENWEBUI_OIDC_ALLOWED_ROLES"].split(",")) | set(values["OPENWEBUI_OIDC_ADMIN_ROLES"].split(","))
    # Every sign-in role: the phase's docs user reads through Open WebUI, under its own signed statement.
    assert set(values["ZOS_TOOL_GROUPS"].split(",")) == roles
    assert "REQUEST_DEADLINE_S" not in values and "ZOS_READ_DRY_RUN" not in values
    # The Secrets the keys name are the ones tools-prepare creates, each its own.
    script = (DIR / "acceptance.sh").read_text()
    prepare = script[script.index("operator_tools_prepare() {"):]
    prepare = prepare[:prepare.index("\n}\n")]
    secrets_named = [values[k] for k in ("ZOS_READ_SECRET", "ZOS_BRIDGE_TOKEN_SECRET", "ZOS_READ_PIPE_SECRET",
                                         "ZOS_READ_AUDIT_SECRET", "TOOL_RESEARCH_PIPE_SECRET")]
    assert len(set(secrets_named)) == 5
    assert all(f"create secret generic {name} " in prepare for name in secrets_named)
    # Tool research's Secret holds its own generated value under the key the chart reads.
    assert (f'create secret generic {values["TOOL_RESEARCH_PIPE_SECRET"]} '
            '--from-file=pipe-secret="$zos_dir/tools-pipe-secret"') in prepare
    model_config = _model_config()
    model_config.validate_operator_booleans(values)
    assert model_config.openwebui_config(values)["enabled"] is True
    zos = model_config.zos_read_config(values)
    research = model_config.tool_research_config(values)
    assert model_config.group_statement(values) == {"secretName": "rag-group-statement"}  # tools-prepare's
    assert zos is not None and research is not None
    assert "LANEZOS.NOTES(OPSNOTE)" in json.dumps(zos) and "manuals_search" in json.dumps(research)
    for broken in ({"ZOS_READ_ENABLED": "false"}, {"TOOL_RESEARCH_TOOLS": "dataset_read,other"}):
        with pytest.raises(ValueError):
            model_config.tool_research_config({**values, **broken})
    example = (ROOT / "airgap.env.example").read_text()
    assert all(f"# {key}=" in example for key in keys), "every key is a documented operator key"


def test_operator_tool_research_prepares_before_the_deploy_and_mocks_the_deployed_bridge_after(tmp_path):
    """tools-prepare: the six operator Secrets from mode-600 files, then the stand-ins (the
    client pod mounts three of them), the client Ready. paced-tools, after the operator's
    deploy: the deployed bridge Ready, the lane's mock patch (the chart's container plus only
    the mock args and the fixture volume), the bridge Ready again, the agent restarted and
    Ready, the Route admitted, the entry granted, then the phase."""
    image = "kind-registry:5000/rosetta-agent:0123456789abcdef0123456789abcdef01234567"
    script = f"""set -eu
HERE={DIR}; STATE={tmp_path}/state; APP_NS=rag-kind-x; PY={sys.executable}; PYH=pyh
say() {{ echo "==> $*"; }}; die() {{ echo "ERROR: $*" >&2; exit 1; }}
. "$HERE/lib.sh"
eval "$(sed -n '/^ZOS_[A-Z_]*=/p; /^operator_tools_prepare() {{/,/^}}$/p; /^operator_paced_tools() {{/,/^}}$/p; /^group_statement_secret() {{/,/^}}$/p' "$HERE/acceptance.sh")"
prepare_state() {{ mkdir -p "$STATE/logs" "$STATE/render"; }}
require_workspace() {{ :; }}
k() {{
    echo "$*" >> "$STATE/k.log"
    case "$*" in
        *'containers[0].image'*) echo {image} ;;
        *' patch '*) for a in "$@"; do last=$a; done; cp "$last" "$STATE/patched.json" ;;
        *'apply -f -'*) cat >> "$STATE/applied-secrets.yaml" ;;
    esac
    return 0
}}
kind_net() {{ echo "172.18.0.1 172.18.0.2"; }}
pyh() {{ echo "PYH $*" >> "$STATE/k.log"; }}
admit_route() {{ echo admit_route >> "$STATE/k.log"; }}
start_forwards() {{ echo start_forwards >> "$STATE/k.log"; }}
phase() {{ echo "PHASE $1" >> "$STATE/k.log"; }}
operator_tools_prepare
echo DEPLOY >> "$STATE/k.log"
operator_paced_tools
"""
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False, cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    state = tmp_path / "state"
    for name in ("bridge-token", "ftp-password", "audit-key", "pipe-secret", "tools-pipe-secret"):
        value = (state / "zos" / name).read_text()
        assert re.fullmatch(r"[A-Za-z0-9_-]{32,}", value) and value not in proc.stdout + proc.stderr, name
        assert (state / "zos" / name).stat().st_mode & 0o077 == 0
    assert (state / "zos" / "pipe-secret").read_text() != (state / "zos" / "tools-pipe-secret").read_text()
    calls = (state / "k.log").read_text().splitlines()
    ns = "-n rag-kind-x "
    expected = [
        f"{ns}get deploy rag-agent -o jsonpath={{.spec.template.spec.containers[0].image}}",
        *(f"{ns}create secret generic {name} " for name in ("rag-mcp-ftp", "rag-zos-bridge", "rag-zos-audit", "rag-zos-pipe",
                                                            "rag-tools-pipe", "rag-group-statement")),
        f"apply -f {state}/render/zos.yaml",
        f"{ns}wait --for=condition=Ready pod/zos-read-client",
        "DEPLOY",
        f"{ns}rollout status deploy/rag-mcp-ftp",
        f"{ns}patch deploy/rag-mcp-ftp --type strategic --patch-file {state}/render/zos-mock-patch.json",
        f"{ns}rollout status deploy/rag-mcp-ftp",
        f"{ns}rollout restart deploy/rag-agent",
        f"{ns}rollout status deploy/rag-agent",
        f"{ns}rollout status deploy/rag-openwebui",
        f"{ns}wait --for=condition=Ready pod/zos-read-client",
        "admit_route", "start_forwards", "PHASE paced-tools",
    ]
    made = [c for c in calls if c != "apply -f -"]
    assert len(made) == len(expected) and all(c.startswith(e) for c, e in zip(made, expected, strict=True)), made
    patch = json.loads((state / "patched.json").read_text())["spec"]["template"]["spec"]
    live = _bridge()
    pod = live["spec"]["template"]["spec"]
    (container,) = patch["containers"]
    assert set(container) == {"name", "args", "volumeMounts"} and container["name"] == "bridge"
    pod["containers"][0]["args"] = container["args"]
    pod["containers"][0]["volumeMounts"] += container["volumeMounts"]
    pod["volumes"] += patch["volumes"]
    assert checks.check_zos_bridge_mock(live, _bridge(), True).ok
    fixtures = json.loads(re.search(r"^ZOS_FIXTURES='(.*)'$", (DIR / "acceptance.sh").read_text(), re.MULTILINE).group(1))
    assert patch["volumes"][0]["configMap"]["items"] == [{"key": k, "path": p} for k, p in fixtures.items()]
    rendered = (state / "render" / "zos.yaml").read_text()
    assert "@" not in "".join(line for line in rendered.splitlines() if not line.lstrip().startswith("#"))
    text = (DIR / "kind-zos.yaml").read_text()
    body = (DIR / "acceptance.sh").read_text()
    body = body[body.index("operator_tools_prepare() {"):]
    body = body[:body.index("\n}\n")]
    used = {p for line in text.splitlines() if not line.lstrip().startswith("#") for p in re.findall(r"@[A-Z_]+@", line)}
    assert sorted(used) == sorted(set(re.findall(r's#(@[A-Z_]+@)#', body)))


def _menu(**over):
    given = {"shown": list(checks.MENU_MODELS), "default_models": checks.MENU_MODELS[0], "commands": ["effort", "context", "define"],
             "turns": {name: _saved() for name in ("first", "second", "older")},
             "statuses": {"first": ["Effort: medium"], "second": ["Searching", "Effort: low"], "older": ["Sources: 1"]}}
    return checks.check_menu(**{**given, **over})


def test_a_menu_shows_its_models_only_and_answers_at_the_level_that_was_chosen():
    assert _menu().ok
    for bad in ({"shown": [*checks.MENU_MODELS, client.DOCS_MODEL]}, {"shown": []}, {"default_models": client.DOCS_MODEL},
                {"commands": ["context"]}, {"turns": {"first": _saved(), "second": _saved(), "older": _saved(done=False)}},
                {"statuses": {"second": ["Effort: medium"]}}, {"statuses": {}}):
        assert not _menu(**bad).ok, bad


def test_the_menu_file_is_a_models_file_the_products_reader_accepts(tmp_path):
    from scripts.airgap import models_file

    made = _acceptance(tmp_path, "operator", "menu-file")
    assert made.returncode == 0, made.stderr
    (tmp_path / "models.yaml").write_text(made.stdout)
    words = shlex.split(models_file.assignments(str(tmp_path / "airgap.env"), "models.yaml", {}, []))
    found = json.loads(dict(word.split("=", 1) for word in words if "=" in word)["AIRGAP_MODELS"])
    assert tuple(f"{client.DOCS_FUNCTION}.model.{one}" for one in found["menu"]) == checks.MENU_MODELS


def _goal(**over):
    at_work, code = {"code": "0a1b2c3d", "state": "at work", "steps": 0, "report": False}, {"code": "0a1b2c3d"}
    pages = {"given": code, "working": {**at_work, "steps": 2}, "killed": {**at_work, "steps": 4}, "stopped": {**at_work, "state": "stopped"},
             "resumed": {**at_work, "steps": 6}, "ended": {**code, "state": "ended in a report", "report": True}, "pod": {"replaced": True}}
    return checks.check_goal(over.pop("commands", sorted(checks.GOAL_COMMANDS)), {**pages, **over})


def test_a_goal_is_proven_only_by_the_same_task_that_goes_on_after_each_break_and_ends_in_a_report():
    assert _goal().ok
    for bad in ({"commands": ["goal"]}, {"given": {"code": None}}, {"working": {"code": "0a1b2c3d", "state": "at work", "steps": 0}},
                {"killed": {"code": "0a1b2c3d", "state": "at work", "steps": 2}}, {"killed": {"code": "ffffffff", "state": "at work", "steps": 4}},
                {"stopped": {"code": "0a1b2c3d", "state": "at work"}}, {"resumed": {"code": "0a1b2c3d", "state": "stopped", "steps": 6}},
                {"ended": {"code": "0a1b2c3d", "state": "ended in a report", "report": False}},
                {"ended": {"code": "0a1b2c3d", "state": "stopped", "report": True}}, {"pod": {"replaced": False}}):
        assert not _goal(**bad).ok, bad
    # Nothing was sent, or the first answer was no task.
    nothing = checks.goal_page("The service is busy.")
    assert not checks.check_goal(sorted(checks.GOAL_COMMANDS), {}).ok and not checks.check_goal(sorted(checks.GOAL_COMMANDS), {"given": nothing}).ok
    prompts = json.loads((ROOT / "charts/rosetta/files/openwebui/goal_prompts.json").read_text())
    assert {one["command"] for one in prompts["prompts"]} == checks.GOAL_COMMANDS


def test_the_model_stand_in_brings_the_real_worker_to_a_report_and_the_lane_reads_its_page(acceptance, tmp_path):
    """The product's worker and model client against the stand-in of the lane: it searches on until its user asks
    for the report, and the page that a chat then shows is the one that the lane reads."""
    import asyncio

    import httpx2

    from rosetta.agent import goal_orders
    from rosetta.config import Settings
    from rosetta.goals.model import GoalModel
    from tests.helpers_goals import Rig

    server, url = _mock("goal", {"MOCK_PACED_PLAN_MS": "0"})
    try:
        assert server.RequestHandlerClass.do_POST.__globals__["GOAL_ENDS"] == acceptance.GOAL_ENDS

        def page(rig):
            order = goal_orders.Order(action="result", owner="me", groups=("ops",), system="SYSA", code=rig.task)
            text = goal_orders.answer(order, rig.order("result"), "now")[0]
            return checks.goal_page(text.replace(" on SYSA: ", " on SYST: "))

        async def played():
            settings = Settings(_env_file=None, llm_base_url=f"{url}/v1", llm_api_key="k", llm_model_reasoning="mock-reasoning")
            async with httpx2.AsyncClient() as http:
                rig = Rig(tmp_path, GoalModel(settings, http))
                async with rig.working():
                    rig.order("new", text=acceptance.GOAL, system="SYSA")
                    async with asyncio.timeout(20):
                        while (seen := page(rig))["steps"] < 3:
                            await asyncio.sleep(0.01)
                    rig.order("steer", text=acceptance.GOAL_ENDS)
                    await rig.rests()
                    return rig.task, seen, page(rig)

        code, seen, ended = asyncio.run(played())
    finally:
        server.shutdown()
    assert (seen["code"], seen["state"], seen["report"]) == (code, "at work", False)
    assert (ended["code"], ended["state"], ended["report"]) == (code, "ended in a report", True)


def test_goals_prepare_makes_the_two_secrets_that_the_systems_file_names_and_shows_no_value(tmp_path):
    script = f"""set -eu
STATE={tmp_path}/state; APP_NS=rag-kind-x; PY={sys.executable}
die() {{ echo "ERROR: $*" >&2; exit 1; }}
eval "$(sed -n '/^operator_goals_prepare() {{/,/^}}$/p' "{DIR}/acceptance.sh")"
prepare_state() {{ mkdir -p "$STATE"; }}
require_workspace() {{ :; }}
kind_net() {{ echo "172.18.0.1 172.18.0.2"; }}
k() {{
    echo "$*" >> "$STATE/k.log"
    case "$*" in
        *'get secret test-gateway-keys'*) printf c2stbGFuZQ== ;;
        *'apply -f -'*) cat >> "$STATE/applied.yaml" ;;
    esac
}}
operator_goals_prepare
"""
    proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False, cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    state = tmp_path / "state"
    token = (state / "goals" / "goals-token").read_text()
    assert re.fullmatch(r"[A-Za-z0-9_-]{32,}", token) and (state / "goals" / "llm-api-key").read_text() == "sk-lane"
    assert all((state / "goals" / name).stat().st_mode & 0o077 == 0 for name in ("goals-token", "llm-api-key"))
    calls = (state / "k.log").read_text()
    assert token not in calls + proc.stdout + proc.stderr and "sk-lane" not in calls + proc.stdout + proc.stderr
    named = yaml.safe_load(_acceptance(tmp_path, "operator", "goals-file").stdout)
    jobs = named["connectors"]["test"]["jobs"]
    assert f'create secret generic {named["goals"]["secret"]} --from-file={state}/goals/goals-token --from-file={state}/goals/llm-api-key' in calls
    assert f'create secret generic {jobs["programs"]["key_secret"]} --from-file={state}/goals/llm-api-key' in calls
    policy = yaml.safe_load((state / "applied.yaml").read_text())
    assert policy["spec"]["podSelector"] == {"matchLabels": {"app": "rag-goals"}}
    assert policy["spec"]["ingress"][0]["from"] == [{"ipBlock": {"cidr": "172.18.0.2/32"}}]


def test_the_operator_lane_runs_tool_research_under_the_slow_model_then_the_menu_then_a_goal_and_keeps_their_evidence():
    """The new turns run after every other step but the menu's and the goal's in the operator lane, behind the gate, so every
    earlier step keeps the deployment it had: the lane's keys are appended (nothing is edited, the request
    deadline stays the chart's), the operator's own deploy runs once more, and the job's
    timeout is what it was. The stand-in's planning settings fit the chart's deadline."""
    job = _kind_job()
    steps = job["steps"]
    last, menu, goal = [s for s in steps if s.get("if") == OPERATOR_IF][-3:]
    assert last["name"] == "Open WebUI tool research under a slow model (operator lane, paced stand-in)"
    assert menu["name"] == "Open WebUI with a menu of models (operator lane)" and menu["shell"] == GATED
    assert goal["name"] == "Open WebUI with a goal (operator lane)" and goal["shell"] == GATED
    assert last["shell"] == GATED and job["timeout-minutes"] == 60
    run = last["run"]
    order = [run.index(part) for part in ("$OWUI tools-prepare", '$OWUI tools-env >> "$ENV_FILE"',
                                          "sh scripts/tools/run-task.sh airgap:validate", "Tool research:",
                                          "sh scripts/tools/run-task.sh airgap:deploy", "$OWUI paced-tools")]
    assert order == sorted(order) and run.count("airgap:deploy)") == 1 and run.count("airgap:validate)") == 1
    # The summary line the lane reads in the validate log is the operator scripts' own.
    stated = re.search(r"grep -qE '([^']+)' \"\$OWUI_STATE/logs/validate-tools\.log\"", run).group(1)
    summary = "    Tool research:     on (TOOL_RESEARCH_ENABLED=true), tools dataset_read,manuals_search; every answer level"
    validate_sh = (ROOT / "scripts" / "airgap" / "validate.sh").read_text()
    common_sh = (ROOT / "scripts" / "airgap" / "common.sh").read_text()
    assert 'echo "    Tool research:     $(describe_tool_research)"' in validate_sh
    assert 'printf \'%s\' "on (TOOL_RESEARCH_ENABLED=true), tools ${TOOL_RESEARCH_TOOLS:-none}; every answer level' in common_sh
    assert re.search(stated, summary) and not re.search(stated, summary.replace(",manuals_search", ""))
    assert "REQUEST_DEADLINE_S" not in run and "sed -i" not in run and "EMBED_MODE" not in run
    mock = next(s for s in steps if s.get("name", "").startswith("Deploy mock vLLM"))
    env = dict(re.findall(r'\{name: (MOCK_PACED_\w+), value: "([^"]*)"\}', mock["run"]))
    assert env["MOCK_PACED_FAULT_MARKER"] == "${{ matrix.lane == 'openwebui-operator' && 'ZQFAILSEARCH' || '' }}"
    deadline = yaml.safe_load((ROOT / "charts" / "rosetta" / "values.yaml").read_text())["requestDeadlineSeconds"]
    state = {"paced_marker": "ZQPACEDSTANDIN", "paced_fault_marker": "ZQFAILSEARCH",
             **{f"paced_{key}_ms": float(env[f"MOCK_PACED_{key.upper()}_MS"]) for key in ("ttft", "stream", "plan")}}
    assert checks.check_paced_config(state, deadline).ok and checks.check_paced_planner(state, deadline).ok
    assert state == PLANNER
    evidence = next(s for s in steps if s.get("name", "").startswith("Open WebUI acceptance evidence"))
    for kept in ("logs/paced-tools.json", "logs/deploy-tools.log", "logs/validate-tools.log", "logs/deploy-menu.log",
                 "logs/menu.json", "logs/deploy-goals.log", "logs/goals.json", "deploy/rag-goals", "/logs/forward-*.log"):
        assert kept in evidence["run"], kept
