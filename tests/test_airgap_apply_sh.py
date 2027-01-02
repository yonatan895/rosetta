"""apply.sh, drift.sh and auto_deploy.sh: what a change does to a namespace is shown before it is made,
recorded after it, and compared afterwards without changing anything.

The real scripts, mapper and Helm render run over a real settings repository. validate.sh, deploy.sh and
prove.sh are stand-ins that record that they ran (their own suites cover them); the client is a stand-in
that keeps the record ConfigMap and serves what Helm recorded as the live objects.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pty
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from scripts.airgap import change_view, config_tool, env_file, operator_keys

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
from tests.test_airgap_generations_sh import in_turn, keep_python_answers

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
           "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.environ["GIT_CONFIG_SYSTEM"]}

# The namespace: its change record (each patch as it was sent), Helm's records and the index.
CLIENT = r'''#!/bin/sh
printf '%s\n' "$*" >> "$STATE/client.log"
case "$*" in *"${CLIENT_FAILS:-@}"*) echo "connection refused" >&2; exit 1 ;; esac
case "$*" in
  *' create configmap rosetta-change-record') : > "$STATE/record" ;;
  *' patch configmap rosetta-change-record '*)
    [ -e "$STATE/record" ] || exit 1
    for sent in "$@"; do :; done
    printf '%s\n' "$sent" >> "$STATE/record" ;;
  *' get configmap rosetta-change-record '*)
    [ -e "$STATE/record" ] || exit 0
    case "$*" in *' -o name') echo configmap/rosetta-change-record; exit 0 ;; esac
    all=$*; key=${all##*.data.}
    sed -n "s/.*\"${key%\}}\":\"\([^\"]*\)\".*/\1/p" "$STATE/record" | tail -n 1 ;;
  *owner=helm,name=*)
    all=$*; release=${all#*owner=helm,name=}
    if [ -e "$STATE/recorded.sed" ] || [ -e "$STATE/${release%% *}.yaml" ]; then echo secret/record; fi ;;
  *' get statefulset/qdrant '*) echo statefulset.apps/qdrant ;;
  *' get job ingest '*) printf %s "${INGEST_JOB:-}" ;;
  *' exec -i deploy/rag-agent '*) cat > /dev/null; printf '%s\n' "${LAYOUT-LAYOUT ok}" ;;
  *' --dry-run=server '*) ;;
  *' get -f '*) exec python3 -I "$0.live" "$5" "${GONE:-}" "${AGENT_IMAGE:-}" "${QDRANT_MEMORY:-}" ;;
  *) [ ! -e "$0.release" ] || exec "$0.release" "$@" ;;
esac
'''
# The live objects are the ones asked for, with what was changed by hand.
LIVE = '''import json, sys
import yaml
_, manifest, gone, agent_image, qdrant_memory = sys.argv
docs = [doc for doc in yaml.safe_load_all(open(manifest)) if doc and doc["kind"] + "/" + doc["metadata"]["name"] != gone]
for doc in docs:
    doc["status"] = {"observed": 1}
    if doc["kind"] == "Deployment" and agent_image:
        doc["spec"]["template"]["spec"]["containers"][0]["image"] = agent_image
    if doc["kind"] == "StatefulSet" and doc["metadata"]["name"] == "qdrant" and qdrant_memory:
        doc["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"] = qdrant_memory
print(json.dumps({"kind": "List", "items": docs}, default=str))
'''
# Helm's record of a release: what an upgrade rendered; without one what this run has just rendered, as
# recorded.sed says it differs (Site.deployed).
HELM = r'''#!/bin/sh
case "$1 $2" in
  'get metadata') printf '{"revision": 7, "status": "%s"}' "${HELM_STATUS:-deployed}"; exit 0 ;;
  'get manifest')
    [ ! -e "$STATE/$3.yaml" ] || exec cat "$STATE/$3.yaml"
    [ "$3" = qdrant ] && part=qdrant || part=agent
    exec sed -f "$STATE/recorded.sed" "$(ls -t dist/*/$part-rendered.yaml | head -n 1)" ;;
  'upgrade -'*)
    name=$3; chart=$4; shift 4
    exec "$0.render" template "$name" "$chart" "$@" > "$STATE/$name.yaml" ;;
esac
exec "$0.render" "$@"
'''


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], env=GIT_ENV, capture_output=True, text=True, check=True).stdout.strip()


class Site:
    """A workspace, a settings project with one folder for namespace ns, and the namespace's state."""

    def __init__(self, base: Path) -> None:
        self.root, self.state, self.project, self.settings = (base / name for name in ("workspace", "state", "project", "settings"))
        self.root.mkdir()
        self.state.mkdir()
        make_bin_tree(self.root, ["common.sh", "deploy.sh", "apply.sh", "drift.sh", "auto_deploy.sh", "compare.sh", "change_view.py"])
        copy_chart(self.root)
        for values in ("qdrant-openshift.values.yaml", "qdrant-operator-secret.values.yaml"):
            (self.root / "charts" / values).write_bytes((REPO / "charts" / values).read_bytes())
        (self.root / "images.txt").write_bytes((REPO / "images.txt").read_bytes())
        install_rendering_helm(self.root)
        (self.root / "bin/helm").rename(self.root / "bin/helm.render")
        write_stub(self.root / "bin/helm", HELM)
        write_stub(self.root / "bin/skopeo", "#!/bin/sh\nexit 1\n")
        for name in ("kubectl", "oc"):
            write_client_stub(self.root / "bin" / name, CLIENT)
            (self.root / "bin" / f"{name}.rest.live").write_text(LIVE)
        for stage in ("validate", "deploy", "prove"):
            write_stub(self.root / f"scripts/airgap/{stage}.sh", f"""#!/bin/sh
echo {stage} >> "$STATE/stages"
[ "$STAGE_KILLS" != {stage} ] || kill -TERM $PPID
[ "$STAGE_FAILS" != {stage} ]
""")
        keep_python_answers(self.root, CLIENT + HELM + "$STAGE_KILLS $STAGE_FAILS")
        # The bastion's checkout of the settings project.
        self.folder = self.settings / "gap/config/ns"
        self.folder.mkdir(parents=True)
        _git(self.settings, "init", "-q", "-b", "main")
        (self.settings / ".gitignore").write_text("*.env\n")
        (self.settings / "gap/config/.gitignore").write_text("!*.env\n")
        (self.folder / "airgap.env").write_text(SETTINGS)
        (self.folder / "release").write_text(SHA + "\n")
        self.commit(self.settings)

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

    def deployed(self, but: str = "") -> None:
        """The namespace runs exactly these settings, or BUT (a sed script) made of them. The keys of Qdrant
        are the cluster's own: every render makes new ones."""
        (self.state / "recorded.sed").write_text(
            r"/^kind: Secret$/,/^---$/s/^\(  [a-z.-]*\(key\|yaml\)\): .*/\1: " + SECRET + "/\n"
            r"s/\(checksum\/secret: \).*/\1of-the-cluster/" + f"\n{but}\n")

    def proved(self, release: str = SHA) -> None:
        """The record that a person's run of apply.sh leaves."""
        line = f"time=2026-01-02T03:04:05Z state=proved release={release} settings={self.revision}"
        (self.state / "record").write_text(json.dumps({"data": {"last-try": line, "last-proof": line}}, separators=(",", ":")) + "\n")

    def run(self, script: str, *args: str, stdin=subprocess.DEVNULL, **extra: str):
        env = {"PATH": system_path(self.root / "bin"), "STATE": str(self.state), "STAGE_KILLS": "", "STAGE_FAILS": "",
               "AIRGAP_ENV": str(self.folder / "airgap.env"), "HOME": str(self.state), "GIT_CONFIG_GLOBAL": os.devnull, **extra}
        connected_checkout(env, set(extra))
        return subprocess.run(["sh", str(self.root / "scripts/airgap" / script), *args], env=env, cwd=self.root,
                              stdin=stdin, capture_output=True, text=True, check=False)

    def stages(self) -> list[str]:
        path = self.state / "stages"
        return path.read_text().split() if path.exists() else []

    def calls(self) -> list[str]:
        path = self.state / "client.log"
        return path.read_text().splitlines() if path.exists() else []

    def record(self) -> dict[str, str]:
        path = self.state / "record"
        found: dict[str, str] = {}
        for patch in path.read_text().splitlines() if path.exists() else ():
            found.update(json.loads(patch)["data"])
        return found

    def lock(self) -> list[str]:
        path = self.root / "bin/kubectl.lock"
        return path.read_text().split() if path.exists() else []


