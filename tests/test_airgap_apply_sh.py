"""apply.sh, drift.sh and auto_deploy.sh: what a change does to a namespace is shown before it is made,
recorded after it, and compared afterwards without changing anything.

The real scripts, mapper and Helm render run over a real settings repository. validate.sh, deploy.sh and
prove.sh are stand-ins that record that they ran (their own suites cover them); the client is a stand-in
that keeps the record ConfigMap and serves what Helm recorded as the live objects.
"""
from __future__ import annotations

import json
import os
import pty
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from scripts.airgap import config_tool, operator_keys

from tests import test_airgap_deploy_sh as packed
from tests.helpers_airgap import (
    REPO,
    connected_checkout,
    copy_chart,
    install_rendering_helm,
    make_bin_tree,
    release_anchor,
    sha256_bytes,
    system_path,
    write_client_stub,
    write_stub,
)

SHA = "d" * 40
SECRET = "c3VyZWx5LXNlY3JldA=="
SETTINGS = f"""\
INTERNAL_REGISTRY=reg.internal
NAMESPACE=ns
STORAGE_CLASS=standard
IMAGE_SHA={SHA}
EMBED_MODEL=embed
DENSE_DIM=64
EMBED_MODEL_REVISION=rev-1
EMBED_BASE_URL=http://vllm:8000/v1
OPENWEBUI_ENABLED=false
"""
GIT_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "T",
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

CLIENT = '''#!/usr/bin/env python3
import json, os, pathlib, sys
import yaml
args, line, state = sys.argv[1:], " ".join(sys.argv[1:]), pathlib.Path(os.environ["STATE"])
with open(state / "client.log", "a") as log:
    log.write(line + "\\n")
record = state / "record.json"
if os.environ.get("CLIENT_FAILS", "@") in line:
    sys.exit("connection refused")
if "configmap rosetta-change-record" in line:
    data = json.loads(record.read_text()) if record.exists() else None
    if "create" in args:
        record.write_text("{}")
    elif "patch" in args:
        data.update(json.loads(args[-1])["data"])
        record.write_text(json.dumps(data))
    elif data is not None:
        print("configmap/rosetta-change-record" if args[-1] == "name" else data.get(args[-1].split(".data.")[1][:-1], ""), end="")
elif "owner=helm,name=" in line:
    if (state / (line.split("owner=helm,name=")[1].split()[0] + ".yaml")).exists():
        print("secret/record")
elif "get statefulset/qdrant" in line:
    print("statefulset.apps/qdrant")
elif "get job ingest" in line:
    print(os.environ.get("INGEST_JOB", ""), end="")
elif "exec -i deploy/rag-agent" in line:
    sys.stdin.read()
    print(os.environ.get("LAYOUT", "LAYOUT ok"))
elif "--dry-run=server" in line:
    if os.environ.get("CLUSTER_REFUSES"):
        sys.exit("The StatefulSet \\"qdrant\\" is invalid: spec: Forbidden")
elif "get" in args and "-f" in args:
    docs = [doc for doc in yaml.safe_load_all(open(args[args.index("-f") + 1])) if doc]
    docs = [doc for doc in docs if doc["kind"] + "/" + doc["metadata"]["name"] != os.environ.get("GONE")]
    for doc in docs:
        doc["status"] = {"observed": 1}
        if doc["kind"] == "Deployment" and os.environ.get("AGENT_IMAGE"):
            doc["spec"]["template"]["spec"]["containers"][0]["image"] = os.environ["AGENT_IMAGE"]
        if doc["kind"] == "StatefulSet" and doc["metadata"]["name"] == "qdrant" and os.environ.get("QDRANT_MEMORY"):
            doc["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"] = os.environ["QDRANT_MEMORY"]
    print(json.dumps({"kind": "List", "items": docs}, default=str))
elif os.path.exists(sys.argv[0] + ".release"):
    os.execv(sys.argv[0] + ".release", [sys.argv[0], *args])
'''
HELM_READS = '''#!/bin/sh
case "$1 $2" in
  'get metadata') printf '{"revision": 7, "status": "%s"}' "${HELM_STATUS:-deployed}"; exit 0 ;;
  'get manifest') cat "$STATE/$3.yaml"; exit 0 ;;
esac
exec "$0.render" "$@"
'''


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], env=GIT_ENV, capture_output=True, text=True, check=True).stdout.strip()


