"""scripts/airgap/bootstrap.sh: the first step at the site, run in the directory of an unpacked bundle.

How the script reads MANIFEST.txt and SHA256SUMS is compared with the release reader in
tests/test_airgap_release_facts.py."""

import functools
import os
import shutil
import subprocess

import pytest
from scripts.airgap.reference_docs import SAFE_PART

from tests.helpers_airgap import (
    GAP_MANIFEST_LINES,
    MODEL_CONFIG_FILES,
    REPO,
    copy_repo_files,
    gap_release_anchor,
    gap_release_key,
    install_rendering_helm,
    reference_docs_member,
    release_anchor,
    release_key,
    sha256_bytes,
    sign_sums,
    symlink_tools,
    system_path,
    tar_file,
    tar_gz,
    tar_link,
    write_stub,
)
from tests.helpers_task_artifact import (
    TASK_ASSET,
    TASK_BINARY_SHA256,
    TASK_LICENSE_SHA256,
    TASK_SHA256,
    copy_task_tools,
    task_manifest,
    task_members,
)

WORKSPACE = "operator workspace"


@functools.cache
def _small_task():
    """What task_members() and task_manifest() give, for a Task archive of a few bytes with its own pin:
    unpacking and hashing the real one (52 MB) is most of a bootstrap run."""
    version = task_manifest().split()[1].removeprefix("v")
    licence = tar_file("LICENSE", b"Task licence\n")
    program = tar_file("task", f"#!/bin/sh\necho {version}\n".encode())
    program[0].mode = 0o755
    archive = tar_gz([licence, program])

    def pinned(text):
        for real, data in ((TASK_SHA256, archive), (TASK_BINARY_SHA256, program[1]), (TASK_LICENSE_SHA256, licence[1])):
            text = text.replace(real, sha256_bytes(data))
        return text

    pin = pinned((REPO / "scripts/tools/task-pin.txt").read_text())
    return {TASK_ASSET: archive, "task-pin.txt": pin.encode(), "task-LICENSE": licence[1]}, pinned(task_manifest())