@contextlib.contextmanager
def _a_site(base: Path):
    yield Site(base)


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


def test_a_change_is_shown_and_a_person_confirms_it_with_the_name_of_the_namespace(site: Site) -> None:
    site.deployed(but="s/memory: 48Gi/memory: 32Gi/")
    site.set("QDRANT_MEMORY_LIMIT=48Gi")
    # What only the shell may set is no setting.
    shown = site.run("apply.sh", "--show", QDRANT_MEMORY="40Gi", SKOPEO_ARGS="--retry-times 3", KC="kubectl")
    assert shown.returncode == 0, shown.stderr
    memory = "StatefulSet/qdrant spec.template.spec.containers[qdrant].resources.limits.memory: "
    assert f"~ {memory}32Gi -> 48Gi" in shown.stdout
    assert f"! {memory}recorded 32Gi, live 40Gi" in shown.stdout
    assert "agent: no change" in shown.stdout
    assert shown.stdout.splitlines()[-1].endswith(f"apply.sh --confirm {site.revision}")
    assert (site.stages(), site.record(), site.lock()) == (["validate"], {}, [])
    _no_secret(site, shown)
    for typed, said in (("yes\n", "not confirmed. Nothing was changed"),
                        # Past the question; and a result that could not be recorded later stops the run now.
                        ("ns\n", "E_RECORD: cannot write ConfigMap")):
        keyboard, terminal = pty.openpty()
        os.write(keyboard, typed.encode())
        try:
            result = site.run("apply.sh", stdin=terminal, CLIENT_FAILS="patch configmap")
        finally:
            os.close(keyboard)
            os.close(terminal)
        assert result.returncode != 0
        assert said in result.stderr
        assert "deploy" not in site.stages()