class Site:
    """A workspace, a settings project with one folder for namespace ns, and the namespace's state."""

    def __init__(self, base: Path) -> None:
        self.root, self.state = base / "workspace", base / "state"
        self.root.mkdir()
        self.state.mkdir()
        make_bin_tree(self.root, ["common.sh", "deploy.sh", "apply.sh", "drift.sh", "auto_deploy.sh", "compare.sh", "change_view.py"])
        copy_chart(self.root)
        for values in ("qdrant-openshift.values.yaml", "qdrant-operator-secret.values.yaml"):
            (self.root / "charts" / values).write_bytes((REPO / "charts" / values).read_bytes())
        (self.root / "images.txt").write_bytes((REPO / "images.txt").read_bytes())
        install_rendering_helm(self.root)
        (self.root / "bin/helm").rename(self.root / "bin/helm.render")
        write_stub(self.root / "bin/helm", HELM_READS)
        write_stub(self.root / "bin/skopeo", "#!/bin/sh\nexit 1\n")
        for name in ("kubectl", "oc"):
            write_client_stub(self.root / "bin" / name, CLIENT)
        for stage in ("validate", "deploy", "prove"):
            write_stub(self.root / f"scripts/airgap/{stage}.sh", f"""#!/bin/sh
echo {stage} >> "$STATE/stages"
[ "$STAGE_KILLS" != {stage} ] || {{ kill -TERM $PPID; sleep 1; }}
[ "$STAGE_FAILS" != {stage} ]
""")
        # The project as the site's GitLab holds it, and the bastion's checkout of it.
        self.project, self.settings = base / "project", base / "settings"
        folder = self.project / "gap/config/ns"
        folder.mkdir(parents=True)
        _git(self.project, "init", "-q", "-b", "main")
        (self.project / ".gitignore").write_text("*.env\n")
        (self.project / "gap/config/.gitignore").write_text("!*.env\n")
        (folder / "airgap.env").write_text(SETTINGS)
        (folder / "release").write_text(SHA + "\n")
        self.commit(self.project)
        _git(base, "clone", "-q", str(self.project), str(self.settings))
        self.folder = self.settings / "gap/config/ns"

    def commit(self, repository: Path) -> None:
        _git(repository, "add", "-A")
        _git(repository, "commit", "-q", "-m", "settings")

    @property
    def revision(self) -> str:
        return _git(self.settings, "log", "-1", "--format=%H", "--", "gap/config/ns")

    def set(self, line: str, *, root: Path | None = None) -> None:
        """One more setting, committed: in the checkout, or in the project itself (merged there)."""
        root = root or self.settings
        with (root / "gap/config/ns/airgap.env").open("a") as handle:
            handle.write(line + "\n")
        self.commit(root)

    def deployed(self) -> None:
        """The namespace runs exactly these settings: Helm's records are this render, with a real Secret."""
        assert self.run("apply.sh", "--show").returncode == 0
        for part, release in (("agent", "mainframe-rag"), ("qdrant", "qdrant")):
            docs = [doc for doc in yaml.safe_load_all((self.root / f"dist/apply/{part}-rendered.yaml").read_text()) if doc]
            for doc in docs:
                if doc["kind"] == "Secret":
                    doc["data"] = dict.fromkeys(doc["data"], SECRET)
            (self.state / f"{release}.yaml").write_text(yaml.safe_dump_all(docs))
        (self.state / "stages").unlink()
        (self.state / "client.log").unlink()

    def env(self, **extra: str) -> dict[str, str]:
        env = {"PATH": system_path(self.root / "bin"), "STATE": str(self.state), "STAGE_KILLS": "", "STAGE_FAILS": "",
               "AIRGAP_ENV": str(self.folder / "airgap.env"), "HOME": str(self.state), "GIT_CONFIG_GLOBAL": os.devnull, **extra}
        connected_checkout(env, set(extra))
        return env

    def run(self, script: str, *args: str, stdin=subprocess.DEVNULL, **extra: str):
        return subprocess.run(["sh", str(self.root / "scripts/airgap" / script), *args], env=self.env(**extra), cwd=self.root,
                              stdin=stdin, capture_output=True, text=True, check=False)

    def stages(self) -> list[str]:
        path = self.state / "stages"
        return path.read_text().split() if path.exists() else []

    def record(self) -> dict[str, str]:
        path = self.state / "record.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def lock(self) -> list[str]:
        path = self.root / "bin/kubectl.lock"
        return path.read_text().split() if path.exists() else []


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