def _signed_bundle(tmp_path, task, task_lines, fill=None):
    """The unpacked bundle of a small release signed with release_key(); its source repository is ../src_repo."""
    source, bundle = tmp_path / "src_repo", tmp_path / "extracted"
    source.mkdir()
    bundle.mkdir()
    copy_task_tools(source)
    # A release checkout carries the readers its own guard asks (common.sh).
    copy_repo_files(source, "scripts/airgap/env_file.py", "scripts/airgap/release_facts.py")
    (source / "Taskfile.yml").write_text("version: '3'\ntasks:\n  probe:\n    cmds: ['printf offline-task-ok']\n")
    (source / "README.md").write_text("Hello")
    (source / "airgap.env.example").write_text("INTERNAL_REGISTRY=example\n")
    if fill:
        fill(source)
    (source / "scripts/tools/task-pin.txt").write_bytes(task["task-pin.txt"])
    for command in (["init", "-b", "main"], ["config", "user.name", "Test"],
                    ["config", "user.email", "test@example.com"], ["add", "."], ["commit", "-m", "init"],
                    ["bundle", "create", str(bundle / "repo.bundle"), "HEAD", "--all"]):
        subprocess.run(["git", *command], cwd=source, check=True, capture_output=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    shutil.copy(REPO / "scripts/airgap/bootstrap.sh", bundle)
    shutil.copy(release_key(), bundle / "signing.key")
    shutil.copy(release_anchor(), bundle / "sneakernet-signing.pub")
    for name, content in {
        "reference-docs.tar.gz": reference_docs_member(),
        "qdrant-image.tar": b"mock-qdrant",
        "openobserve-image.tar": b"mock-openobserve",
        "otelcol-image.tar": b"mock-otelcol",
        f"app-ingest-{head}.tar": b"mock-ingest",
        f"app-agent-{head}.tar": b"mock-agent",
        "openwebui-image.tar": b"mock-openwebui",
        "decompiler-image.tar": b"mock-decompiler",
        "MANIFEST.txt": f"sha: {head}\n{task_lines}origin: upstream\n".encode(),
        **task,
        "PACKING_RECORD.txt": b"record\n",
        "sbom.json": b'{"images": [], "tools": [{"name": "go-task/task"}]}\n',
        "THIRD-PARTY-NOTICES.txt": b"notices\n",
    }.items():
        (bundle / name).write_bytes(content)
    members = sorted(path.name for path in bundle.iterdir() if path.name != "signing.key")
    (bundle / "SHA256SUMS").write_text("".join(f"-  {name}\n" for name in members))
    _resign(bundle)
    return bundle


@pytest.fixture
def bundle_dir(tmp_path):
    """The bundle with the real Task archive."""
    return _signed_bundle(tmp_path, task_members(), task_manifest())


@pytest.fixture
def bundle(tmp_path):
    """The bundle for every test that does not start Task: a stand-in for its archive."""
    return _signed_bundle(tmp_path, *_small_task())


def _resign(bundle):
    names = [line.split()[1] for line in (bundle / "SHA256SUMS").read_text().splitlines()]
    (bundle / "SHA256SUMS").write_text("".join(
        f"{sha256_bytes((bundle / name).read_bytes())}  {name}\n" for name in names
    ))
    sign_sums(bundle)


def _sign_member(bundle, name, data):
    """A validly signed bundle whose member holds these bytes."""
    (bundle / name).write_bytes(data)
    _resign(bundle)


def _offline_env(bundle):
    # Deliberately omit Make, Task, Go, Python, curl and all app tools.
    bin_dir = bundle / "bin"
    bin_dir.mkdir(exist_ok=True)
    symlink_tools(bundle, (
        "sh", "sha256sum", "openssl", "cmp", "sed", "awk", "git", "uname",
        "mkdir", "cp", "chmod", "tar", "gzip", "mktemp", "mv", "rm", "grep", "dirname", "find", "sort",
    ))
    return {"PATH": str(bin_dir), "AIRGAP_WORKSPACE": WORKSPACE}


def _bootstrap(bundle, env=None):
    return subprocess.run(
        ["sh", "bootstrap.sh"], cwd=bundle, capture_output=True, text=True,
        env=env or _offline_env(bundle), check=False,
    )


def _accepted(bundle, env=None):
    ran = _bootstrap(bundle, env)
    assert ran.returncode == 0, f"not accepted:\n{ran.stderr}{ran.stdout}"
    assert "SUCCESS: Sneakernet bootstrap completed successfully." in ran.stdout
    return ran


def _refused(bundle, needle, env=None, *, cloned=False):
    """A run that says this and stops, before or after it made the workspace."""
    ran = _bootstrap(bundle, env)
    said = ran.stderr + ran.stdout
    assert needle in said and ran.returncode in (1, 2), f"no refusal ({ran.returncode}) with {needle!r}:\n{said}"
    assert "SUCCESS" not in ran.stdout
    assert (bundle / WORKSPACE).exists() == cloned
    return ran


@pytest.mark.parametrize(("tamper", "needle"), [
    (lambda bundle: (bundle / "SHA256SUMS").unlink(), "FAIL: SHA256SUMS not found in current directory"),
    (lambda bundle: [(bundle / name).write_bytes(b"") for name in ("sbom.json", "qdrant-image.tar")],
     "FAIL: empty or damaged: qdrant-image.tar sbom.json. Transfer each again. If your registry holds the image already, you may"
     + " delete qdrant-image.tar instead: "),
    (lambda bundle: (bundle / "SHA256SUMS").write_text(
        (bundle / "SHA256SUMS").read_text() + "0" * 64 + "  injected\n"),
     "FAIL: SHA256SUMS signature verification failed"),
], ids=["missing-sums", "corrupt-member", "injected-sums-line"])
def test_bootstrap_refuses_a_damaged_or_untrusted_bundle(bundle, tamper, needle):
    tamper(bundle)
    _refused(bundle, needle)


def test_bootstrap_takes_a_bundle_without_platform_images_and_names_them(bundle):
    """An image that is in the registry already need not travel; load asks the registry. No other file may be missing,
    and a file of an earlier packing stays in dist/ only when it is the signed one."""
    app = next(bundle.glob("app-agent-*.tar"))
    # All that is wrong in one refusal, since each round can be another transfer.
    gone = [bundle / "repo.bundle", app]
    for path in gone:
        path.rename(bundle.parent / path.name)
    cut = bundle / "sbom.json"
    whole = cut.read_bytes()
    cut.write_bytes(whole[:-1])
    said = _refused(bundle, f"FAIL: not in this directory: repo.bundle {app.name} (only these files may be left out, ").stderr
    assert "). empty or damaged: sbom.json. Transfer each again." in said and said.count("FAIL") == 1
    cut.write_bytes(whole)
    gone.append(bundle / "qdrant-image.tar")
    gone[-1].rename(bundle.parent / gone[-1].name)
    said = _refused(bundle, f"FAIL: not in this directory: repo.bundle {app.name} (only ").stdout
    assert "    qdrant-image.tar is not in this bundle: airgap:load goes on only when your registry holds exactly the signed" in said
    for path in gone:
        (bundle.parent / path.name).rename(path)
    signed = {path.name: path.read_bytes() for path in bundle.glob("*-image.tar")}
    assert len(signed) == 5
    for name in signed:
        (bundle / name).unlink()
    said = _accepted(bundle).stdout
    assert [name for name in signed if f"    {name} is not in this bundle" not in said] == []
    dist = bundle / WORKSPACE / "dist"
    assert not list(dist.glob("*-image.tar")) and (dist / app.name).read_bytes() == app.read_bytes()
    (dist / "qdrant-image.tar").write_bytes(signed["qdrant-image.tar"])
    (dist / "otelcol-image.tar").write_bytes(b"of an earlier packing")
    _accepted(bundle)
    assert [path.name for path in dist.glob("*-image.tar")] == ["qdrant-image.tar"]


# --- the workflow steps that hand a bundle over -------------------------------------------------

def _workflow_step(job, name):
    import yaml

    text = (REPO / ".github/workflows/e2e.yml").read_text()
    steps = yaml.load(text, Loader=yaml.CSafeLoader)["jobs"][job]["steps"]
    return next(step for step in steps if step.get("name", "").startswith(name))


def _gapbox(bundle):
    """gapbox/ as a job downloads it: the bundle's tarball, named by its commit, and the tarball's checksum."""
    sha = (bundle / "MANIFEST.txt").read_text().split()[1]
    gapbox = bundle.parent / "gapbox"
    gapbox.mkdir()
    archive = gapbox / f"qdrant-pdf-rag-{sha}.tar"
    members = [path.name for path in bundle.iterdir() if path.name != "signing.key"]
    subprocess.run(["tar", "cf", str(archive), *members], cwd=bundle, check=True, capture_output=True)
    (gapbox / f"{archive.name}.sha256").write_text(f"{sha256_bytes(archive.read_bytes())}  {archive.name}\n")
    return gapbox, sha


def _run_step(command, cwd, **env):
    """The step under the tools of `env` alone. The last line of stderr (-x) is the command that failed."""
    command = command.replace('export PATH="/usr/local/bin:$PATH"\n', "")
    return subprocess.run(["bash", "-e", "-x", "-o", "pipefail", "-c", command], cwd=cwd, env=env,
                          capture_output=True, text=True, check=False)


def _release_tree(source):
    for relative in ("scripts/airgap", "scripts/tools", "taskfiles", "charts"):
        shutil.copytree(REPO / relative, source / relative, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
    copy_repo_files(source, "Taskfile.yml", "airgap.env.example", "images.txt", "scripts/qdrant_pin.py",
                    *MODEL_CONFIG_FILES)


def test_signed_handoff_executes_workflow_with_shipped_model_modes(tmp_path):
    """The acceptance job's step on a signed bundle with the real Task: the pipeline by its script for the shared
    gateway, then through Task with direct endpoints and a pull secret. The line that validates is only looked up:
    the pipeline's first stage is the same check. Every other stage runs once: the first pipeline leaves the load and
    the smoke test out, the second one the ingest; both validate."""
    import yaml

    gapbox, sha = _gapbox(_signed_bundle(tmp_path, task_members(), task_manifest(), _release_tree))
    checkout, tools = gapbox / "qdrant-pdf-rag", tmp_path / "tools"
    (tools / "bin").mkdir(parents=True)
    for name in ("skopeo", "kubectl", "oc"):
        write_stub(tools / "bin" / name, "#!/bin/sh\nexit 0\n")
    install_rendering_helm(tools)
    command = _workflow_step("airgap-acceptance", "Black-box handoff")["run"]
    bootstrap, pipelines = command.split("AIRGAP_DRYRUN=1 sh scripts/tools/run-task.sh airgap:validate\n")
    gateway, direct = pipelines.split("# Second PULL_SECRET branch")

    def without(*stages):
        return "git checkout -q -- scripts\n" + "".join(f": > scripts/airgap/{stage}.sh\n" for stage in stages)

    result = _run_step(
        f"{bootstrap}sh scripts/tools/run-task.sh airgap:validate --summary\n"
        f"{without('load', 'smoke')}{gateway}\ncp dist/rosetta-release-values.yaml ../gateway.yaml\n"
        f"{without('ingest')}#{direct}",
        tmp_path, SHA=sha, IMAGE_SHA=sha,
        PATH=f"{tools / 'bin'}:{os.environ['PATH']}", OPENWEBUI_ENABLED="false")  # default-on (ADR-0008)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("PIPELINE DRY-RUN COMPLETE") == 2
    assert "EMBED_BASE_URL:    http://gateway:4000/v1" in result.stdout
    assert "EMBED_BASE_URL:    http://vllm:8000/v1" in result.stdout
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip() == sha
    assert (checkout / "dist/MANIFEST.txt").read_text().startswith(f"sha: {sha}\n")
    values = yaml.safe_load((gapbox / "gateway.yaml").read_text())
    assert values["models"]["reasoning"]["model"] == "code"
    assert values["models"]["embedding"]["baseUrl"] == "http://gateway:4000/v1"
    assert values["pullSecret"]["name"] == ""
    values = yaml.safe_load((checkout / "dist/rosetta-release-values.yaml").read_text())
    assert values["models"]["reasoning"]["model"] == ""
    assert values["models"]["embedding"]["baseUrl"] == "http://vllm:8000/v1"
    assert values["pullSecret"]["name"] == "acceptance-pull"


@pytest.mark.parametrize(("job", "step_name"), [
    ("kind-live-rehearsal", "Black-box handoff (verify, unpack, bootstrap) with public egress blocked"),
    ("airgap-rehearsal", "Fresh published-bundle bootstrap"),
])
def test_live_lane_bootstrap_exports_the_release_trust_anchor(bundle, job, step_name):
    """The packer's key is delivered beside the tarball. The step keeps it outside the unpack directory and exports
    it: a foreign key stops bootstrap before any clone, and the right one satisfies the stages' own guard."""
    upload = _workflow_step("airgap-package", "Upload sneakernet bundle artifact")
    assert "dist/sneakernet-signing.pub" in upload["with"]["path"].split()
    command = _workflow_step(job, step_name)["run"]
    gapbox, sha = _gapbox(bundle)
    checkout, github_env, runner_temp = gapbox / "qdrant-pdf-rag", gapbox / "github-env", bundle.parent / "runner-temp"
    runner_temp.mkdir()
    github_env.write_text("")

    def step(delivered):
        shutil.copy(delivered, gapbox / "sneakernet-signing.pub")
        return _run_step(command, bundle.parent, PATH=system_path(), SHA=sha, RUNNER_TEMP=str(runner_temp),
                         GITHUB_ENV=str(github_env), GITHUB_WORKSPACE=str(bundle.parent))

    refused = step(gap_release_anchor())
    assert refused.returncode != 0 and "does not match SNEAKERNET_TRUSTED_PUB" in refused.stderr, refused.stderr
    assert not checkout.exists()
    accepted = step(release_anchor())
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    exported = dict(line.split("=", 1) for line in github_env.read_text().splitlines())
    guard = subprocess.run(
        ["sh", "-c", f'. "{REPO}/scripts/airgap/common.sh"; MANIFEST=dist/MANIFEST.txt; check_checkout_sha',
         str(checkout / "scripts/airgap/guard")],  # common.sh takes the checkout from $0
        cwd=checkout, capture_output=True, text=True, check=False,
        env={"PATH": system_path(), "HOME": str(bundle), **exported},
    )
    assert (guard.returncode, guard.stderr) == (0, "")


# --- the pinned Task and the workspace -----------------------------------------------------------

def _dist_matches_bundle(bundle, workspace):
    names = [line.split()[1] for line in (bundle / "SHA256SUMS").read_text().splitlines()]
    names += ["SHA256SUMS", "SHA256SUMS.sig"]
    return all((workspace / "dist" / n).read_bytes() == (bundle / n).read_bytes() for n in names)


def _verify_members(dist):
    """The check that load makes: the signature, then every listed member."""
    return subprocess.run(
        ["sh", "-c", ("openssl dgst -sha256 -verify sneakernet-signing.pub -signature SHA256SUMS.sig SHA256SUMS"
                      " >/dev/null && sha256sum -c SHA256SUMS")],
        cwd=dist, capture_output=True, text=True, check=False)


def _docs(dist):
    docs = dist / "reference-docs"
    return {path.relative_to(docs).as_posix(): path.read_bytes() for path in docs.rglob("*") if path.is_file()}


def test_bootstrap_actual_runner_without_build_or_app_tools(bundle_dir):
    """No make, Task, Go, Python or curl on the host: the release is in place, can be verified there, and the
    pinned Task runs."""
    env = _offline_env(bundle_dir)
    for name in ("make", "task", "go", "python", "python3", "curl"):
        assert shutil.which(name, path=env["PATH"]) is None
    ran = _accepted(bundle_dir, env)
    workspace = bundle_dir / WORKSPACE
    dist = workspace / "dist"
    assert (workspace / ".git").is_dir()
    assert (workspace / "airgap.env").read_text() == "INTERNAL_REGISTRY=example\n"
    assert _dist_matches_bundle(bundle_dir, workspace)
    assert _verify_members(dist).returncode == 0
    docs = _docs(dist)
    assert sorted(docs) == ["FILES.sha256", "INDEX.md", "project/README.md", "sets/demo/LICENSE",
                            "sets/demo/docs/guide.md"]
    assert docs["sets/demo/docs/guide.md"] == b"# Demo guide\n"
    assert not (dist / ".reference-docs-staging").exists()
    assert "Reference docs: operator workspace/dist/reference-docs/INDEX.md (4 files)" in ran.stdout
    assert "sh scripts/tools/run-task.sh airgap:validate" in ran.stdout
    task = subprocess.run(
        [str(workspace / ".tools/bin/task"), "--taskfile", str(workspace / "Taskfile.yml"), "probe"],
        cwd=workspace, env=env, capture_output=True, text=True, check=False,
    )
    assert (task.returncode, task.stdout) == (0, "offline-task-ok"), task.stderr


@pytest.mark.parametrize(("damage", "needle"), [
    ("corrupt", "task-artifact: Task archive checksum mismatch"),
    ("omitted-checksum", "FAIL: SHA256SUMS must contain exactly the required bundle members, including Task."),
    ("pin-mismatch", "FAIL: bundled Task pin does not match the approved workspace."),
    ("manifest-mismatch", "task-artifact: MANIFEST Task platform does not match the approved pin"),
], ids=["corrupt", "omitted-checksum", "pin-mismatch", "manifest-mismatch"])
def test_bootstrap_task_tampering_fails_before_install(bundle, damage, needle):
    """A signature alone approves no Task: archive, pin and MANIFEST must be those of the approved commit."""
    if damage == "corrupt":
        _sign_member(bundle, TASK_ASSET, b"not the approved archive")
    elif damage == "omitted-checksum":
        sums = (bundle / "SHA256SUMS").read_text().splitlines(keepends=True)
        (bundle / "SHA256SUMS").write_text("".join(line for line in sums if TASK_ASSET not in line))
        (bundle / TASK_ASSET).unlink()
        _resign(bundle)
    elif damage == "pin-mismatch":
        _sign_member(bundle, "task-pin.txt", (bundle / "task-pin.txt").read_bytes() + b"# another record\n")
    else:
        manifest = (bundle / "MANIFEST.txt").read_bytes()
        _sign_member(bundle, "MANIFEST.txt", manifest.replace(b"platform: linux-amd64", b"platform: linux-arm64"))
    _refused(bundle, needle, cloned=damage != "omitted-checksum")
    assert not (bundle / WORKSPACE / ".tools/bin/task").exists()


def test_bootstrap_wrong_host_fails_before_install(bundle):
    env = _offline_env(bundle)
    (bundle / "bin/uname").unlink()
    write_stub(bundle / "bin/uname", '#!/bin/sh\ncase "$1" in -s) echo Linux;; *) echo aarch64;; esac\n')
    _refused(bundle, "FAIL: unsupported platform; bundled Task covers linux-amd64 only.", env)


def test_bootstrap_refuses_a_hidden_edit_then_rerun_passes(bundle):
    """A tracked edit, also one that an index flag hides from git, is refused before a member is copied or a
    program of the workspace runs, and is left as it is. With the edit undone the next run installs the release
    again and keeps the operator's files."""
    _accepted(bundle)
    workspace = bundle / WORKSPACE
    kept = {"airgap.env": "INTERNAL_REGISTRY=operator-kept\n", "dist/retained-evidence.txt": "operator artifact",
            "private-note.txt": "operator note"}
    for name, text in kept.items():
        (workspace / name).write_text(text)
    marker = workspace / "unverified-program-ran"
    edit = f'#!/bin/sh\n: > "{marker}"\n'
    (workspace / ".tools/bin/task").write_text(edit)
    (workspace / "dist/MANIFEST.txt").unlink()

    def git(*command):
        subprocess.run(["git", *command], cwd=workspace, check=True, capture_output=True)

    for name, hidden, needle in (
        ("README.md", False, "FAIL: workspace has tracked changes against the approved commit"),
        ("README.md", True, "FAIL: workspace hides tracked files from change detection"),
        ("scripts/tools/install-task.sh", True, "FAIL: workspace tool scripts differ from the approved commit"),
    ):
        if hidden:
            git("update-index", "--assume-unchanged", name)
        (workspace / name).write_text(edit)
        if not hidden:
            git("add", name)
        refused = _refused(bundle, needle, cloned=True)
        assert marker.name not in refused.stdout + refused.stderr
        assert (workspace / name).read_text() == edit
        assert not (workspace / "dist/MANIFEST.txt").exists()
        git("update-index", "--no-assume-unchanged", name)
        git("checkout", "HEAD", "--", name)
    _accepted(bundle)
    assert _dist_matches_bundle(bundle, workspace)
    assert {name: (workspace / name).read_text() for name in kept if (workspace / name).exists()} == kept
    assert (workspace / ".tools/bin/task").read_text() != edit
    assert not marker.exists()


def test_bootstrap_approved_upgrade_requires_explicit_checkout_preserves_operator_state(bundle_dir):
    assert _bootstrap(bundle_dir).returncode == 0
    workspace = bundle_dir / "operator workspace"
    (workspace / "airgap.env").write_text("INTERNAL_REGISTRY=kept-during-upgrade\n")
    (workspace / "dist/retained-evidence.txt").write_text("original")
    source = bundle_dir.parent / "src_repo"
    old_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    (source / "README.md").write_text("Next approved release")
    subprocess.run(["git", "commit", "-am", "Next approved release"], cwd=source, check=True, capture_output=True)
    new_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    subprocess.run(["git", "bundle", "create", str(bundle_dir / "repo.bundle"), "HEAD", "--all"], cwd=source, check=True)
    manifest = bundle_dir / "MANIFEST.txt"
    manifest.write_text(manifest.read_text().replace(old_sha, new_sha))
    for kind in ("agent", "ingest"):
        shutil.copy(bundle_dir / f"app-{kind}-{old_sha}.tar", bundle_dir / f"app-{kind}-{new_sha}.tar")
    sums = bundle_dir / "SHA256SUMS"
    sums.write_text(sums.read_text().replace(old_sha, new_sha))
    _resign(bundle_dir)
    # The approved objects may already be fetched; HEAD still names the old release.
    subprocess.run(["git", "fetch", str(bundle_dir / "repo.bundle"), "HEAD"], cwd=workspace, check=True, capture_output=True)
    refused = _bootstrap(bundle_dir)
    assert refused.returncode != 0
    assert "workspace HEAD does not match" in refused.stderr
    assert (workspace / "dist/MANIFEST.txt").read_text().startswith(f"sha: {old_sha}\n")
    subprocess.run(["git", "fetch", str(bundle_dir / "repo.bundle"), "HEAD"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "--detach", new_sha], cwd=workspace, check=True, capture_output=True)
    upgraded = _bootstrap(bundle_dir)
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    assert (workspace / "README.md").read_text() == "Next approved release"
    assert (workspace / "dist/MANIFEST.txt").read_text().startswith(f"sha: {new_sha}\n")
    assert (workspace / "airgap.env").read_text() == "INTERNAL_REGISTRY=kept-during-upgrade\n"
    assert (workspace / "dist/retained-evidence.txt").read_text() == "original"
    assert (workspace / f"dist/app-agent-{old_sha}.tar").exists()
    probe = subprocess.run([str(workspace / ".tools/bin/task"), "probe"], cwd=workspace, env=_offline_env(bundle_dir), capture_output=True, text=True, check=False)
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout == "offline-task-ok"


# --- interrupted and failed copies ---------------------------------------------------------------

STAGING_DIRNAME = ".bootstrap-staging"


def _plant_fault(bundle, tool, member, mode="kill"):
    """A cp or mv that goes wrong once, at the call that names this member. kill: the script dies there, as in a
    power cut; corrupt: other bytes arrive and the tool reports success."""
    _offline_env(bundle)
    shim, mark = bundle / "bin" / tool, bundle.parent / f"{tool}-went-wrong"
    real = shim.resolve()
    shim.unlink()
    write_stub(shim, f"""#!/bin/sh
case "$*" in *"{member} "*) if [ ! -e "{mark}" ]; then
    : > "{mark}"
    [ {tool} = mv ] || printf 'other bytes' > "$2/$1"
    [ {mode} = corrupt ] || kill -9 "$PPID"
    exit 0
fi ;; esac
exec {real} "$@"
""")


def _snapshot(workspace):
    """The bytes of every accepted file in dist/ (not a refused leftover) and of airgap.env."""
    files = [workspace / "airgap.env", *(workspace / "dist").rglob("*")]
    return {path: path.read_bytes() for path in files if path.is_file() and STAGING_DIRNAME not in path.parts}


def _clear_interrupted_staging(bundle):
    """The next run refuses the leftover and changes nothing; the operator removes it, as the message says."""
    before = _snapshot(bundle / WORKSPACE)
    refused = _refused(bundle, "", cloned=True)
    stage = f"{WORKSPACE}/dist/{STAGING_DIRNAME}"
    assert refused.stderr == (
        f"FAIL: interrupted bootstrap staging found at {stage}; dist/ may contain partially promoted members. "
        "Do not use it until the complete bundle is reinstalled and verified. Remove only the staging directory "
        f"(rm -rf '{stage}') and rerun bootstrap.sh from the verified bundle.\n")
    assert _snapshot(bundle / WORKSPACE) == before
    shutil.rmtree(bundle / stage)


@pytest.mark.parametrize("mode", ["kill", "corrupt"])
def test_bootstrap_failed_copy_leaves_existing_dist_and_env_untouched(bundle, mode):
    _accepted(bundle)
    workspace = bundle / WORKSPACE
    (workspace / "airgap.env").write_text("INTERNAL_REGISTRY=operator-kept\n")
    (workspace / "dist/retained-evidence.txt").write_text("operator artifact")
    before = _snapshot(workspace)
    _plant_fault(bundle, "cp", "sbom.json", mode)
    failed = _bootstrap(bundle)
    assert failed.returncode != 0 and "SUCCESS" not in failed.stdout
    assert _snapshot(workspace) == before
    if mode == "kill":
        _clear_interrupted_staging(bundle)
    else:
        assert failed.stderr.endswith("FAIL: staged artifacts failed verification (interrupted or corrupt copy); "
                                      "dist/ was not modified.\n")
        assert not (workspace / "dist" / STAGING_DIRNAME).exists()
    _accepted(bundle)
    assert _snapshot(workspace) == before
    assert not (workspace / "dist" / STAGING_DIRNAME).exists()


@pytest.mark.parametrize(("tool", "member"), [("cp", "sbom.json"), ("mv", "SHA256SUMS")],
                         ids=["during-copy", "during-commit"])
def test_bootstrap_killed_first_run_never_leaves_accepted_bundle(bundle, tool, member):
    """Without a MANIFEST and its checksum list no stage takes dist/ for a bundle."""
    _plant_fault(bundle, tool, member)
    assert _bootstrap(bundle).returncode != 0
    dist = bundle / WORKSPACE / "dist"
    assert not (dist / "MANIFEST.txt").exists()
    assert not (dist / "SHA256SUMS").exists()
    _clear_interrupted_staging(bundle)
    _accepted(bundle)
    assert _dist_matches_bundle(bundle, bundle / WORKSPACE)


def test_interrupted_promotion_warns_of_partial_dist_then_recovers_complete_bundle(bundle):
    """The approved commit packed again, over the dist/ of its first packing: killed between the members and their
    list, dist/ holds a mix that does not verify, until a whole run."""
    _accepted(bundle)
    workspace = bundle / WORKSPACE
    dist = workspace / "dist"
    (dist / "operator-evidence.txt").write_text("operator evidence")
    (workspace / "airgap.env").write_text("INTERNAL_REGISTRY=operator-kept\n")
    old_sums = (dist / "SHA256SUMS").read_bytes()
    _sign_member(bundle, "qdrant-image.tar", b"packed again")
    _plant_fault(bundle, "mv", "SHA256SUMS")
    assert _bootstrap(bundle).returncode != 0
    assert (dist / "qdrant-image.tar").read_bytes() == b"packed again"
    assert (dist / "SHA256SUMS").read_bytes() == old_sums
    assert _verify_members(dist).returncode != 0
    _clear_interrupted_staging(bundle)
    _accepted(bundle)
    assert _verify_members(dist).returncode == 0
    assert _dist_matches_bundle(bundle, workspace)
    assert (dist / "operator-evidence.txt").read_text() == "operator evidence"
    assert (workspace / "airgap.env").read_text() == "INTERNAL_REGISTRY=operator-kept\n"


# --- the reference docs member ------------------------------------------------------------------

def test_bootstrap_refuses_an_unsafe_reference_docs_member_and_keeps_the_previous_docs(bundle):
    """Signed yet untrusted: escaping, linked, unlisted or altered entries are refused one after the other, each
    run leaving the docs that the first one unpacked. A good member then replaces them."""
    _accepted(bundle)
    dist = bundle / WORKSPACE / "dist"
    before = _docs(dist)
    outside = "the member holds a path outside reference-docs/ or a .. component"
    for entry, needle in (
        (tar_file("reference-docs/../../escaped.md", b"x"), outside),
        (tar_file("other/top.md", b"x"), outside),
        (tar_link("reference-docs/sets/demo/link.md", "/etc/passwd"), "the member holds a link, directory or device entry"),
        (tar_file("reference-docs/sets/demo/unlisted.md", b"x"), "the unpacked files differ from the FILES.sha256 list"),
        (tar_file("reference-docs/sets/demo/docs/guide.md", b"swapped\n"), "a file does not match FILES.sha256"),
    ):
        _sign_member(bundle, "reference-docs.tar.gz", reference_docs_member(extra=[entry]))
        _refused(bundle, f"FAIL: reference docs: {needle}; the workspace and dist/ members are in place, only "
                         "dist/reference-docs was not updated. Rerun bootstrap.sh from the verified bundle.", cloned=True)
        assert _docs(dist) == before
        assert not (dist / "escaped.md").exists()
        assert not (dist / ".reference-docs-staging").exists()
    _sign_member(bundle, "reference-docs.tar.gz", reference_docs_member({"sets/demo/guide.md": b"# Guide v2\n"}))
    _accepted(bundle)
    assert sorted(_docs(dist)) == ["FILES.sha256", "INDEX.md", "sets/demo/guide.md"]
    assert _docs(dist)["sets/demo/guide.md"] == b"# Guide v2\n"


def test_bootstrap_accepts_exactly_the_names_the_reference_docs_builder_accepts(bundle):
    """Step 5 lists the names under LC_ALL=C and refuses whatever tar escapes there."""
    accepted = [chr(c) for c in range(0x110) if c != ord("/") and SAFE_PART.match(f"x{chr(c)}x")]
    assert accepted == [chr(c) for c in range(0x20, 0x7F) if chr(c) not in "/\\"]
    files = {f"sets/demo/n{char}n.md": char.encode() for char in accepted}
    files.update({" lead and trail ": b"spaces", "sets/demo/-dash": b"dash"})
    _sign_member(bundle, "reference-docs.tar.gz", reference_docs_member(files))
    _accepted(bundle)
    docs = _docs(bundle / WORKSPACE / "dist")
    assert {name: docs.get(name) for name in files} == files
    for refused in ("\N{LATIN SMALL LETTER E WITH ACUTE}", "\x7f", "\\"):
        _sign_member(bundle, "reference-docs.tar.gz", reference_docs_member({f"sets/demo/bad{refused}name.md": b"x"}))
        _refused(bundle, "FAIL: reference docs: the member holds a path outside reference-docs/", cloned=True)


# --- the anchor for the declared origin (common.sh has the same rules for the later stages; ADR-0009 §1) ---

UPSTREAM, GAP = "SNEAKERNET_TRUSTED_PUB", "SNEAKERNET_GAP_TRUSTED_PUB"


def _anchors():
    """The operator's two anchors, outside any bundle."""
    return {UPSTREAM: str(release_anchor()), GAP: str(gap_release_anchor())}


def _repack(bundle, origin, signer="upstream"):
    """Sign the bundle again, with the key of either release, as a release of this origin (None: no origin line)."""
    key, public = {"upstream": (release_key, release_anchor), "gap": (gap_release_key, gap_release_anchor)}[signer]
    shutil.copy(key(), bundle / "signing.key")
    shutil.copy(public(), bundle / "sneakernet-signing.pub")
    lines = {None: "", "upstream": "origin: upstream\n", "gap": "origin: gap\n" + GAP_MANIFEST_LINES}[origin]
    manifest = (bundle / "MANIFEST.txt").read_text().replace("origin: upstream\n", lines)
    _sign_member(bundle, "MANIFEST.txt", manifest.encode())


@pytest.mark.parametrize(("case", "needle"), [
    ("gap-key-signs-upstream", ("bundle pubkey does not match SNEAKERNET_TRUSTED_PUB, the release trust anchor "
                                "for the bundle's origin (upstream)")),
    ("upstream-key-signs-gap", ("bundle pubkey does not match SNEAKERNET_GAP_TRUSTED_PUB, the release trust "
                                "anchor for the bundle's origin (gap)")),
    ("gap-anchor-only", ("no release trust anchor is configured for the bundle's origin (upstream) — set "
                         "SNEAKERNET_TRUSTED_PUB")),
    ("same-key-both-roles", ("release trust anchors SNEAKERNET_TRUSTED_PUB and SNEAKERNET_GAP_TRUSTED_PUB hold "
                             "the same key")),
    ("same-key-der-encoded", ("release trust anchors SNEAKERNET_TRUSTED_PUB and SNEAKERNET_GAP_TRUSTED_PUB hold "
                              "the same key")),
    ("anchor-inside-bundle", "release trust anchor SNEAKERNET_TRUSTED_PUB lies inside the bundle it would verify"),
    ("anchor-is-a-link", "release trust anchor SNEAKERNET_GAP_TRUSTED_PUB is not a readable plain file (not a link)"),
])
def test_bootstrap_with_an_anchor_binds_the_bundled_key_to_the_declared_origin(bundle, case, needle):
    """Only the anchor for the authenticated MANIFEST's origin is accepted; refusals precede any clone and name
    variables, never the operator's paths."""
    env = {**_offline_env(bundle), **_anchors()}
    elsewhere = bundle.parent / "operator-anchor"
    if case == "gap-key-signs-upstream":
        _repack(bundle, "upstream", "gap")
    elif case == "upstream-key-signs-gap":
        _repack(bundle, "gap")
    elif case == "gap-anchor-only":
        del env[UPSTREAM]
    elif case == "same-key-both-roles":
        env[GAP] = env[UPSTREAM]
    elif case == "same-key-der-encoded":  # the key counts, not its file, as in common.sh and devkit/install.sh
        subprocess.run(["openssl", "pkey", "-pubin", "-in", env[UPSTREAM], "-outform", "DER", "-out", str(elsewhere)],
                       check=True, capture_output=True)
        env[GAP] = str(elsewhere)
    elif case == "anchor-inside-bundle":
        env[UPSTREAM] = str(shutil.copy(env[UPSTREAM], bundle / "upstream.pub"))
    else:
        elsewhere.symlink_to(env[GAP])
        env[GAP] = str(elsewhere)
    refused = _refused(bundle, f"FAIL: {needle}", env)
    assert not any(path in refused.stderr for path in (str(bundle.parent), *_anchors().values()))


def test_bootstrap_with_both_anchors_accepts_a_gap_release_signed_by_the_gap_key(bundle):
    """A gap bundle is never trusted on first use, and the upstream anchor does not vouch for it (ADR-0009 §5)."""
    _repack(bundle, "gap", "gap")
    env = _offline_env(bundle)
    anchors = _anchors()
    for configured in ({}, {UPSTREAM: anchors[UPSTREAM]}):
        _refused(bundle, "FAIL: no release trust anchor is configured for the bundle's origin (gap) — set "
                         "SNEAKERNET_GAP_TRUSTED_PUB", {**env, **configured})
    _accepted(bundle, {**env, **anchors})


def test_bootstrap_without_an_anchor_never_reads_the_origin(bundle):
    """With no anchor set an upstream bundle is trust-on-first-use: one without an origin line is accepted, and no
    message speaks of it."""
    _repack(bundle, None)
    ran = _accepted(bundle)
    assert "origin" not in ran.stdout + ran.stderr


@pytest.mark.parametrize("anchored", [True, False], ids=["anchors-set", "no-anchor"])
def test_bootstrap_refuses_a_flipped_origin_before_reading_it(bundle, anchored):
    """An origin line edited after signing never selects an anchor: the MANIFEST's own signed entry refuses it, or
    without anchors the member checksums; no message claims an origin."""
    manifest = bundle / "MANIFEST.txt"
    manifest.write_text(manifest.read_text().replace("origin: upstream\n", "origin: gap\n"))
    refused = _refused(bundle, "FAIL: MANIFEST.txt does not match its signed SHA256SUMS entry" if anchored
                       else "MANIFEST.txt: FAILED", {**_offline_env(bundle), **(_anchors() if anchored else {})})
    assert "origin" not in refused.stderr