def _no_secret(site: Site, *results) -> None:
    kept = "".join(path.read_text() for path in (site.root / "dist/apply").rglob("*") if path.is_file())
    for text in (kept, *(text for result in results for text in (result.stdout, result.stderr))):
        assert SECRET not in text


def test_a_run_that_did_not_end_with_a_proof_is_named_by_the_next_one(site: Site) -> None:
    """Four runs, each on what the one before it left: a failed deploy, a failed proof, a run cut off before its proof, a proof."""
    site.deployed()

    def run(state: str, **env: str):
        before = site.record().get("last-try", "")
        result = site.run("apply.sh", "--confirm", site.revision, **env)
        assert f" state={state} " in site.record()["last-try"], result.stderr
        assert site.lock()[-2:] == ["take", "release"]
        if before:
            assert f"==> The last run did not end with a proof: {before}" in result.stdout
        return result

    for state, env in (("deploy-failed", {"STAGE_FAILS": "deploy"}), ("not-proved", {"STAGE_FAILS": "prove"}), ("proving", {"STAGE_KILLS": "prove"})):
        broken = run(state, **env)
        assert broken.returncode != 0
        assert "APPLIED AND PROVED" not in broken.stdout and "last-proof" not in site.record()
    (site.state / "stages").unlink()
    done = run("proved")
    assert done.returncode == 0, done.stderr
    assert site.stages() == ["validate", "deploy", "prove"]
    record = site.record()
    assert record["last-try"] == record["last-proof"]
    assert record["last-proof"].endswith(f" state=proved release={SHA} settings={site.revision}")
    assert done.stdout.splitlines()[-1] == f"APPLIED AND PROVED release={SHA} settings={site.revision} namespace=ns"
    _no_secret(site, done)


UNATTENDED = ["--confirm", "HEAD", "--unattended"]