def test_a_change_is_shown_then_deployed_proved_and_recorded(site: Site) -> None:
    site.deployed()
    site.set("QDRANT_MEMORY_LIMIT=48Gi")
    shown = site.run("apply.sh", "--show", QDRANT_MEMORY="40Gi")
    assert shown.returncode == 0, shown.stderr
    memory = "StatefulSet/qdrant spec.template.spec.containers[qdrant].resources.limits.memory: "
    assert f"~ {memory}32Gi -> 48Gi" in shown.stdout
    assert f"! {memory}recorded 32Gi, live 40Gi" in shown.stdout
    assert "agent: no change" in shown.stdout
    # Looking changes nothing and takes no lock.
    assert (site.stages(), site.record(), site.lock()) == (["validate"], {}, [])
    done = site.run("apply.sh", "--confirm", site.revision)
    assert done.returncode == 0, done.stderr
    assert site.stages() == ["validate", "validate", "deploy", "prove"]
    record = site.record()
    assert record["last-try"] == record["last-proof"]
    assert record["last-proof"].endswith(f" state=proved release={SHA} settings={site.revision}")
    assert site.lock() == ["take", "release"]
    assert done.stdout.splitlines()[-1] == f"APPLIED AND PROVED release={SHA} settings={site.revision} namespace=ns"
    # No Secret value on the screen or in a file.
    kept = "".join(path.read_text() for path in (site.root / "dist/apply").rglob("*") if path.is_file())
    for text in (shown.stdout, shown.stderr, done.stdout, done.stderr, kept):
        assert SECRET not in text


def _uncommitted(site: Site) -> None:
    (site.folder / "airgap.env").write_text(SETTINGS + "RRF_K=61\n")


def _hidden_from_status(site: Site) -> None:
    _uncommitted(site)
    _git(site.settings, "update-index", "--assume-unchanged", "gap/config/ns/airgap.env")


def _ignored(site: Site) -> None:
    _git(site.settings, "rm", "-q", "--cached", "gap/config/.gitignore", "gap/config/ns/airgap.env")
    (site.settings / "gap/config/.gitignore").unlink()
    _git(site.settings, "commit", "-q", "-m", "x")


def _no_release(site: Site) -> None:
    (site.folder / "release").unlink()
    site.commit(site.settings)


@pytest.mark.parametrize(("prepare", "args", "env", "said"), [
    (_uncommitted, [], {}, "E_SETTINGS_UNCOMMITTED: the folder"),
    (_hidden_from_status, [], {}, "E_SETTINGS_UNCOMMITTED: the folder"),
    (_ignored, [], {}, "is not committed. git ignores *.env by default"),
    (_no_release, [], {}, "release is missing: one line, the release commit"),
    (None, ["--confirm", "0" * 40], {}, "E_CONFIRM: --confirm names another revision"),
    (None, [], {}, "E_APPLY_NOBODY: there is no terminal to ask on"),
    (None, ["--confirm", "HEAD"], {"ARGOCD_PROJECT": "p"}, "E_APPLY_ARGOCD"),
    (None, ["--confirm", "HEAD"], {"LAYOUT": "LIVE gen1 0123456789abcdef\nLAYOUT rules_changed"}, "E_RULES_CHANGED"),
    (None, ["--confirm", "HEAD"], {"LOCK_HELD": "airgap:deploy|ann|elsewhere|7|2026-01-02T03:04:05Z"}, "E_CHANGE_RUNNING"),
    (None, ["--confirm", "HEAD"], {"STAGE_FAILS": "validate"}, ""),
    (None, ["--confirm", "HEAD"], {"CLIENT_FAILS": "patch configmap"}, "E_RECORD: cannot write"),
], ids=["uncommitted", "hidden", "ignored", "no-release", "another-revision", "nobody", "argocd", "index", "lock", "validate", "record"])
def test_apply_refuses_before_the_deploy(site: Site, prepare, args, env, said) -> None:
    if prepare:
        prepare(site)
    result = site.run("apply.sh", *[site.revision if arg == "HEAD" else arg for arg in args], **env)
    assert result.returncode != 0
    assert said in result.stderr
    assert "deploy" not in site.stages()
    assert "last-try" not in site.record()