@in_turn(_a_site, ("args", "env", "said", "release", "record"), [
    (["--confirm", "HEAD"], {"uncommitted": "1"}, "E_SETTINGS_UNCOMMITTED: the folder", "", ""),
    (["--confirm", "0" * 40], {}, "E_CONFIRM: --confirm names another revision", "", ""),
    ([], {}, "E_APPLY_NOBODY: there is no terminal to ask on", "", ""),
    (["--confirm", "HEAD"], {"LAYOUT": "LIVE gen1 0123456789abcdef\nLAYOUT rules_changed"}, "E_RULES_CHANGED", "", ""),
    (["--confirm", "HEAD"], {"LOCK_HELD": "airgap:deploy|ann|elsewhere|7|2026-01-02T03:04:05Z"}, "E_CHANGE_RUNNING", "", ""),
    (["--confirm", "HEAD"], {"STAGE_FAILS": "validate"}, "", "", ""),
    # The run that auto_deploy.sh starts, beside a proof of RELEASE and a namespace that differs by RECORD. What auto_deploy.sh
    # does after a refusal is claimed by test_the_automatic_deploy_takes_merged_settings_once_and_stops_at_the_first_failure.
    (UNATTENDED, {}, "E_UNATTENDED_RELEASE: the last proof here is not for release", "e" * 40, ""),
    (UNATTENDED, {}, "E_UNATTENDED_RELEASE: the namespace was last deployed with other images", SHA,
     f"s/rosetta-agent:{SHA}/rosetta-agent:{'e' * 40}/"),
    (UNATTENDED, {"QDRANT_MEMORY": "40Gi"}, "E_UNATTENDED_QDRANT", SHA, ""),
    (UNATTENDED, {"HELM_STATUS": "failed"}, "E_UNATTENDED_RECORD", SHA, ""),
], ids=["uncommitted", "another-revision", "nobody", "index", "lock", "validate", "proved-another-release", "deployed-another-release",
        "live-qdrant-changed", "deploy-incomplete"])
def test_apply_refuses_before_the_deploy(site: Site, args, env, said, release, record) -> None:
    if release:
        site.deployed(but=record)
        site.proved(release)
    before = site.record()
    args = [site.revision if arg == "HEAD" else arg for arg in args]
    if env.get("uncommitted"):
        (site.folder / "airgap.env").write_text(SETTINGS + "RRF_K=61\n")
    result = site.run("apply.sh", *args, **{key: value for key, value in env.items() if key != "uncommitted"})
    assert result.returncode != 0
    assert said in result.stderr
    assert "deploy" not in site.stages()
    assert site.record().get("last-try") == before.get("last-try")


def test_the_settings_are_named_by_what_is_committed_or_not_named_at_all(site: Site, tmp_path: Path, monkeypatch) -> None:
    """settings_identity (compare.sh) for six folders, in one start: the name, with the content of the files that
    the settings name, or why there is none."""
    write_stub(site.root / "scripts/airgap/identity.sh", '''. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/compare.sh"
for _AIRGAP_ENV_FILE in "$@"; do settings_identity; printf '%s|%s\\n' "$SETTINGS_ID" "$SETTINGS_PROBLEM"; done
''')
    (site.root / "extra.yaml").write_text("podLabels: {a: one}\n")
    site.set("QDRANT_EXTRA_VALUES=extra.yaml")
    folders = {}
    for name in ("committed", "uncommitted", "hidden", "ignored", "no-release"):
        shutil.copytree(site.settings, tmp_path / name)
        folders[name] = tmp_path / name / "gap/config/ns"
    for name in ("uncommitted", "hidden"):
        (folders[name] / "airgap.env").write_text(SETTINGS + "RRF_K=61\n")
    _git(tmp_path / "hidden", "update-index", "--assume-unchanged", "gap/config/ns/airgap.env")
    _git(tmp_path / "ignored", "rm", "-q", "--cached", "gap/config/.gitignore", "gap/config/ns/airgap.env")
    (tmp_path / "ignored/gap/config/.gitignore").unlink()
    _git(tmp_path / "ignored", "commit", "-q", "-m", "x")
    (folders["no-release"] / "release").unlink()
    site.commit(tmp_path / "no-release")
    folders["outside-git"] = tmp_path / "own"
    folders["outside-git"].mkdir()
    (folders["outside-git"] / "airgap.env").write_text(SETTINGS)
    monkeypatch.chdir(site.root)
    named = "+" + config_tool.named_files(folders["committed"], {"QDRANT_EXTRA_VALUES": "extra.yaml"})
    result = site.run("identity.sh", *(str(folder / "airgap.env") for folder in folders.values()))
    changed = "the folder {0} has changes that are not committed (git -C {0} status)"
    assert dict(zip(folders, result.stdout.splitlines(), strict=True)) == {
        "committed": f"{site.revision}{named}|",
        "uncommitted": "|" + changed.format(folders["uncommitted"]),
        "hidden": "|" + changed.format(folders["hidden"]),
        "ignored": f"|{folders['ignored']}/airgap.env is not committed. git ignores *.env by default: put the line !*.env into "
                   ".gitignore of the folder above it, then add and commit the file",
        "no-release": f"|{folders['no-release']}/release is missing: one line, the release commit these settings are for "
                      "(docs/deploy.md#settings-folder)",
        "outside-git": f"file-{hashlib.sha256(SETTINGS.encode()).hexdigest()[:40]}{named}|",
    }, result.stderr


def test_the_revision_counts_the_content_of_every_file_that_a_key_names(tmp_path: Path, monkeypatch) -> None:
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


@in_turn(_a_site, ("env", "setting", "code", "said"), [
    # The same amount in another spelling is no difference.
    ({"QDRANT_MEMORY": "32768Mi"}, "", 0,
     ["NO DRIFT namespace=ns", "Merging into main, as the site wrote it: maintainers only, checked by ann"]),
    ({"QDRANT_MEMORY": "64Gi", "GONE": "Service/rag-agent"}, "", 1,
     ["resources.limits.memory: recorded 32Gi, live 64Gi", "! Service/rag-agent is missing"]),
    ({}, "RRF_K=61", 1, ["env[RRF_K].value: 60 -> 61"]),
    ({"LAYOUT": "LIVE gen1 0123456789abcdef\nLAYOUT rules_changed"}, "", 1, ["built under other extraction rules"]),
    ({"LAYOUT": ""}, "", 2, ["NOT COMPARED: stopped at the index"]),
    ({"CLIENT_FAILS": "get -f"}, "", 2, ["NOT COMPARED: stopped at the live objects"]),
    ({"CLIENT_FAILS": "owner=helm"}, "", 2, ["NOT COMPARED: stopped at the images, the charts or Helm's record"]),
    *(({"CLIENT_FAILS": f".data.last-{part}"}, "", 2, ["NOT COMPARED: stopped at the last proof"]) for part in ("proof", "try", "auto")),
    ({"LOCK_HELD": "airgap:deploy since now"}, "", 2, ["NOT COMPARED: stopped at a running change"]),
    ({}, "$(id)", 2, ["NOT COMPARED: stopped at the inputs"]),
], ids=["same", "by-hand", "not-deployed", "index", "index-unread", "live-unread", "helm-unread", "proof-unread", "try-unread",
        "auto-unread", "change-running", "settings-unread"])
def test_the_drift_check_tells_same_from_different_from_not_compared(site: Site, env, setting, code, said) -> None:
    (site.folder / "auto-deploy").write_text("namespace=ns\nmerging=maintainers only, checked by ann on 2026-01-02\n")
    site.set(setting)
    site.deployed(but='s/value: "61"/value: "60"/')
    site.proved()
    record = site.record()
    result = site.run("drift.sh", **env)
    assert result.returncode == code, result.stdout + result.stderr
    for line in said:
        assert line in result.stdout + result.stderr
    assert ("NO DRIFT" in result.stdout) is (code == 0)
    assert SECRET not in result.stdout + result.stderr
    # Read-only: the client was asked to get, and to run the index check in the agent pod.
    calls = site.calls()
    assert all(call.startswith(("-n ns get ", "-n ns exec -i deploy/rag-agent -- python3 -c ")) for call in calls), calls
    assert (site.stages(), site.lock(), site.record()) == ([], [], record)