@pytest.mark.parametrize(("typed", "deployed"), [("ns\n", True), ("yes\n", False)])
def test_a_person_confirms_with_the_name_of_the_namespace(site: Site, typed: str, deployed: bool) -> None:
    keyboard, terminal = pty.openpty()
    os.write(keyboard, typed.encode())
    try:
        result = site.run("apply.sh", stdin=terminal)
    finally:
        os.close(keyboard)
        os.close(terminal)
    assert (result.returncode == 0) is deployed, result.stderr
    assert ("deploy" in site.stages()) is deployed


@pytest.mark.parametrize(("env", "state"), [
    ({"STAGE_FAILS": "deploy"}, "deploy-failed"), ({"STAGE_FAILS": "prove"}, "not-proved"), ({"STAGE_KILLS": "prove"}, "proving"),
], ids=["deploy-fails", "prove-fails", "cut-off-between-them"])
def test_a_run_that_did_not_end_with_a_proof_is_named_by_the_next_one(site: Site, env, state) -> None:
    broken = site.run("apply.sh", "--confirm", site.revision, **env)
    assert broken.returncode != 0
    assert "APPLIED AND PROVED" not in broken.stdout
    assert f" state={state} " in site.record()["last-try"] and "last-proof" not in site.record()
    assert site.lock() == ["take", "release"]
    again = site.run("apply.sh", "--confirm", site.revision)
    assert again.returncode == 0, again.stderr
    assert "==> The last run did not end with a proof: time=" in again.stdout and f"state={state}" in again.stdout
    assert " state=proved " in site.record()["last-try"]


@pytest.mark.parametrize(("env", "setting", "code", "said"), [
    ({}, "", 0, "NO DRIFT namespace=ns"),
    # The same amount in another spelling is no difference.
    ({"QDRANT_MEMORY": "32768Mi"}, "", 0, "NO DRIFT namespace=ns"),
    ({"QDRANT_MEMORY": "64Gi"}, "", 1, "resources.limits.memory: recorded 32Gi, live 64Gi"),
    ({"GONE": "Service/rag-agent"}, "", 1, "! Service/rag-agent is missing"),
    ({}, "RRF_K=61", 1, "env[RRF_K].value: "),
    ({"LAYOUT": "LIVE gen1 0123456789abcdef\nLAYOUT rules_changed"}, "", 1, "built under other extraction rules"),
    ({"LAYOUT": ""}, "", 2, "NOT COMPARED: stopped at the index"),
    ({"CLIENT_FAILS": "get -f"}, "", 2, "NOT COMPARED: stopped at the live objects"),
    ({"CLIENT_FAILS": "owner=helm"}, "", 2, "NOT COMPARED: stopped at the images, the charts or Helm's record"),
    ({"CLIENT_FAILS": "rosetta-change-record"}, "", 2, "NOT COMPARED: stopped at the last proof"),
    ({"LOCK_HELD": "airgap:deploy since now"}, "", 2, "NOT COMPARED: stopped at a running change"),
    ({}, "$(id)", 2, "NOT COMPARED: stopped at the inputs"),
], ids=["same", "same-amount", "by-hand", "missing", "not-deployed", "index", "index-unread", "live-unread", "helm-unread",
        "record-unread", "change-running", "settings-unread"])
def test_the_drift_check_tells_same_from_different_from_not_compared(site: Site, env, setting, code, said) -> None:
    site.deployed()
    if setting:
        site.set(setting)
    result = site.run("drift.sh", **env)
    assert result.returncode == code, result.stdout + result.stderr
    assert said in result.stdout + result.stderr
    assert ("NO DRIFT" in result.stdout) is (code == 0)
    assert SECRET not in result.stdout + result.stderr
    # Read-only: the client was asked to get, and to run the index check in the agent pod.
    log = site.state / "client.log"
    calls = log.read_text().splitlines() if log.exists() else []
    assert all(call.startswith(("-n ns get ", "-n ns exec -i deploy/rag-agent -- python3 -c ")) for call in calls), calls
    assert site.stages() == [] and site.lock() == [] and site.record() == {}