def test_settings_from_the_shell_are_refused_by_name_before_any_change(site: Site) -> None:
    _automatic(site)
    for script, *args in (["apply.sh", "--confirm", site.revision], ["apply.sh", "--show"], ["drift.sh"], ["auto_deploy.sh"]):
        refused = site.run(script, *args, RRF_K="77", AGENT_MEMORY_LIMIT="9Gi", AUTO_DEPLOY_NAMESPACE="ns")
        assert refused.returncode != 0
        assert "E_SETTINGS_SHELL: the shell sets AGENT_MEMORY_LIMIT RRF_K, which" in refused.stderr
        assert "77" not in refused.stderr and "9Gi" not in refused.stderr
    assert site.stages() == [] and site.record() == {} and site.lock() == []


def test_after_the_deploy_of_a_packed_release_nothing_is_left_to_change(site: Site) -> None:
    """The real deploy.sh, a signed MANIFEST and a loaded registry: the record holds image digests, and the
    comparisons look for the same ones."""
    tree = (site.root, site.state / "client.log")
    chart = next((site.root / "charts").glob("qdrant-*.tgz"))
    packed._manifest(tree, sha256_bytes(chart.read_bytes()), sha=SHA)
    digests = {role: packed._put_registry(tree, role, packed._image_manifest(role)) for role in packed.ROLE_REFS}
    (site.root / "registry" / f"reg.internal_rosetta-agent_{packed.IMAGE_SHA}.raw").rename(
        site.root / "registry" / f"reg.internal_rosetta-agent_{SHA}.raw")
    packed._write_pods(tree, digests)
    write_stub(site.root / "bin/skopeo", packed.STUB_SKOPEO)
    # What a real deploy reads besides, answered as in its own suite.
    for name in ("kubectl", "oc"):
        write_stub(site.root / f"bin/{name}.rest.release", packed.STUB_BIN.format())
    (site.root / "scripts/airgap/deploy.sh").write_bytes((REPO / "scripts/airgap/deploy.sh").read_bytes())
    keep_python_answers(site.root, CLIENT + HELM)

    def look(script: str, *args: str, **env: str):
        return site.run(script, *args, SKOPEO_REGISTRY=str(site.root / "registry"), HELM_LOG=str(site.state / "helm.log"),
                        SNEAKERNET_TRUSTED_PUB=str(release_anchor()), PODS_FILE=str(site.root / "pods.json"), **env)

    done = look("apply.sh", "--confirm", site.revision)
    assert done.returncode == 0, done.stdout + done.stderr
    image = f"reg.internal/rosetta-agent@{digests['agent']}"
    assert image in (site.state / "mainframe-rag.yaml").read_text()
    # Changes by hand and one new setting are all that differs. The fake client gives every Deployment the image.
    site.set("RRF_K=61")
    other = look("drift.sh", AGENT_IMAGE=f"reg.internal/rosetta-agent:{SHA}", QDRANT_MEMORY="64Gi", GONE="Service/rag-agent")
    assert other.returncode == 1, other.stderr
    pod = "spec.template.spec.containers"
    assert [line.split(": ")[0].strip() for line in other.stdout.splitlines() if line.startswith("    ")] == [
        f"! Deployment/openobserve {pod}[openobserve].image", f"! Deployment/rag-agent {pod}[agent].image",
        "! Service/rag-agent is missing", f"! StatefulSet/qdrant {pod}[qdrant].resources.limits.memory",
        f"~ Deployment/rag-agent {pod}[agent].env[RRF_K].name", f"~ Deployment/rag-agent {pod}[agent].env[RRF_K].value", "qdrant"]
    for said in (f"[agent].image: recorded {image[:80]}", "resources.limits.memory: recorded 32Gi, live 64Gi", "    qdrant: no change"):
        assert said in other.stdout
    # Another image under the release's tag is no comparison at all.
    (site.root / "registry" / f"reg.internal_rosetta-agent_{SHA}.raw").write_bytes(packed._image_manifest("agent", config="sha256:" + "0" * 64))
    swapped = look("drift.sh")
    assert swapped.returncode == 2 and "is not the packed image" in swapped.stderr


def _automatic(site: Site, **mark: str):
    """The settings project that the checkout came from, with the site's marks merged there. Returns one look
    of the scheduler; the bastion's variable comes with each."""
    _git(site.root, "clone", "-q", str(site.settings), str(site.project))
    _git(site.settings, "remote", "add", "origin", str(site.project))
    lines = {"namespace": "ns", "merging": "maintainers only, checked by ann on 2026-01-02", **mark}
    (site.project / "gap/config/ns/auto-deploy").write_text("".join(f"{k}={v}\n" for k, v in lines.items() if v))
    site.commit(site.project)

    def look(**env: str):
        for name in ("stages", "client.log"):
            (site.state / name).unlink(missing_ok=True)
        return site.run("auto_deploy.sh", **{"AUTO_DEPLOY_NAMESPACE": "ns", **env})

    return look


def test_the_automatic_deploy_takes_merged_settings_once_and_stops_at_the_first_failure(site: Site) -> None:
    look = _automatic(site)

    def refused(said: str) -> bool:
        """The scheduler learns of a refusal from the exit code alone."""
        run = look()
        return run.returncode != 0 and said in run.stderr

    assert refused("E_AUTO_FIRST")
    # A person's first run.
    assert site.run("apply.sh", "--confirm", site.revision).returncode == 0
    site.deployed()
    same = look()
    assert (same.returncode, site.stages()) == (0, []), same.stderr
    assert " result=nothing-new " in site.record()["last-auto"]
    # A person's run that ended without a proof stops it, whatever is merged next.
    proved = (site.state / "record").read_text()
    (site.state / "record").write_text(proved.replace(" state=proved ", " state=not-proved ", 1))
    site.set("RRF_K=61", root=site.project)
    assert refused("the last run did not end with a proof (time=") and site.stages() == []
    (site.state / "record").write_text(proved)
    # A change of Qdrant is a person's: refused once, and nothing is tried again, whatever is merged next.
    site.deployed(but="s/memory: 48Gi/memory: 32Gi/")
    site.set("QDRANT_MEMORY_LIMIT=48Gi", root=site.project)
    assert refused("E_UNATTENDED_QDRANT") and "deploy" not in site.stages()
    site.set("RRF_K=62", root=site.project)
    assert refused("E_AUTO_STOPPED") and site.stages() == []


def test_the_automatic_deploy_takes_a_named_file_only_from_the_merged_folder(site: Site) -> None:
    look = _automatic(site)
    site.deployed()
    site.proved()
    # Merged settings name a file that can change without a merge: not read, not deployed.
    outside = site.root / "extra.yaml"
    outside.write_text("# secret-word\n")
    site.set(f"QDRANT_EXTRA_VALUES={outside}", root=site.project)
    unmerged = look()
    assert unmerged.returncode != 0 and "E_AUTO_FILES: a file named by QDRANT_EXTRA_VALUES is not" in unmerged.stderr, unmerged.stderr
    assert "secret-word" not in unmerged.stdout + unmerged.stderr
    assert (site.stages(), site.calls()) == ([], [])
    # The same content as a file of the folder, merged: waits for a running ingest, then deploys and proves.
    (site.project / "gap/config/ns/extra.yaml").write_bytes(outside.read_bytes())
    site.set(f"QDRANT_EXTRA_VALUES={site.folder}/extra.yaml", root=site.project)
    assert look(INGEST_JOB="0a1b-2c||").returncode == 0 and " result=waiting " in site.record()["last-auto"]
    merged = look()
    assert merged.returncode == 0, merged.stderr
    assert site.stages() == ["validate", "deploy", "prove"]
    assert site.revision == _git(site.project, "rev-parse", "HEAD") and site.revision in site.record()["last-proof"]