def test_settings_from_the_shell_are_refused_by_name_before_any_change(site: Site) -> None:
    _automatic(site)
    for script, *args in (["apply.sh", "--confirm", site.revision], ["apply.sh", "--show"], ["drift.sh"], ["auto_deploy.sh"]):
        refused = site.run(script, *args, RRF_K="77", AGENT_MEMORY_LIMIT="9Gi", AUTO_DEPLOY_NAMESPACE="ns")
        assert refused.returncode != 0
        assert "E_SETTINGS_SHELL: the shell sets AGENT_MEMORY_LIMIT RRF_K, which" in refused.stderr
        assert "77" not in refused.stderr and "9Gi" not in refused.stderr
    assert site.stages() == [] and site.record() == {} and site.lock() == []
    # What only the shell may set stays allowed.
    assert site.run("apply.sh", "--show", SKOPEO_ARGS="--retry-times 3", KC="kubectl").returncode == 0


def test_the_revision_counts_the_content_of_every_file_that_a_key_names(site: Site, tmp_path: Path, monkeypatch) -> None:
    keys = config_tool.file_keys()
    assert {"SPLUNK_GATEWAY_CONFIG_FILE", "GITLAB_GATEWAY_CA_FILE", "LLM_MODELS_FILE", "LIMITS_FILE", "SITE_MAP_FILE", "ZOS_SYSTEMS_FILE",
            "ZOS_FTP_CA_FILE", "OPENWEBUI_IDP_CA_FILE", "QDRANT_EXTRA_VALUES"} <= set(keys)
    # A key of the registry that looks like a path is counted, or it is one that no deploy reads.
    paths = {entry.name for entry in operator_keys.OPERATOR_KEYS if entry.key_type == "path" or re.search(r"_FILES?(_|$)", entry.name)}
    assert paths == {*keys, *config_tool.NO_DEPLOY_PATHS, "AIRGAP_ENV", "AIRGAP_BUNDLE_DIR", "SNEAKERNET_TRUSTED_PUB",
                     "SNEAKERNET_GAP_TRUSTED_PUB"}
    folder, workspace = tmp_path / "folder", tmp_path / "here"
    folder.mkdir()
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    assert config_tool.named_files(folder, {}) == ""
    for key in keys:
        seen = {config_tool.named_files(folder, {key: "named"})}
        for place in (folder, workspace):
            for text in ("one", "two"):
                (place / "named").write_text(text)
                seen.add(config_tool.named_files(folder, {key: "named"}))
            (place / "named").unlink()
        assert len(seen) == 5, key
    # The whole way, with a file in the workspace: a revision from before the change confirms nothing.
    monkeypatch.undo()
    values = site.root / "extra.yaml"
    values.write_text("podLabels: {a: one}\n")
    site.set("QDRANT_EXTRA_VALUES=extra.yaml")
    shown = site.run("apply.sh", "--show")
    assert shown.returncode == 0, shown.stderr
    before = shown.stdout.rsplit("--confirm ", 1)[1].strip()
    assert before.startswith(site.revision + "+")
    values.write_text("podLabels: {a: two}\n")
    late = site.run("apply.sh", "--confirm", before)
    assert late.returncode != 0 and "E_CONFIRM" in late.stderr and "deploy" not in site.stages()
    values.write_text("podLabels: {a: one}\n")
    assert site.run("apply.sh", "--confirm", before).returncode == 0
    assert site.record()["last-proof"].endswith(f" settings={before}")


def test_the_revision_of_settings_outside_git_covers_the_files_beside_them(site: Site, tmp_path: Path) -> None:
    own = tmp_path / "own"
    own.mkdir()
    (own / "airgap.env").write_text(SETTINGS + "LIMITS_FILE=limits.yaml\n")
    limits = own / "limits.yaml"
    limits.write_text("deploy:\n  rollout_wait_s: 900\n")
    site.deployed()
    shown = site.run("apply.sh", "--show", AIRGAP_ENV=str(own / "airgap.env"))
    assert shown.returncode == 0, shown.stderr
    revision = next(word for word in shown.stdout.split() if word.startswith("file-")).rstrip(",")
    limits.write_text("deploy:\n  rollout_wait_s: 1200\n")
    late = site.run("apply.sh", "--confirm", revision, AIRGAP_ENV=str(own / "airgap.env"))
    assert late.returncode != 0 and "E_CONFIRM" in late.stderr and "deploy" not in site.stages(), late.stderr
    limits.write_text("deploy:\n  rollout_wait_s: 900\n")
    same = site.run("apply.sh", "--confirm", revision, AIRGAP_ENV=str(own / "airgap.env"))
    assert same.returncode == 0 and "deploy" in site.stages(), same.stderr