def test_a_merged_link_out_of_the_settings_folder_is_no_merged_file(site: Site, tmp_path: Path, monkeypatch) -> None:
    outside, named = tmp_path / "outside.yaml", site.folder / "extra.yaml"
    outside.write_text("# one\n")
    named.symlink_to(outside)
    site.commit(site.settings)
    assert config_tool.unmerged_files(site.folder, {"QDRANT_EXTRA_VALUES": str(named)}) == ["QDRANT_EXTRA_VALUES"]
    # Nor is a file that was edited after the merge, or one that has a namesake in the workspace.
    asked = site.folder, {"QDRANT_EXTRA_VALUES": named.name}
    named.unlink()
    named.write_text("# one\n")
    site.commit(site.settings)
    assert config_tool.unmerged_files(*asked) == []
    named.write_text("# two\n")
    assert config_tool.unmerged_files(*asked) == ["QDRANT_EXTRA_VALUES"]
    named.rename(tmp_path / named.name)
    monkeypatch.chdir(tmp_path)
    named.write_text("# one\n")
    assert config_tool.unmerged_files(*asked) == ["QDRANT_EXTRA_VALUES"]


@in_turn(_a_site, ("mark", "env", "said"), [
    ({}, {"AUTO_DEPLOY_NAMESPACE": ""}, "E_AUTO_OFF: automatic deploy is off"),
    ({"namespace": ""}, {}, "auto-deploy does not name namespace ns"),
    ({"namespace": "production"}, {}, "auto-deploy does not name namespace ns"),
    ({"merging": ""}, {}, "E_AUTO_MERGING"),
    ({"namespace": "other"}, {"AUTO_DEPLOY_NAMESPACE": "other"}, "E_AUTO_OFF: the settings are for namespace ns, not for other"),
    ({}, {"local": "1"}, "E_AUTO_BRANCH: the checkout is not the merged main branch"),
    ({}, {"branch": "side"}, "is not in a checkout of branch main"),
], ids=["no-bastion-mark", "no-git-mark", "another-namespace", "merging-not-confirmed", "settings-of-another", "local-commit",
        "another-branch"])
def test_the_automatic_deploy_is_off_without_both_marks_and_the_merged_branch(site: Site, mark, env, said) -> None:
    look = _automatic(site, **mark)
    if env.pop("local", ""):
        _git(site.settings, "pull", "-q", "origin", "main")
        site.set("RRF_K=61")
    if branch := env.pop("branch", ""):
        _git(site.settings, "switch", "-qc", branch)
    result = look(**env)
    assert result.returncode != 0 and said in result.stderr
    assert site.stages() == [] and site.record() == {}


def test_settings_in_a_repository_that_git_cannot_read_count_as_shared(tmp_path) -> None:
    (tmp_path / ".git").mkdir()
    assert env_file.in_a_repository(tmp_path / "airgap.env")


def test_a_value_that_may_be_a_credential_is_never_shown_and_a_removal_is_named(tmp_path, capsys) -> None:
    def pod(env: list[dict]) -> dict:
        return {("Deployment", "a"): {"kind": "Deployment", "metadata": {"name": "a"},
                                      "spec": {"containers": [{"name": "c", "env": env}]}}}

    old = pod([{"name": "X_API_KEY", "value": "k1"}, {"name": "URL", "value": "http://u:p1@h/"}, {"name": "N", "value": "1"}])
    new = pod([{"name": "N", "value": "2"}, {"name": "X_API_KEY", "value": "k2"}, {"name": "URL", "value": "http://u:p2@h/x"}])
    old[("Secret", "s")] = {"kind": "Secret", "metadata": {"name": "s"}, "data": {"a": "djE="}}
    new[("Secret", "s")] = {"kind": "Secret", "metadata": {"name": "s"}, "data": {"a": "djI=", "b": "djM="}}
    old[("Route", "r")] = {"kind": "Route", "metadata": {"name": "r"}}
    # The cluster is not asked for a Secret either.
    (tmp_path / "rendered").write_text(json.dumps(new["Secret", "s"]))
    assert (change_view.main(["objects", str(tmp_path / "rendered")]), "Secret" in capsys.readouterr().out) == (0, False)
    assert change_view.changes(old, new) == [
        "~ Deployment/a spec.containers[c].env[N].value: 1 -> 2",
        "~ Deployment/a spec.containers[c].env[URL].value: http://***@h/ -> http://***@h/x",
        "~ Deployment/a spec.containers[c].env[X_API_KEY].value: (not shown) -> (not shown)",
        "- Route/r (removed from the namespace)",
        "~ Secret/s data.b: (absent) -> (not shown)",
    ]