# Helm keeps what an upgrade renders, as the record that a later comparison reads.
HELM_RECORDS = HELM_READS.replace('exec "$0.render"', '''case "$1" in upgrade)
  shift 2; name=$1; chart=$2; shift 2
  exec "$0.render" template "$name" "$chart" "$@" > "$STATE/$name.yaml" ;;
esac
exec "$0.render"''')


def test_after_the_deploy_of_a_packed_release_nothing_is_left_to_change(site: Site) -> None:
    """The real deploy.sh, a signed MANIFEST and a loaded registry: the record holds image digests, and the
    comparisons look for the same ones. One real change of each kind is still found."""
    tree = (site.root, site.state / "client.log")
    chart = next((site.root / "charts").glob("qdrant-*.tgz"))
    packed._manifest(tree, sha256_bytes(chart.read_bytes()), sha=SHA)
    digests = {role: packed._put_registry(tree, role, packed._image_manifest(role)) for role in packed.ROLE_REFS}
    (site.root / "registry" / f"reg.internal_rosetta-agent_{packed.IMAGE_SHA}.raw").rename(
        site.root / "registry" / f"reg.internal_rosetta-agent_{SHA}.raw")
    packed._write_pods(tree, digests)
    write_stub(site.root / "bin/skopeo", packed.STUB_SKOPEO)
    write_stub(site.root / "bin/helm", HELM_RECORDS)
    # What a real deploy reads besides, answered as in its own suite.
    for name in ("kubectl", "oc"):
        write_stub(site.root / f"bin/{name}.rest.release", packed.STUB_BIN.format())
    (site.root / "scripts/airgap/deploy.sh").write_bytes((REPO / "scripts/airgap/deploy.sh").read_bytes())
    release = {"SKOPEO_REGISTRY": str(site.root / "registry"), "HELM_LOG": str(site.state / "helm.log"),
               "SNEAKERNET_TRUSTED_PUB": str(release_anchor()), "PODS_FILE": str(site.root / "pods.json")}

    def look(script: str, *args: str, **env: str):
        return site.run(script, *args, **release, **env)

    done = look("apply.sh", "--confirm", site.revision)
    assert done.returncode == 0, done.stdout + done.stderr
    image = f"reg.internal/rosetta-agent@{digests['agent']}"
    assert image in (site.state / "mainframe-rag.yaml").read_text()
    shown = look("apply.sh", "--show")
    assert shown.returncode == 0, shown.stderr
    assert "agent: no change" in shown.stdout and "qdrant: no change" in shown.stdout
    same = look("drift.sh")
    assert same.returncode == 0, same.stdout + same.stderr
    for env, said in (({"AGENT_IMAGE": f"reg.internal/rosetta-agent:{SHA}"}, f"image: recorded {image[:80]}"),
                      ({"QDRANT_MEMORY": "64Gi"}, "resources.limits.memory: recorded 32Gi, live 64Gi"),
                      ({"GONE": "Service/rag-agent"}, "! Service/rag-agent is missing")):
        by_hand = look("drift.sh", **env)
        assert by_hand.returncode == 1 and said in by_hand.stdout, by_hand.stdout + by_hand.stderr
    site.set("RRF_K=61")
    setting = look("drift.sh")
    assert setting.returncode == 1 and "env[RRF_K].value: " in setting.stdout and ".image: " not in setting.stdout
    # Another image under the release's tag is no comparison at all.
    (site.root / "registry" / f"reg.internal_rosetta-agent_{SHA}.raw").write_bytes(packed._image_manifest("agent", config="sha256:" + "0" * 64))
    swapped = look("drift.sh")
    assert swapped.returncode == 2 and "is not the packed image" in swapped.stderr


def _automatic(site: Site, **mark: str) -> None:
    """The site's marks: the file in the project (merged there); the bastion's variable comes with each run."""
    lines = {"namespace": "ns", "merging": "maintainers only, checked by ann on 2026-01-02", **mark}
    (site.project / "gap/config/ns/auto-deploy").write_text("".join(f"{k}={v}\n" for k, v in lines.items() if v))
    site.commit(site.project)


def test_the_automatic_deploy_takes_merged_settings_once_and_stops_at_the_first_failure(site: Site) -> None:
    site.deployed()
    _automatic(site)

    def look(**env: str):
        return site.run("auto_deploy.sh", AUTO_DEPLOY_NAMESPACE="ns", **env)

    assert "E_AUTO_FIRST" in look().stderr
    assert site.run("apply.sh", "--confirm", site.revision).returncode == 0
    (site.state / "stages").unlink()
    same = look()
    assert (same.returncode, site.stages()) == (0, []), same.stderr
    assert " result=nothing-new " in site.record()["last-auto"]
    assert "Merging into main, as the site wrote it: maintainers only, checked by ann" in site.run("drift.sh").stdout
    # Merged: waits for a running ingest, then deploys and proves.
    site.set("RRF_K=61", root=site.project)
    assert look(INGEST_JOB="0a1b-2c||").returncode == 0 and " result=waiting " in site.record()["last-auto"]
    merged = look()
    assert merged.returncode == 0, merged.stderr
    assert site.stages() == ["validate", "deploy", "prove"]
    assert site.revision == _git(site.project, "rev-parse", "HEAD") and site.revision in site.record()["last-proof"]
    # A change of Qdrant is a person's: refused once, and nothing is tried again, whatever is merged next.
    site.set("QDRANT_MEMORY_LIMIT=48Gi", root=site.project)
    assert "E_UNATTENDED_QDRANT" in look().stderr
    site.set("RRF_K=62", root=site.project)
    before = site.stages()
    assert "E_AUTO_STOPPED" in look().stderr
    assert site.stages() == before and before.count("deploy") == 1


def test_the_automatic_deploy_takes_a_named_file_only_from_the_merged_folder(site: Site) -> None:
    outside = site.root / "extra.yaml"
    outside.write_text("# one\n")
    _automatic(site)
    site.set(f"QDRANT_EXTRA_VALUES={outside}", root=site.project)
    _git(site.settings, "pull", "-q", "--ff-only")
    site.deployed()
    shown = site.run("apply.sh", "--show")
    assert site.run("apply.sh", "--confirm", shown.stdout.rsplit("--confirm ", 1)[1].strip()).returncode == 0
    (site.state / "stages").unlink()

    def stops() -> None:
        (site.state / "client.log").unlink(missing_ok=True)
        result = site.run("auto_deploy.sh", AUTO_DEPLOY_NAMESPACE="ns")
        assert result.returncode != 0 and "E_AUTO_FILES: a file named by QDRANT_EXTRA_VALUES is not" in result.stderr, result.stderr
        assert "secret-word" not in result.stdout + result.stderr
        assert site.stages() == [] and not (site.state / "client.log").exists()

    outside.write_text("# secret-word\n")
    stops()
    # A link in the folder that leads out of it, merged as it is.
    link = site.project / "gap/config/ns/extra.yaml"
    link.symlink_to(outside)
    site.set(f"QDRANT_EXTRA_VALUES={site.folder}/extra.yaml", root=site.project)
    stops()
    # The same content as a file of the folder, merged.
    link.unlink()
    link.write_bytes(outside.read_bytes())
    site.commit(site.project)
    merged = site.run("auto_deploy.sh", AUTO_DEPLOY_NAMESPACE="ns")
    assert merged.returncode == 0, merged.stderr
    assert site.stages() == ["validate", "deploy", "prove"]


@pytest.mark.parametrize(("other", "env", "said"), [
    ("proof", {}, "E_UNATTENDED_RELEASE: the last proof here is not for release"),
    ("images", {}, "E_UNATTENDED_RELEASE: the namespace was last deployed with other images"),
    ("", {"QDRANT_MEMORY": "40Gi"}, "E_UNATTENDED_QDRANT"),
    ("", {"GONE": "Service/qdrant"}, "E_UNATTENDED_QDRANT"),
    ("", {"HELM_STATUS": "failed"}, "E_UNATTENDED_RECORD"),
], ids=["proved-another-release", "deployed-another-release", "live-qdrant-changed", "live-qdrant-missing", "deploy-incomplete"])
def test_the_automatic_deploy_leaves_a_release_and_a_changed_qdrant_to_a_person(site: Site, other, env, said) -> None:
    site.deployed()
    _automatic(site)
    assert site.run("apply.sh", "--confirm", site.revision).returncode == 0
    if other == "proof":
        record = site.state / "record.json"
        record.write_text(record.read_text().replace(SHA, "e" * 40))
    if other == "images":
        agent = site.state / "mainframe-rag.yaml"
        agent.write_text(agent.read_text().replace(f"rosetta-agent:{SHA}", "rosetta-agent:" + "e" * 40))
    (site.state / "stages").unlink()
    site.set("RRF_K=61", root=site.project)
    stopped = site.run("auto_deploy.sh", AUTO_DEPLOY_NAMESPACE="ns", **env)
    assert stopped.returncode != 0 and said in stopped.stderr, stopped.stderr
    assert "deploy" not in site.stages() and " result=stopped " in site.record()["last-auto"]
    assert "E_AUTO_STOPPED" in site.run("auto_deploy.sh", AUTO_DEPLOY_NAMESPACE="ns").stderr
    assert "deploy" not in site.stages()


@pytest.mark.parametrize(("mark", "env", "said"), [
    ({}, {"AUTO_DEPLOY_NAMESPACE": ""}, "E_AUTO_OFF: automatic deploy is off"),
    ({"namespace": ""}, {}, "auto-deploy does not name namespace ns"),
    ({"namespace": "production"}, {}, "auto-deploy does not name namespace ns"),
    ({"merging": ""}, {}, "E_AUTO_MERGING"),
    ({"namespace": "other"}, {"AUTO_DEPLOY_NAMESPACE": "other"}, "E_AUTO_OFF: the settings are for namespace ns, not for other"),
    ({}, {"local": "1"}, "E_AUTO_BRANCH: the checkout is not the merged main branch"),
], ids=["no-bastion-mark", "no-git-mark", "another-namespace", "merging-not-confirmed", "settings-of-another", "local-commit"])
def test_the_automatic_deploy_is_off_without_both_marks_and_the_merged_branch(site: Site, mark, env, said) -> None:
    _automatic(site, **mark)
    if env.pop("local", ""):
        site.set("RRF_K=61")
    result = site.run("auto_deploy.sh", **{"AUTO_DEPLOY_NAMESPACE": "ns", **env})
    assert result.returncode != 0 and said in result.stderr
    assert site.stages() == [] and site.record() == {}


def test_a_value_that_may_be_a_credential_is_never_shown_and_a_removal_is_named() -> None:
    from scripts.airgap import change_view

    def pod(env: list[dict]) -> dict:
        return {("Deployment", "a"): {"kind": "Deployment", "metadata": {"name": "a"},
                                      "spec": {"containers": [{"name": "c", "env": env}]}}}

    old = pod([{"name": "X_API_KEY", "value": "k1"}, {"name": "URL", "value": "http://u:p1@h/"}, {"name": "N", "value": "1"}])
    new = pod([{"name": "N", "value": "2"}, {"name": "X_API_KEY", "value": "k2"}, {"name": "URL", "value": "http://u:p2@h/x"}])
    old[("Secret", "s")] = {"kind": "Secret", "metadata": {"name": "s"}, "data": {"a": "djE="}}
    new[("Secret", "s")] = {"kind": "Secret", "metadata": {"name": "s"}, "data": {"a": "djI=", "b": "djM="}}
    old[("Route", "r")] = {"kind": "Route", "metadata": {"name": "r"}}
    assert change_view.changes(old, new) == [
        "~ Deployment/a spec.containers[c].env[N].value: 1 -> 2",
        "~ Deployment/a spec.containers[c].env[URL].value: http://***@h/ -> http://***@h/x",
        "~ Deployment/a spec.containers[c].env[X_API_KEY].value: (not shown) -> (not shown)",
        "- Route/r (removed from the namespace)",
        "~ Secret/s data.b: (absent) -> (not shown)",
    ]
