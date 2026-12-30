"""Gap release pipeline (ADR-0009 §5): scripts/gap/release.py and release.sh.

End-to-end classify -> pack -> external Vault sign -> assemble -> verify -> bootstrap.sh,
write-once crash recovery, and every refusal with the next ordinary run after it.
"""
from __future__ import annotations

import dataclasses
import gzip
import hashlib
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts.gap import allowlist, release, sign_vault

from tests import helpers_gap_images as gi
from tests.helpers_airgap import (
    MODEL_CONFIG_FILES,
    REPO,
    reference_docs_member,
    sha256_bytes,
    sign_sums,
    tar_file,
    tar_gz,
)
from tests.helpers_task_artifact import copy_task_tools

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Gap Tester",
        "GIT_AUTHOR_EMAIL": "gap@example.invalid",
        "GIT_COMMITTER_NAME": "Gap Tester",
        "GIT_COMMITTER_EMAIL": "gap@example.invalid",
        "GIT_AUTHOR_DATE": "2026-11-21T12:00:00Z",
        "GIT_COMMITTER_DATE": "2026-11-21T12:00:00Z",
    }
    return subprocess.run(["git", "-C", str(cwd), *args], env=env, capture_output=True, text=True, check=check)


def _gen_rsa3072(dest: Path, prefix: str) -> tuple[Path, Path]:
    dest.mkdir(parents=True, exist_ok=True)
    priv = dest / f"{prefix}.pem"
    pub = dest / f"{prefix}.pub"
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072", "-out", str(priv)],
        check=True,
        capture_output=True,
    )
    subprocess.run(["openssl", "pkey", "-in", str(priv), "-pubout", "-out", str(pub)], check=True, capture_output=True)
    return priv, pub


def _make_oci_archive(path: Path, label: str, *, corrupt_diff_id: bool = False, bad_history: bool = False,
                      plain: bool = False) -> tuple[str, str]:
    """Create a valid single-image OCI archive (gzip layer, or a plain one) and return (manifest_digest, config_digest)."""
    layer_tar_buf = io.BytesIO()
    with tarfile.open(fileobj=layer_tar_buf, mode="w:") as lt:
        data = f"layer-content-{label}\n".encode()
        info = tarfile.TarInfo(name=f"app/{label}.txt")
        info.size = len(data)
        info.mtime = 1700000000
        lt.addfile(info, io.BytesIO(data))
    raw_layer = layer_tar_buf.getvalue()
    diff_id = "sha256:" + hashlib.sha256(raw_layer).hexdigest()
    if corrupt_diff_id:
        diff_id = "sha256:" + "f" * 64

    gz_buf = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_buf, mode="wb", mtime=0) as gz:
        gz.write(raw_layer)
    gz_bytes = raw_layer if plain else gz_buf.getvalue()
    layer_digest = "sha256:" + hashlib.sha256(gz_bytes).hexdigest()

    history = [{"created_by": f"COPY {label}", "empty_layer": False}]
    if bad_history:
        history.append({"created_by": "EXTRA", "empty_layer": False})

    config_obj = {
        "architecture": "amd64",
        "os": "linux",
        "rootfs": {"type": "layers", "diff_ids": [diff_id]},
        "history": history,
    }
    config_raw = json.dumps(config_obj, sort_keys=True).encode("utf-8")
    config_digest = "sha256:" + hashlib.sha256(config_raw).hexdigest()

    manifest_obj = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": config_digest,
            "size": len(config_raw),
        },
        "layers": [
            {
                "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                "digest": layer_digest,
                "size": len(gz_bytes),
            }
        ],
    }
    manifest_raw = json.dumps(manifest_obj, sort_keys=True).encode("utf-8")
    manifest_digest = "sha256:" + hashlib.sha256(manifest_raw).hexdigest()

    index_raw = json.dumps({
        "schemaVersion": 2,
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": manifest_digest,
                "size": len(manifest_raw),
            }
        ],
    }).encode("utf-8")
    layout_raw = json.dumps({"imageLayoutVersion": "1.0.0"}).encode("utf-8")

    blobs = {
        "oci-layout": layout_raw,
        "index.json": index_raw,
        f"blobs/sha256/{manifest_digest[7:]}": manifest_raw,
        f"blobs/sha256/{config_digest[7:]}": config_raw,
        f"blobs/sha256/{layer_digest[7:]}": gz_bytes,
    }
    with tarfile.open(path, "w:") as tf:
        for name, content in blobs.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            info.mtime = 1700000000
            tf.addfile(info, io.BytesIO(content))
    return manifest_digest, config_digest


@pytest.fixture(scope="module")
def keypairs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    d = tmp_path_factory.mktemp("gap-keys")
    up_priv, up_pub = _gen_rsa3072(d, "upstream")
    gap_priv, gap_pub = _gen_rsa3072(d, "gap")
    return {"up_priv": up_priv, "up_pub": up_pub, "gap_priv": gap_priv, "gap_pub": gap_pub}


def _commit(repo: Path, files: dict[str, bytes], message: str) -> str:
    for name, data in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _merge_change(remote: Path, tag: str, issue: str, files: dict[str, bytes], *, ledger: bool = True) -> str:
    """Merge one change on the fork's main as a site does, with its ledger entry, and tag the merge."""
    _git(remote, "checkout", "-q", "-b", f"feat/{tag}", "main")
    patch = _commit(remote, files, f"Change\n\nGap-Patch: {issue}")
    if ledger:
        entry = f"\n## {issue} {patch}\n" + "".join(f"- path: {name}\n" for name in files)
        _commit(remote, {"gap/patches.md": (remote / "gap/patches.md").read_bytes() + entry.encode()}, f"Record {issue}")
    _git(remote, "checkout", "-q", "main")
    _git(remote, "merge", "-q", "--no-ff", f"feat/{tag}", "-m", f"Merge {issue}")
    _git(remote, "tag", "-a", tag, "-m", f"Gap release\n\nGap-Release: {issue}")
    return _git(remote, "rev-parse", "HEAD").stdout.strip()


def _task_tool(repo: Path) -> tuple[dict[str, bytes], list[str]]:
    """The pinned host tool without its 16 MB: an archive whose `task` says the pinned version, and
    the pin in `repo` that names its hashes. Returns the bundle's members and MANIFEST lines."""
    copy_task_tools(repo)
    pin = repo / "scripts/tools/task-pin.txt"
    text = pin.read_text(encoding="utf-8")
    version = re.findall(r"(?m)^version: v(\S+)$", text)[0]
    program, licence = tar_file("task", f"#!/bin/sh\necho {version}\n".encode()), tar_file("LICENSE", b"MIT\n")
    program[0].mode = 0o755
    archive = tar_gz([program, licence])
    hashes = {"sha256": archive, "binary-sha256": program[1], "license-sha256": licence[1]}
    for key, data in hashes.items():
        text = re.sub(rf"(?m)^{key}: .*$", f"{key}: {sha256_bytes(data)}", text)
    pin.write_text(text, encoding="utf-8")
    return ({"task_linux_amd64.tar.gz": archive, "task-pin.txt": text.encode(), "task-LICENSE": licence[1]},
            [f"task_version: v{version}", "task_platform: linux-amd64", "task_asset: task_linux_amd64.tar.gz",
             *(f"task_{key.replace('-', '_')}: {sha256_bytes(data)}" for key, data in hashes.items())])


def _release_and_fork(root: Path, keypairs: dict[str, Path],
                      extra_files: dict[str, bytes] | None = None) -> SimpleNamespace:
    """An upstream release bundle, its app archives with the factory's COPY src/ and scripts/
    layers, and the GitLab remote of its fork, where gap-release-1 tags a ledgered chart change.
    extra_files: more tracked files of the upstream release."""
    remote, base_dir = root / "gitlab-remote", root / "base-bundle-dir"
    remote.mkdir()
    base_dir.mkdir()
    _git(remote, "init", "-q", "-b", "main")
    task_files, task_lines = _task_tool(remote)
    base_sha = _commit(remote, {
        "scripts/airgap/bootstrap.sh": (REPO / "scripts/airgap/bootstrap.sh").read_bytes(),
        "Taskfile.yml": b"version: '3'\ntasks:\n  probe:\n    cmds: ['true']\n",
        "airgap.env.example": b"INTERNAL_REGISTRY=example\n",
        "docs/deploy.md": b"# Deploy\nbase\n",
        "charts/rosetta/values.yaml": b"replicas: 2\n",
        "src/app.py": b"X = 1\n",
        "requirements.lock.txt": b"pkg==1.0\n",
        **(extra_files or {})}, "Upstream release 1")
    _git(remote, "bundle", "create", "-q", str(base_dir / "repo.bundle"), "HEAD", "--all")

    def layer(directory: str, role_time: int) -> bytes:
        return gi.tree_layer(gi.layer_entries(
            f"app/{directory}", gi.tracked_files(remote, base_sha, directory), (),
            lambda name: gi.BUILD_TIME + role_time if name == "app" else gi.CONTEXT_TIMES[0] + role_time))

    refs = {"qdrant": "docker.io/qdrant/qdrant:v1.19.2-unprivileged",
            "openobserve": "public.ecr.aws/zinclabs/openobserve:v1.2.0",
            "otelcol": "ghcr.io/open-telemetry/otelcol:0.160.0",
            **{role: f"ghcr.io/example/rosetta-{role}:{base_sha}" for role in ("ingest", "agent")}}
    digests = {name: _make_oci_archive(base_dir / f"{name}-image.tar", name)
               for name in ("qdrant", "openobserve", "otelcol")}
    for role, role_time, workdir in (("ingest", 0, "/work"), ("agent", 5, "/app")):
        digests[role] = gi.make_app_image(
            base_dir / f"app-{role}-{base_sha}.tar", src_layer=layer("src", role_time),
            scripts_layer=layer("scripts", role_time), workdir=workdir)
    reference_docs = reference_docs_member()
    manifest = [
        f"sha: {base_sha}", *task_lines, "date: 2026-11-20T00:00:00Z", "image_format: oci-archive",
        *(line for name, ref in refs.items() for line in (
            f"{name}: {ref}", f"{name}_digest: {digests[name][0]}", f"{name}_config_digest: {digests[name][1]}")),
        "chart: qdrant-1.19.2", "chart_sha256: " + "a" * 64,
        "reference_docs: reference-docs.tar.gz", f"reference_docs_sha256: {sha256_bytes(reference_docs)}",
        "reference_docs_sets: 0", "app_registry: ghcr.io/example", "signed: true", "origin: upstream"]
    sbom = {
        "generated": "2026-11-20T00:00:00Z", "image_sha": base_sha,
        "images": [{"name": name, "ref": refs[name.removeprefix("app-")], "digest": digests[name.removeprefix("app-")][0]}
                   for name in ("qdrant", "app-ingest", "app-agent")],
        "installed_python": {
            role: {"archive_sha256": sha256_bytes((base_dir / f"app-{role}-{base_sha}.tar").read_bytes()),
                   "config_sha256": digests[role][1].removeprefix("sha256:"), "lock_sha256": "0" * 64,
                   "packages": {"pkg": "1.0"}} for role in ("agent", "ingest")}}
    for name, data in {
        "bootstrap.sh": (REPO / "scripts/airgap/bootstrap.sh").read_bytes(), **task_files,
        "reference-docs.tar.gz": reference_docs,
        "MANIFEST.txt": ("\n".join(manifest) + "\n").encode(), "PACKING_RECORD.txt": b"upstream packing record\n",
        "sbom.json": (json.dumps(sbom, indent=2, sort_keys=True) + "\n").encode(),
        "THIRD-PARTY-NOTICES.txt": b"notices\n", "sneakernet-signing.pub": keypairs["up_pub"].read_bytes(),
    }.items():
        (base_dir / name).write_bytes(data)
    members = release._expected_members(base_sha, ())
    (base_dir / "SHA256SUMS").write_text(
        "".join(f"{sha256_bytes((base_dir / m).read_bytes())}  {m}\n" for m in members), encoding="utf-8")
    sign_sums(base_dir, keypairs["up_priv"])
    base_tar = root / f"qdrant-pdf-rag-{base_sha}.tar"
    with tarfile.open(base_tar, "w:") as tf:
        for name in [*members, "SHA256SUMS", "SHA256SUMS.sig"]:
            tf.add(base_dir / name, arcname=name)
    Path(f"{base_tar}.sha256").write_text(f"{sha256_bytes(base_tar.read_bytes())}  {base_tar.name}\n", encoding="utf-8")

    _commit(remote, {"gap/README.md": b"# Gap fork\n", "gap/patches.md": b"# Gap patches\n"},
            f"Create gap fork\n\nUpstream-Release: {base_sha}")
    merge_sha = _merge_change(remote, "gap-release-1", "GL#42", {"charts/rosetta/values.yaml": b"replicas: 3\n"})
    return SimpleNamespace(root=root, remote=remote, base_dir=base_dir, base_tar=base_tar, base_sha=base_sha,
                           merge_sha=merge_sha)


def _sign(sums: Path, key: Path, signature: Path, padding: str = "pkcs1") -> Path:
    """The workstation's Vault transit signature of a checksum list, through its vault:v1:<b64> form."""
    options = ["digest:sha256", f"rsa_padding_mode:{padding}", *(["rsa_pss_saltlen:digest"] if padding == "pss" else [])]
    raw = subprocess.run(
        ["openssl", "pkeyutl", "-sign", "-inkey", str(key), *(arg for option in options for arg in ("-pkeyopt", option))],
        input=hashlib.sha256(sums.read_bytes()).digest(), capture_output=True, check=True).stdout
    signature.write_bytes(sign_vault.vault_sig_to_raw(sign_vault.raw_sig_to_vault(raw, version=1)))
    return signature


class GapTool:
    """scripts/gap/release.py on one release and its fork, with the fixture's two anchors."""

    def __init__(self, fx: SimpleNamespace, keypairs: dict[str, Path]) -> None:
        self.fx, self.keys = fx, keypairs
        self.anchors = {"upstream_pub": keypairs["up_pub"], "gap_pub": keypairs["gap_pub"], "repo_root": REPO}

    def pack(self, work: Path, tag: str = "gap-release-1", remote: Path | None = None,
             session: Path | None = None) -> dict[str, str]:
        return release.cmd_pack(
            tag=tag, remote=str(remote or self.fx.remote), base_bundle=self.fx.base_tar, work_dir=work,
            session_dir=session or self.fx.root / "empty-session", require_gap_rsa3072=True, **self.anchors)

    def assemble(self, work: Path, signature: Path) -> dict[str, str]:
        return release.cmd_assemble(work_dir=work, signature_path=signature, **self.anchors)

    def verify(self, bundle: Path, **more: str) -> dict[str, object]:
        return release.cmd_verify(bundle=bundle, base_bundle=self.fx.base_tar, **self.anchors, **more)

    def resign(self, bundle: Path, sha: str, key: str = "gap_priv", padding: str = "pkcs1",
               optional: tuple[str, ...] = ()) -> None:
        """The bundle directory's checksum list for what it holds now, signed."""
        sums = release._format_sha256sums(bundle, release._expected_members(sha, optional))
        (bundle / "SHA256SUMS").write_bytes(sums)
        _sign(bundle / "SHA256SUMS", self.keys[key], bundle / "SHA256SUMS.sig", padding)


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory, keypairs: dict[str, Path]) -> SimpleNamespace:
    """One release and its fork for all tests, which only read it, with both kinds of gap release
    packed, signed outside the pack and assembled: gap-release-1 changes the chart, so its app
    archives are the base's bytes; gap-src-1, merged after it, changes src/, so they are rebuilt.
    `packed` is the work directory as pack left it, `work` as assemble did."""
    fx = _release_and_fork(tmp_path_factory.mktemp("world"), keypairs)
    fx.src_sha = _merge_change(fx.remote, "gap-src-1", "GL#60", {"src/app.py": b"X = 2\n"})
    fx.tool = GapTool(fx, keypairs)
    for name, tag in (("chart", "gap-release-1"), ("src", "gap-src-1")):
        work, packed = fx.root / name, fx.root / f"{name}-packed"
        result = fx.tool.pack(work, tag)
        shutil.copytree(work, packed)
        signature = _sign(work / "out/SHA256SUMS", keypairs["gap_priv"], fx.root / f"{name}.sig")
        setattr(fx, name, SimpleNamespace(work=work, out=work / "out", packed=packed, result=result, signature=signature,
                                          assembled=fx.tool.assemble(work, signature)))
    return fx


def test_a_chart_change_keeps_the_app_archives(world: SimpleNamespace):
    rc, payload = release.cmd_classify(repo=str(world.remote), tag="gap-release-1", sha=None, base_sha=world.base_sha)
    assert (rc, payload["all_allowed"], payload["needs_layer_replacement"]) == (0, True, False)

    packed, out = world.chart.result, world.chart.packed / "out"
    assert (packed["sha"], packed["gap_base"], packed["gap_issue"]) == (world.merge_sha, world.base_sha, "GL#42")
    assert not (world.chart.packed / "scratch").exists() and not (out / "SHA256SUMS.sig").exists()
    for name, base_name in (("reference-docs.tar.gz",) * 2, *(
            (f"app-{role}-{world.merge_sha}.tar", f"app-{role}-{world.base_sha}.tar") for role in ("agent", "ingest"))):
        assert (out / name).read_bytes() == (world.base_dir / base_name).read_bytes(), name

    assembled = world.chart.assembled
    assert assembled["release_identity"] == packed["release_identity"]
    assert Path(assembled["tarball"] + ".sha256").read_text().split()[0] == assembled["tarball_sha256"]
    verified = world.tool.verify(Path(assembled["tarball"]), remote=str(world.remote))
    assert (verified["sha"], verified["release_identity"]) == (world.merge_sha, packed["release_identity"])
    assert verified["changed_upstream_paths"] == ["charts/rosetta/values.yaml"]


def test_pack_refuses_bastion_session_credentials_and_succeeds_once_cleared(tmp_path: Path, world: SimpleNamespace):
    session_dir = tmp_path / "session"
    priv_dir = session_dir / "private"
    priv_dir.mkdir(parents=True)

    (priv_dir / "kubeconfig").write_text("apiVersion: v1\n", encoding="utf-8")
    with pytest.raises(release.ReleaseStop, match="session kubeconfig is present"):
        world.tool.pack(tmp_path / "work", session=session_dir)
    login = (priv_dir / "kubeconfig").rename(tmp_path / "login")
    for name in ("KUBECONFIG", "REGISTRY_AUTH_FILE"):
        with pytest.raises(release.ReleaseStop, match=f"{name} points to an active credential file"):
            release.check_pack_session(session_dir, env={name: str(login)})

    (priv_dir / "auth.json").write_text("{}\n", encoding="utf-8")
    with pytest.raises(release.ReleaseStop, match="auth.json"):
        release.check_pack_session(session_dir, env={})
    (priv_dir / "auth.json").unlink()

    with pytest.raises(release.ReleaseStop, match="never holds a signing key"):
        release.check_pack_session(session_dir, env={"SNEAKERNET_SIGNING_KEY": "/tmp/key.pem"})

    release.check_pack_session(session_dir, env={})


def test_tag_binding_merge_commit_allowlist_and_ledger_refusals(
    tmp_path: Path, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    remote, tool = tmp_path / "remote", world.tool
    shutil.copytree(world.remote, remote)
    _git(remote, "reset", "-q", "--hard", world.merge_sha)

    def refused(tag: str, work: Path | None = None) -> str:
        with pytest.raises(release.ReleaseStop) as stop:
            tool.pack(work or tmp_path / tag, tag, remote)
        assert not (tmp_path / tag / "out").exists()
        return str(stop.value)

    _git(remote, "tag", "gap-light", world.merge_sha)
    assert "must be an annotated tag" in refused("gap-light")
    _git(remote, "tag", "-a", "gap-no-issue", "-m", "missing trailer", world.merge_sha)
    assert "Gap-Release: GL#" in refused("gap-no-issue")
    # An interior branch commit (not on the origin/main first-parent chain) is refused.
    _git(remote, "tag", "-a", "gap-interior", "-m", "Gap-Release: GL#42", f"{world.merge_sha}^2")
    assert "first-parent chain" in refused("gap-interior")
    _commit(remote, {"gap/README.md": b"# Direct edit\n"}, "Direct non-merge commit on main")
    _git(remote, "tag", "-a", "gap-non-merge", "-m", "Gap-Release: GL#43")
    assert "not a merge commit" in refused("gap-non-merge")
    _git(remote, "reset", "-q", "--hard", world.merge_sha)

    # A tag moved on the remote (to another merge on main) is refused in the work directory
    # that pinned the first sha, and a work directory belongs to one tag. The next ordinary
    # pack, in a fresh one, packs the commit the tag names now.
    work = tmp_path / "pinned"
    shutil.copytree(world.chart.packed, work)
    moved = _merge_change(remote, "gap-release-2", "GL#47", {"gap/README.md": b"# Gap fork\nsite note\n"}, ledger=False)
    _git(remote, "tag", "-f", "-a", "gap-release-1", "-m", "Gap release 1\n\nGap-Release: GL#42", moved)
    assert "moved" in refused("gap-release-1", work)
    assert "one work directory per tag" in refused("gap-release-2", work)
    assert (work / "request.txt").read_bytes() == (world.chart.packed / "request.txt").read_bytes()
    assert tool.pack(tmp_path / "fresh", "gap-release-1", remote)["sha"] == moved
    with pytest.raises(release.ReleaseStop, match=f"tag gap-release-1 resolves to {moved}, not"):  # after its signature
        tool.verify(world.chart.out, remote=str(remote))

    def verify_alone(tag: str, sha: str, module: object, check: str, weaker: Callable[..., object]) -> str:
        """What verify says of the bundle that a pack with the weaker check lets through."""
        out = tmp_path / f"{tag}-forced/out"
        with monkeypatch.context() as patched:
            patched.setattr(module, check, weaker)
            tool.pack(out.parent, tag, remote)
        tool.resign(out, sha)
        with pytest.raises(release.ReleaseStop) as stop:
            tool.verify(out)
        return str(stop.value)

    # An upstream-owned change that gap/patches.md does not name is refused.
    sha = _merge_change(remote, "gap-unledgered", "GL#46", {"docs/deploy.md": b"# Deploy\nchanged\n"}, ledger=False)
    assert "gap/patches.md" in refused("gap-unledgered")
    assert "gap/patches.md" in verify_alone("gap-unledgered", sha, release, "verify_ledger_proof", lambda *_: [])
    _git(remote, "reset", "-q", "--hard", moved)
    # So is one of src/ whose image layer cannot be planned: the base's image would run the old code.
    _merge_change(remote, "gap-long-name", "GL#48", {f"src/{'n' * 120}.py": b"X = 2\n"})
    assert "over 100 bytes" in refused("gap-long-name")
    _git(remote, "reset", "-q", "--hard", moved)
    # A ledgered change the allow-list refuses, too.
    sha = _merge_change(remote, "gap-subchart", "GL#50", {"charts/rosetta/charts/thirdparty-1.0.0.tgz": b"not a chart"})
    assert refused("gap-subchart") == allowlist.REFUSAL_MESSAGE
    real = allowlist.classify_paths
    assert verify_alone("gap-subchart", sha, allowlist, "classify_paths", lambda _: real(["docs/deploy.md"])) \
        == allowlist.REFUSAL_MESSAGE


def _bare(path: Path, remote: Path, sha: str) -> Path:
    """A bare repository that holds the history of `sha` alone, as its HEAD."""
    path.mkdir()
    _git(path, "init", "--bare", "-q", "-b", "main")
    _git(path, "fetch", "-q", "--no-tags", str(remote), f"{sha}:refs/heads/main")
    return path


def test_verify_tamper_and_bundle_identity_refusals(tmp_path: Path, world: SimpleNamespace):
    sha, tool = world.merge_sha, world.tool
    bare = _bare(tmp_path / "bare.git", world.remote, sha)

    def edit(name: str, change) -> Callable[[Path], None]:
        def tamper(bundle: Path) -> None:
            (bundle / name).write_bytes(change((bundle / name).read_bytes()))
            tool.resign(bundle, sha)
        return tamper

    def carriage_returns(bundle: Path) -> None:
        sums = bundle / "SHA256SUMS"
        sums.write_bytes(sums.read_bytes().replace(b"\n", b"\r\n"))
        _sign(sums, tool.keys["gap_priv"], bundle / "SHA256SUMS.sig")

    def retired_member(bundle: Path) -> None:
        (bundle / "charts-image.tar").write_bytes(b"charts")
        sums = bundle / "SHA256SUMS"
        sums.write_bytes(sums.read_bytes() + f"{sha256_bytes(b'charts')}  charts-image.tar\n".encode())
        _sign(sums, tool.keys["gap_priv"], bundle / "SHA256SUMS.sig")

    def more_refs(_: bytes) -> bytes:
        _git(bare, "bundle", "create", "-q", str(tmp_path / "refs.bundle"), "HEAD", "--all")
        return (tmp_path / "refs.bundle").read_bytes()

    def smuggled(_: bytes) -> bytes:
        """The history and one blob that no commit reaches."""
        def git(*args: str, data: bytes) -> bytes:
            return subprocess.run(["git", "-C", str(bare), *args], input=data, capture_output=True, check=True).stdout
        blob = git("hash-object", "-w", "--stdin", data=b"smuggled-unreachable-payload\n").decode()
        reached = [line.split()[0] for line in _git(bare, "rev-list", "--objects", sha).stdout.splitlines()]
        pack = git("pack-objects", "--stdout", "-q", data=("\n".join(reached) + "\n" + blob).encode())
        return f"# v2 git bundle\n{sha} HEAD\n\n".encode() + pack

    for name, tamper, message in (
        ("PSS padding", lambda bundle: tool.resign(bundle, sha, padding="pss"), "PSS padding"),
        ("the upstream key", lambda bundle: tool.resign(bundle, sha, key="up_priv"), "verification failed"),
        # What the release reader refuses reaches this tool's own lines: a second sha line (the
        # last one used to win) and a list with carriage returns.
        ("a second sha", edit("MANIFEST.txt", lambda text: text + f"sha: {sha}\n".encode()),
         "STOP: MANIFEST.txt sha is not a 40-hex commit SHA"),
        ("a list with carriage returns", carriage_returns, "STOP: SHA256SUMS contains a malformed line"),
        ("other reference docs", edit("reference-docs.tar.gz", lambda _: b"tampered-docs"),
         "reference-docs.tar.gz differs from verified base"),
        # Releases before 2026-12-25 pack this member.
        ("a retired member", retired_member,
         "the bundle carries charts-image.tar (MANIFEST charts_digest and charts_config_digest), which this release no longer reads"),
        ("another tree", edit("MANIFEST.txt", lambda text: re.sub(rb"(?m)^gap_tree: .*$", b"gap_tree: " + b"0" * 40, text)),
         "gap_tree"),
        ("more refs", edit("repo.bundle", more_refs), "only HEAD"),
        ("an unreachable object", edit("repo.bundle", smuggled), "unreachable objects"),
        # A gap MANIFEST missing one gap field is refused even when signed.
        ("no gap_issue", edit("MANIFEST.txt", lambda text: re.sub(rb"(?m)^gap_issue: .*\n", b"", text)),
         "missing or duplicates gap_issue"),
        ("a MANIFEST line added by hand", edit("MANIFEST.txt", lambda text: text + b"note: by hand\n"),
         "MANIFEST.txt does not match the deterministic regeneration"),
        ("another task runner", edit("task_linux_amd64.tar.gz", lambda _: b"other"), "task_linux_amd64.tar.gz differs from verified base"),
        ("another install script", edit("bootstrap.sh", lambda text: text + b"#\n"), "bootstrap.sh does not match tagged commit"),
        # Nothing is signed again.
        ("an unlisted file", lambda bundle: (bundle / "notes.txt").write_bytes(b"x"), "bundle holds an unlisted member"),
        ("another image archive", lambda bundle: (bundle / "qdrant-image.tar").write_bytes(b"x"),
         "bundle member qdrant-image.tar does not match its signed SHA256SUMS entry"),
    ):
        bundle = tmp_path / name
        shutil.copytree(world.chart.out, bundle)
        tamper(bundle)
        with pytest.raises(release.ReleaseStop) as stop:
            tool.verify(bundle)
        assert message in str(stop.value), name
    # An upstream bundle offered as the gap candidate does not verify with the gap anchor.
    with pytest.raises(release.ReleaseStop, match="does not match the release trust anchor for origin: gap"):
        tool.verify(world.base_tar)
    # A base bundle whose repository is at the gap release's commit.
    base = tmp_path / "base"
    shutil.copytree(world.base_dir, base)
    shutil.copy(world.chart.out / "repo.bundle", base)
    tool.resign(base, world.base_sha, key="up_priv")
    with pytest.raises(release.ReleaseStop, match="base bundle repo.bundle HEAD does not match its MANIFEST sha"):
        release.cmd_verify(bundle=world.chart.out, base_bundle=base, **tool.anchors)
    # A base bundle that also carries the chat page's image, which the candidate left out.
    shutil.copy(world.base_dir / "repo.bundle", base)
    (base / "openwebui-image.tar").write_bytes(b"image")
    tool.resign(base, world.base_sha, key="up_priv", optional=("openwebui-image.tar",))
    with pytest.raises(release.ReleaseStop, match="candidate optional image set differs from base bundle"):
        release.cmd_verify(bundle=world.chart.out, base_bundle=base, **tool.anchors)


def test_a_bundle_holds_plain_files_under_one_plain_name_each(tmp_path: Path):
    tarball, folder = tmp_path / "bundle.tar", tmp_path / "folder"
    for second, message in (("../outside.txt", "unsafe path"), ("MANIFEST.txt", "duplicate member name")):
        tarball.write_bytes(gzip.decompress(tar_gz([tar_file("MANIFEST.txt", b"x"), tar_file(second, b"y")])))
        with pytest.raises(release.ReleaseStop, match=message):
            release.inspect_and_unpack_tarball(tarball, folder)
        assert not folder.exists()
    folder.mkdir()
    (folder / "MANIFEST.txt").symlink_to(tarball)
    with pytest.raises(release.ReleaseStop, match="non-regular entry"):
        release.check_directory_inventory(folder)


def test_a_trust_anchor_lies_outside_what_it_judges_and_each_origin_has_its_own_key(tmp_path: Path, keypairs: dict[str, Path]):
    nested = tmp_path / "checkout/docs/gap.pub"
    nested.parent.mkdir(parents=True)
    for key, roots, message in (("gap_pub", (tmp_path / "checkout",), "SNEAKERNET_GAP_TRUSTED_PUB lies inside the checkout"),
                                ("up_pub", (), "hold the same key")):
        shutil.copy(keypairs[key], nested)
        with pytest.raises(release.ReleaseStop, match=message):
            release.validate_anchors(keypairs["up_pub"], nested, forbidden_roots=roots)


def test_images_the_pack_cannot_read_as_the_factory_builds_them_are_refused(tmp_path: Path, world: SimpleNamespace):
    archive = tmp_path / "agent.tar"
    for change, message in (({"corrupt_diff_id": True}, "diff_id"), ({"corrupt_diff_id": True, "plain": True}, "diff_id"),
                            ({"bad_history": True}, "history")):
        _make_oci_archive(archive, "agent", **change)
        with pytest.raises(release.ReleaseStop, match=message):
            release.verify_oci_archive_consistency(archive)
    _make_oci_archive(archive, "agent")  # consistent, but of one layer: no COPY src/ step
    with pytest.raises(release.image_layers.LayerStop, match="exactly one layer for each COPY step"):
        release.image_layers.plan_image(archive, repo=world.remote, base_sha=world.base_sha, target_sha=world.src_sha, mtime=0)


def test_release_sh_cli_contracts(tmp_path: Path, world: SimpleNamespace):
    """CLI contracts for scripts/gap/release.sh: bastion never signs, unverified checkout refused."""
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "SNEAKERNET_TRUSTED_PUB": str(world.tool.keys["up_pub"]),
           "SNEAKERNET_GAP_TRUSTED_PUB": str(world.tool.keys["gap_pub"])}
    for args, refusal in (
        (["sign"], "STOP: signing never runs in the bastion"),
        # Without the CI_REHEARSAL opt-out.
        (["verify", "--bundle", str(world.base_tar), "--base-bundle", str(world.base_tar)],
         "executing workspace is not a verified signed release"),
        (["assemble", "--work-dir", str(world.chart.work), "--signature", str(world.chart.signature)],
         "executing workspace is not a verified signed release"),
        (["classify", "--repo", str(world.remote), "--tag", "gap-release-1", "--base-sha", world.base_sha, "--json"], None),
    ):
        proc = subprocess.run(["sh", str(REPO / "scripts/gap/release.sh"), *args], env=env, capture_output=True,
                              text=True, check=False)
        # The refusal is the last word: nothing ran after it.
        assert proc.returncode == (1 if refusal else 0), proc.stderr
        assert (refusal or "") in (proc.stderr.splitlines() or [""])[-1], proc.stderr
    assert json.loads(proc.stdout)["all_allowed"] is True


def test_one_release_identity_per_tag_refuses_a_second_signed_bundle(tmp_path: Path, world: SimpleNamespace):
    """Write-once: once a tag's SHA256SUMS is signed, a different SHA256SUMS for that tag (here a
    second, differently encoded repo.bundle of the same commit, which verifies as well as the
    first) is refused; the signed release stays assemblable."""
    sha, tool, first, work = world.merge_sha, world.tool, world.chart.assembled, tmp_path / "work"
    shutil.copytree(world.chart.work, work)
    out, request = work / "out", work / "request.txt"
    _git(_bare(tmp_path / "bare.git", world.remote, sha), "-c", "pack.compression=0", "bundle", "create", "-q",
         str(out / "repo.bundle"), "HEAD")
    assert (out / "repo.bundle").read_bytes() != (world.chart.out / "repo.bundle").read_bytes()
    tool.resign(out, sha)
    assert tool.verify(out)["sha"] == sha

    second, marker = sha256_bytes((out / "SHA256SUMS").read_bytes()), work / "signed.sha256"
    marker.unlink()
    with pytest.raises(release.ReleaseStop, match="SHA256SUMS differs from request.txt release_identity"):
        tool.assemble(work, out / "SHA256SUMS.sig")  # a list that changed after the pack
    marker.write_text(first["release_identity"] + "\n", encoding="utf-8")
    request.write_text(request.read_text().replace(first["release_identity"], second), encoding="utf-8")
    signature = (out / "SHA256SUMS.sig").rename(tmp_path / "second.sig")
    with pytest.raises(release.ReleaseStop, match="already signed for this tag"):
        tool.assemble(work, signature)
    assert marker.read_text().strip() == first["release_identity"] != second
    assert not (out / "SHA256SUMS.sig").exists()

    # So is a pack whose content is not the signed one.
    shutil.rmtree(out)
    marker.write_text(second + "\n", encoding="utf-8")
    with pytest.raises(release.ReleaseStop, match=f"already signed with release identity {second}"):
        tool.pack(work)
    marker.write_text(first["release_identity"] + "\n", encoding="utf-8")

    # The next ordinary run with the signed members assembles the same release again.
    shutil.rmtree(out)
    shutil.copytree(world.chart.out, out)
    shutil.copy(world.chart.work / "request.txt", request)
    again = tool.assemble(work, world.chart.signature)
    assert (again["release_identity"], again["tarball_sha256"]) == (first["release_identity"], first["tarball_sha256"])


def _installed_release(root: Path, up_priv: Path) -> Path:
    """A verified signed release workspace as bootstrap leaves it: a git checkout
    of the release scripts whose HEAD equals the signed dist/MANIFEST.txt sha."""
    from tests.helpers_airgap import write_signed_manifest

    for rel in ("scripts/airgap/common.sh", "scripts/airgap/env_file.py", "scripts/airgap/image_manifest.py",
                "scripts/airgap/release_facts.py", "scripts/gap/release.sh",
                "scripts/gap/release.py", "scripts/gap/allowlist.py", "scripts/gap/sign_vault.py",
                "scripts/gap/image_layers.py"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, root / rel)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "installed release")
    head = _git(root, "rev-parse", "HEAD").stdout.strip()
    write_signed_manifest(root / "dist", f"sha: {head}\n", key=up_priv)
    return root


def test_release_sh_verify_runs_from_a_verified_installed_release_only(tmp_path: Path, world: SimpleNamespace):
    """release.sh runs the release guard on its own
    workspace first, from any working directory; an edited installed release
    is refused before release.py runs, and the restored one verifies again."""
    keypairs = world.tool.keys
    installed = _installed_release(tmp_path / "installed", keypairs["up_priv"])
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path),
           "SNEAKERNET_TRUSTED_PUB": str(keypairs["up_pub"]),
           "SNEAKERNET_GAP_TRUSTED_PUB": str(keypairs["gap_pub"])}

    # The workspace's own settings are not read: common.sh would stop at this line.
    (installed / "airgap.env").write_text("no setting\n", encoding="utf-8")

    def verify(**shell: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", str(installed / "scripts/gap/release.sh"), "verify",
             "--bundle", world.chart.assembled["tarball"], "--base-bundle", str(world.base_tar)],
            env={**env, **shell}, cwd=tmp_path, capture_output=True, text=True, check=False,
        )

    ok = verify()
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert f"VERIFIED {world.merge_sha} " in ok.stdout

    with (installed / "scripts/gap/release.py").open("a", encoding="utf-8") as fh:
        fh.write("\n# edited after install\n")
    edited = verify(AIRGAP_DRYRUN="1")
    assert edited.returncode == 1
    assert "executing workspace is not a verified signed release" in edited.stderr
    assert "VERIFIED" not in edited.stdout

    _git(installed, "checkout", "--", "scripts/gap/release.py")
    assert verify().returncode == 0


# --- rehearse-check: the target the deploy will use ----------
#
# Each workspace is a bare tree holding a copy of the shipped common.sh and an
# untracked airgap.env, so the check resolves NAMESPACE, INTERNAL_REGISTRY, KC
# and the kube context through the deploy's own code. The fake kubectl answers
# `config current-context` from a file and lists objects per namespace, logging
# every namespace it is asked about.

_FAKE_KUBECTL = """#!/bin/sh
ctx=${KUBECONFIG:-$FAKE_KUBE_CTX}
case "$*" in *"config current-context")
    [ -s "$ctx" ] || exit 1
    cat "$ctx"
    exit 0 ;;
esac
printf '%s %s %s\n' "$2" "$4" "$(cat "$ctx")" >> "$FAKE_KUBE_LOG"
if [ -n "${FAKE_KUBE_RAW:-}" ]; then
    cat "$FAKE_KUBE_RAW"
    exit 0
fi
if [ -f "$FAKE_KUBE_DIR/$2.json" ]; then cat "$FAKE_KUBE_DIR/$2.json"; else echo '{"items": []}'; fi
"""
_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_C = "sha256:" + "c" * 64
LIVE_NS, REH_NS = "rosetta-prod", "rosetta-reh"
LIVE_REG, REH_REG = "reg.example/rosetta", "reg.example/rosetta-reh"
CTX = "rosetta/api-site-example:6443/operator"


class RehearsalSites:
    """An installed (live) workspace, a rehearsal workspace and a fake cluster."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.kubectl, self.log, self.kube_dir = root / "kubectl", root / "kubectl.log", root / "cluster"
        self.kubectl.write_text(_FAKE_KUBECTL, encoding="utf-8")
        self.kubectl.chmod(0o755)
        self.log.touch()
        self.kube_dir.mkdir()
        self.installed = self.workspace("installed", NAMESPACE=LIVE_NS, INTERNAL_REGISTRY=LIVE_REG)
        self.rehearsal = self.workspace("rehearsal", NAMESPACE=REH_NS, INTERNAL_REGISTRY=REH_REG)
        for name, text in (("context", CTX), ("live.kubeconfig", "live-ctx"), ("facts.txt", f"qdrant_digest: {_DIGEST_A}")):
            (root / name).write_text(text + "\n", encoding="utf-8")
        self.env = {"PATH": os.environ["PATH"], "HOME": str(root), "FAKE_KUBE_CTX": str(root / "context"),
                    "FAKE_KUBE_DIR": str(self.kube_dir), "FAKE_KUBE_LOG": str(self.log)}

    def workspace(self, name: str, **values: str) -> Path:
        ws = self.root / name
        (ws / "scripts/airgap").mkdir(parents=True)
        for script in ("common.sh", "env_file.py"):
            shutil.copy2(REPO / "scripts/airgap" / script, ws / "scripts/airgap" / script)
        self.write_env(ws, values)
        return ws

    def write_env(self, ws: Path, values: dict[str, str]) -> None:
        (ws / "airgap.env").write_text(
            "".join(f"{key}='{value}'\n" for key, value in {"KC": str(self.kubectl), **values}.items()), encoding="utf-8")

    def typed(self, **changes: str) -> dict[str, str]:
        """What the operator types: by default, what both workspaces resolve to."""
        return {"rehearsal_workspace": str(self.rehearsal), "installed_workspace": str(self.installed),
                "rehearsal_namespace": REH_NS, "prod_namespace": LIVE_NS, "rehearsal_registry": REH_REG,
                "prod_registry": LIVE_REG, "kube_context": CTX, "candidate_manifest": str(self.root / "facts.txt"),
                "installed_manifest": str(self.root / "facts.txt"), **changes}

    def check(self, env: dict[str, str] | None = None, **typed: str) -> dict[str, object]:
        values = {key: Path(value) if key.endswith(("workspace", "manifest")) else value
                  for key, value in self.typed(**typed).items()}
        return release.cmd_rehearse_check(**values, env={**self.env, **(env or {})})

    def refusal(self, env: dict[str, str] | None = None, **typed: str) -> str:
        with pytest.raises(release.ReleaseStop) as stop:
            self.check(env, **typed)
        return str(stop.value)

    def listed(self) -> set[tuple[str, str]]:
        """The namespace and the kube context of each listing the cluster was asked for."""
        return {(line.split(" ", 2)[0], line.split(" ", 2)[2]) for line in self.log.read_text(encoding="utf-8").splitlines()}


@pytest.fixture
def sites(tmp_path: Path) -> RehearsalSites:
    return RehearsalSites(tmp_path)


def _targets(**rehearsal: str) -> tuple[release.DeployTarget, release.DeployTarget]:
    """The rehearsal's and the installed workspace's deploy targets, as they resolve by default."""
    def target(name: str, namespace: str, values: dict[str, str]) -> release.DeployTarget:
        return release.DeployTarget(**{
            "workspace": Path(name), "raw_namespace": namespace, "namespace": namespace, "qdrant_release": "qdrant",
            "kc": "kubectl", "context": CTX, "helm_kubecontext": "", "kubeconfig": None, "manifest": "", **values})
    return target("rehearsal", REH_NS, {"registry": REH_REG, **rehearsal}), target("installed", LIVE_NS, {"registry": LIVE_REG})


def test_rehearse_check_reports_the_effective_target_or_that_it_is_not_empty(sites: RehearsalSites):
    for workspace, target in zip((sites.rehearsal, sites.installed), _targets(), strict=True):
        assert release.resolve_deploy_target(workspace, "", sites.env) == dataclasses.replace(
            target, workspace=workspace, kc=str(sites.kubectl))

    command = ["sh", str(REPO / "scripts/gap/release.sh"), "rehearse-check",
               *(word for key, value in sites.typed().items() for word in (f"--{key.replace('_', '-')}", value))]
    proc = subprocess.run(command, env=sites.env, capture_output=True, text=True, check=False, timeout=60)
    assert (proc.returncode, proc.stdout) == (0, (
        f"REHEARSE READY namespace={REH_NS} registry={REH_REG} context={CTX} "
        "qdrant_release=qdrant app_release=mainframe-rag\n")), proc.stderr
    # The emptiness check asked the deploy's KC about the effective namespace only.
    assert sites.listed() == {(REH_NS, CTX)}
    assert {line.split(" ")[1] for line in sites.log.read_text(encoding="utf-8").splitlines()} == {
        "deployments.apps", "statefulsets.apps", "jobs.batch", "pods", "pvc", "secrets"}

    (sites.kube_dir / f"{REH_NS}.json").write_text(
        '{"items": [{"kind": "Deployment", "metadata": {"name": "rag-agent"}}]}', encoding="utf-8")
    proc = subprocess.run(command, env=sites.env, capture_output=True, text=True, check=False, timeout=60)
    assert (proc.returncode, proc.stdout) == (1, "") and "Traceback" not in proc.stderr
    assert f"STOP: rehearsal refused: target namespace {REH_NS} is not empty" in proc.stderr


_WOULD_HIT_LIVE = "the rehearsal deploy would target the installed release's namespace"


# What the operator typed is right in each row: the refusal comes from what the deploy would do.
@pytest.mark.parametrize("env, airgap_env, typed, message", [
    # In the deploy, NAMESPACE in the environment wins over the rehearsal workspace's airgap.env,
    # and AIRGAP_ENV selects a file (here the live one) over ./airgap.env in both workspaces.
    ({"NAMESPACE": LIVE_NS, "INTERNAL_REGISTRY": LIVE_REG}, {}, {}, _WOULD_HIT_LIVE),
    ({"AIRGAP_ENV": "{root}/installed/airgap.env"}, {}, {}, _WOULD_HIT_LIVE),
    ({}, {"NAMESPACE": LIVE_NS}, {}, _WOULD_HIT_LIVE),
    # deploy.sh defaults NAMESPACE to mainframe-rag; the check never accepts the default.
    ({}, {"NAMESPACE": None}, {"rehearsal_namespace": "mainframe-rag"}, "NAMESPACE is not set for the rehearsal workspace"),
    ({}, {"NAMESPACE": ""}, {"rehearsal_namespace": "mainframe-rag"}, "NAMESPACE is not set for the rehearsal workspace"),
    ({}, {"INTERNAL_REGISTRY": None}, {}, "INTERNAL_REGISTRY is not set for the rehearsal workspace"),
    ({}, {"KC": "{root}/kubectl --context x"}, {}, "KC must name one command"),
    ({"FAKE_KUBE_CTX": "/dev/null"}, {}, {}, "no current kube context"),
    # Helm reads HELM_KUBECONTEXT, from the environment or from what airgap.env exports;
    # kubectl does not: the deploy would split clusters.
    ({"HELM_KUBECONTEXT": "other"}, {}, {}, "HELM_KUBECONTEXT names another context"),
    ({}, {"export HELM_KUBECONTEXT": "live-ctx"}, {}, "HELM_KUBECONTEXT names another context"),
    # KUBECONFIG exported from the rehearsal airgap.env selects the deploy's cluster.
    ({}, {"export KUBECONFIG": "{root}/live.kubeconfig"}, {}, "--kube-context does not match"),
    ({}, {}, {"rehearsal_workspace": "{root}/cluster"}, "not a release workspace"),
    # A workspace whose airgap.env makes common.sh die is refused, not trusted.
    ({}, {"AIRGAP_DRYRUN": "maybe"}, {}, "cannot resolve the deploy target of the rehearsal workspace"),
    ({}, {}, {"rehearsal_workspace": "{root}/installed", "rehearsal_namespace": LIVE_NS, "rehearsal_registry": LIVE_REG},
     "the rehearsal workspace is the installed workspace"),
])
def test_rehearse_check_refuses_what_the_deploy_would_resolve_to(sites: RehearsalSites, env, airgap_env, typed, message):
    def placed(values: dict[str, str | None]) -> dict[str, str]:
        return {key: value.replace("{root}", str(sites.root)) for key, value in values.items() if value is not None}

    sites.write_env(sites.rehearsal, placed({"NAMESPACE": REH_NS, "INTERNAL_REGISTRY": REH_REG, **airgap_env}))
    assert message in sites.refusal(placed(env), **placed(typed))
    assert sites.listed() == set()


def test_rehearse_check_lists_with_the_kubeconfig_exported_from_airgap_env(sites: RehearsalSites):
    """The emptiness listing runs on the deploy's cluster, never on the one the operator's shell
    happens to use."""
    sites.write_env(sites.rehearsal, {"NAMESPACE": REH_NS, "INTERNAL_REGISTRY": REH_REG,
                                      "export KUBECONFIG": str(sites.root / "live.kubeconfig")})
    assert sites.check(kube_context="live-ctx")["context"] == "live-ctx"
    assert sites.listed() == {(REH_NS, "live-ctx")}


def test_rehearse_check_refuses_other_typed_values_and_an_unreadable_listing(
    sites: RehearsalSites, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(release, "_resolve_both", lambda *_: _targets(kc=str(sites.kubectl), workspace=sites.rehearsal))
    for flag, value in (("rehearsal_namespace", "rosetta-reh-2"), ("rehearsal_namespace", f" {REH_NS}"),
                        ("prod_namespace", "rosetta-other"), ("rehearsal_registry", "reg.example/other"),
                        ("prod_registry", "reg.example/other"), ("kube_context", "other-context")):
        assert f"--{flag.replace('_', '-')} does not match" in sites.refusal(**{flag: value}), value
    assert sites.listed() == set()

    listing = sites.root / "raw.json"
    for text in ("", "not json", "[]", '{"items": {}}', '{"items": ["rag-agent"]}', '{"items": [{"metadata": []}]}'):
        listing.write_text(text, encoding="utf-8")
        assert re.fullmatch(r"STOP: rehearsal refused: the \S+ listing (is not JSON|is not a Kubernetes List|holds a malformed object)",
                            sites.refusal({"FAKE_KUBE_RAW": str(listing)})), text


def test_rehearse_check_judges_the_fixed_tag_images_of_a_shared_registry(tmp_path: Path):
    """The release reader reads both MANIFESTs: a digest one names twice is no fact for any stage,
    so the check does not pick one of the two lines (the last one used to win)."""
    same, changed = f"qdrant_digest: {_DIGEST_A}\n", f"qdrant_digest: {_DIGEST_C}\n"

    def judged(registry: str, candidate: str, installed: str = same, **rehearsal: str) -> str | list[str]:
        for name, text in (("candidate", candidate), ("installed", installed)):
            (tmp_path / name).write_bytes(text.encode())
        try:
            return release.judge_rehearsal_target(*_targets(registry=registry, **rehearsal), candidate_manifest=tmp_path / "candidate",
                                                  installed_manifest=tmp_path / "installed")
        except release.ReleaseStop as stop:
            return str(stop)

    assert judged(REH_REG, changed) == ["qdrant_digest"]
    assert _WOULD_HIT_LIVE in judged(REH_REG, same, namespace=LIVE_NS.upper())
    for spelling in (LIVE_REG, "REG.example/rosetta", "reg.example:443/rosetta", "reg.example/rosetta/"):
        assert "changes a fixed-tag third-party image while sharing INTERNAL_REGISTRY" in judged(spelling, changed), spelling
        assert judged(spelling, same) == [], spelling
    assert judged(LIVE_REG, changed + same) == "STOP: rehearsal refused: the candidate MANIFEST is unreadable"
    assert judged(LIVE_REG, same, same + same) == "STOP: rehearsal refused: the installed MANIFEST is unreadable"
    for text in (same.replace("\n", "\r\n"), same + "note: a\rjunk\n", same + "note: a\x0cjunk\n"):
        assert judged(LIVE_REG, text) == "STOP: MANIFEST.txt contains a malformed line"


def test_rehearse_check_resolver_is_the_deploys_only_target_resolution():
    """The resolver sources common.sh and repeats one deploy.sh line (KC). Pin that
    nothing else in scripts/airgap assigns the target variables, so a new override
    in the deploy path cannot leave rehearse-check resolving something else."""
    assigns = re.compile(r"^\s*(?:export\s+)?(NAMESPACE|INTERNAL_REGISTRY|QDRANT_RELEASE|KC)=(.*)$")
    found = set()
    for path in sorted((REPO / "scripts/airgap").glob("*.sh")):
        for line in path.read_text(encoding="utf-8").splitlines():
            match = assigns.match(line)
            if match:
                found.add((path.name, match.group(1), match.group(2).strip()))
    deploy_side = {(n, v, a) for n, v, a in found if n in ("common.sh", "deploy.sh", "load.sh", "pipeline.sh")}
    assert deploy_side == {
        ("common.sh", "INTERNAL_REGISTRY", "${INTERNAL_REGISTRY:-}"),
        ("common.sh", "NAMESPACE", "${NAMESPACE:-mainframe-rag}"),
        ("common.sh", "QDRANT_RELEASE", "${QDRANT_RELEASE:-qdrant}"),
        ("deploy.sh", "KC", "${KC:-$(kc)}"),
        ("pipeline.sh", "KC", "${KC:-$(kc)}"),
    }
    assert "KC=${KC:-$(kc)}" in release._RESOLVE_DEPLOY_TARGET_SH
    assert "resolve_aliases" in release._RESOLVE_DEPLOY_TARGET_SH


def test_member_set_and_manifest_fields_match_pack_sh(world: SimpleNamespace):
    """The member inventory and MANIFEST fields here are pinned to what pack.sh
    signs (derived independently from pack.sh by scripts/extension_surface.py),
    so a real upstream base bundle is not refused and the fixture stays faithful."""
    from scripts import extension_surface

    layout = extension_surface.bundle_layout(REPO)
    asset = next(line.split(":", 1)[1].strip()
                 for line in (REPO / "scripts/tools/task-pin.txt").read_text(encoding="utf-8").splitlines()
                 if line.startswith("asset:"))
    sha = "a" * 40
    packed = {item.split(" ", 1)[1].replace("{IMAGE_SHA}", sha).replace("{TASK_ASSET}", asset)
              for item in layout if item.startswith("member ")}
    assert set(release._expected_members(sha, release.OPTIONAL_IMAGE_MEMBERS)) == packed - {
        "SHA256SUMS", "SHA256SUMS.sig"}
    assert set(release.OPTIONAL_IMAGE_MEMBERS) <= packed

    fields = {item.split(" ", 1)[1] for item in layout if item.startswith("manifest ")}
    rendered = release.render_gap_manifest(
        "", sha=sha, commit_date="d", gap_base=sha, gap_issue="GL#1", gap_tag="t", gap_tree=sha,
        ingest_digest="x", ingest_config_digest="x", agent_digest="x", agent_config_digest="x")
    assert {line.split(": ", 1)[0] for line in rendered.splitlines()} <= fields

    base_keys = set(release.parse_manifest((world.base_dir / "MANIFEST.txt").read_text())[0])
    optional = {f for f in fields if f.startswith(("openwebui", "decompiler"))}
    assert base_keys == fields - optional - set(release.GAP_MANIFEST_FIELDS)


# --- layer replacement ----------------------------------------------------------


def _stop(call, *args) -> str:
    with pytest.raises(release.ReleaseStop) as stop:
        call(*args)
    return str(stop.value)


def test_release_tool_prints_its_own_lines_for_what_the_release_reader_refuses():
    """release.py reads MANIFEST.txt and SHA256SUMS through the release reader; each refusal
    keeps the line this tool printed before, and the strictest reading applies."""
    entry = "ab" * 32 + "  repo.bundle\n"
    assert release.parse_sha256sums(entry + "cd" * 32 + "  sbom.json\n") == {"repo.bundle": "ab" * 32, "sbom.json": "cd" * 32}
    malformed = "STOP: SHA256SUMS contains a malformed line"
    for text, line in [
        (entry.replace("\n", "\r\n"), malformed),
        (entry.replace("  ", " "), malformed),
        (entry.replace("  ", "\t"), malformed),
        (entry.replace("  ", " *"), malformed),
        (entry.replace("\n", " x\n"), malformed),
        (entry.upper().replace("REPO.BUNDLE", "repo.bundle"), malformed),
        ("# checksums\n" + entry, malformed),
        (entry + "\n", "STOP: SHA256SUMS contains a blank line"),
        (entry + entry, "STOP: SHA256SUMS lists repo.bundle more than once"),
    ]:
        assert _stop(release.parse_sha256sums, text) == line, text

    sha = "a" * 40
    upstream = f"sha: {sha}\norigin: upstream\n"
    gap = f"sha: {sha}\norigin: gap\ngap_base: {sha}\ngap_issue: GL#1\ngap_tag: gap-release-1\ngap_tree: {sha}\n"
    assert release.check_manifest_gap_consistency(upstream + "date: 1\ndate: 2\n", "upstream") == {
        "sha": sha, "origin": "upstream", "date": "2"}
    assert release.check_manifest_gap_consistency(gap, "gap")["gap_tag"] == "gap-release-1"
    one_origin = "STOP: MANIFEST.txt must declare exactly one origin: "
    carries = "STOP: MANIFEST.txt declares origin: upstream but carries gap release metadata (gap_base/gap_issue/gap_tag/gap_tree)"
    for text, origin, line in [
        (upstream + "note\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "\x1c\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream.replace("\n", "\r\n"), "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        # A value that holds a character at which another reader ends a line, then more text.
        (upstream + "note: a\rjunk\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\x0cjunk\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\rsha: " + "f" * 40 + "\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\N{LINE SEPARATOR}sha: " + "f" * 40 + "\n", "upstream",
         "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\x0corigin: gap\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\x00b\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "note: a\tb\n", "upstream", "STOP: MANIFEST.txt contains a malformed line"),
        (upstream + "origin: upstream\n", "upstream", one_origin + "upstream"),
        (upstream + "origin:x: y\n", "upstream", one_origin + "upstream"),
        (upstream, "gap", one_origin + "gap"),
        (gap, "upstream", one_origin + "upstream"),
        (upstream + "gap_tag: gap-release-1\n", "upstream", carries),
        (upstream + "gap_base:x: y\n", "upstream", carries),
        (gap.replace("gap_issue: GL#1\n", ""), "gap", "STOP: MANIFEST.txt declares origin: gap but is missing or duplicates gap_issue"),
        (gap + "gap_tag: gap-release-1\n", "gap", "STOP: MANIFEST.txt declares origin: gap but is missing or duplicates gap_tag"),
        (gap + "gap_tree:x: y\n", "gap", "STOP: MANIFEST.txt declares origin: gap but is missing or duplicates gap_tree"),
        (gap.replace(f"gap_base: {sha}", "gap_base: main"), "gap", "STOP: MANIFEST.txt gap_base is not a 40-hex commit SHA"),
        (gap.replace(f"gap_tree: {sha}", f"gap_tree: {sha}0"), "gap", "STOP: MANIFEST.txt gap_tree is not a 40-hex tree ID"),
        (gap.replace("GL#1", "#1"), "gap", "STOP: MANIFEST.txt gap_issue must match GL#<digits>"),
        (gap.replace("gap-release-1", "gap release"), "gap", "STOP: MANIFEST.txt gap_tag has invalid characters"),
    ]:
        assert _stop(release.check_manifest_gap_consistency, text, origin) == line, text


def test_src_change_replaces_the_app_layers_end_to_end(tmp_path: Path, world: SimpleNamespace):
    sha, base_dir, out = world.src_sha, world.base_dir, world.src.out
    rc, payload = release.cmd_classify(repo=str(world.remote), tag="gap-src-1", sha=None, base_sha=world.base_sha)
    assert rc == 0 and payload["needs_layer_replacement"] is True

    manifest, base_manifest = (release.parse_manifest((bundle / "MANIFEST.txt").read_text(encoding="utf-8"))[0]
                               for bundle in (out, base_dir))
    sbom = json.loads((out / "sbom.json").read_text(encoding="utf-8"))
    src_layers = {}
    for role in ("agent", "ingest"):
        member = out / f"app-{role}-{sha}.tar"
        digest, cfg_digest, count = release.verify_oci_archive_consistency(member)
        assert (digest, cfg_digest) == (manifest[f"{role}_digest"], manifest[f"{role}_config_digest"])
        assert digest != base_manifest[f"{role}_digest"] and count == 6
        new, _, _, blobs = gi.read_image(member)
        base_image = gi.read_image(base_dir / f"app-{role}-{world.base_sha}.tar")[0]
        # Only the COPY src/ layer differs; it is uncompressed and holds the tagged file.
        assert [d for k, d in enumerate(new["layers"]) if k != 2] == [
            d for k, d in enumerate(base_image["layers"]) if k != 2]
        assert new["layers"][2]["mediaType"] == "application/vnd.oci.image.layer.v1.tar"
        src_layers[role] = blobs[new["layers"][2]["digest"]]
        with tarfile.open(fileobj=io.BytesIO(src_layers[role])) as tf:
            app_py = tf.extractfile("app/src/app.py")
            assert app_py is not None and app_py.read() == b"X = 2\n"
        inventory = sbom["installed_python"][role]
        assert inventory["archive_sha256"] == sha256_bytes(member.read_bytes())
        assert inventory["config_sha256"] == cfg_digest[len("sha256:"):]
        assert inventory["packages"] == {"pkg": "1.0"}
    assert src_layers["agent"] == src_layers["ingest"]
    record = (out / "PACKING_RECORD.txt").read_text(encoding="utf-8")
    assert "Replaced Layers:  2" in record
    assert "agent layer 2 (COPY src/ /app/src/ # buildkit): sha256:" in record
    assert "STALE IMAGE TIMESTAMPS" in record and "(layer 2 rebuilt from the tagged commit" in record

    tarball = Path(world.src.assembled["tarball"])
    verified = world.tool.verify(tarball, remote=str(world.remote))
    assert (verified["sha"], verified["release_identity"]) == (sha, world.src.result["release_identity"])

    # The unchanged bootstrap.sh accepts the assembled gap bundle with both anchors.
    boot_dir = tmp_path / "boot"
    with tarfile.open(tarball, "r:") as tf:
        tf.extractall(boot_dir, filter="data")
    proc = subprocess.run(["sh", "bootstrap.sh"], cwd=boot_dir, capture_output=True, text=True, check=False, env={
        "PATH": os.environ["PATH"], "HOME": str(tmp_path), "SNEAKERNET_TRUSTED_PUB": str(world.tool.keys["up_pub"]),
        "SNEAKERNET_GAP_TRUSTED_PUB": str(world.tool.keys["gap_pub"])})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    tree = boot_dir / "qdrant-pdf-rag"
    assert (tree / "src/app.py").read_text() == "X = 2\n"
    assert (tree / "charts/rosetta/values.yaml").read_text() == "replicas: 3\n"


def test_a_rerun_after_a_crash_converges_and_foreign_app_archives_are_refused(
    tmp_path: Path, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    sha, tool, work, agent = world.src_sha, world.tool, tmp_path / "work", f"app-agent-{world.src_sha}.tar"
    shutil.copytree(world.src.packed, work)
    out, identity = work / "out", world.src.result["release_identity"]

    # Crash after writing some members: the rerun writes the same bytes and clears the leftovers.
    for victim in (agent, "MANIFEST.txt", "PACKING_RECORD.txt", "sbom.json", "SHA256SUMS", "qdrant-image.tar"):
        (out / victim).unlink()
    (work / "out.partial").mkdir(exist_ok=True)
    (work / "out.partial" / f"{agent}.tmp.1").write_bytes(b"torn")
    (work / "scratch/base-bundle").mkdir(parents=True)
    assert tool.pack(work, "gap-src-1")["release_identity"] == identity
    assert not (work / "out.partial").exists() and not (work / "scratch").exists()

    # An app archive that is not the rebuilt one, byte for byte, is refused by pack, which leaves it
    # as it is, and by verify in a signed bundle: the base's under the new name, and one that
    # holds the same image (manifest, config, blobs).
    rebuilt = (out / agent).read_bytes()
    for name, foreign in (("base", (world.base_dir / f"app-agent-{world.base_sha}.tar").read_bytes()),
                          ("same-image", rebuilt + b"trailing bytes after the end of the archive")):
        (out / agent).write_bytes(foreign)
        with pytest.raises(release.ReleaseStop, match="already exists with different content"):
            tool.pack(work, "gap-src-1")
        assert (out / agent).read_bytes() == foreign, name
        shutil.copytree(out, tmp_path / name)
        tool.resign(tmp_path / name, sha)
        with pytest.raises(release.ReleaseStop, match="does not hold the layers rebuilt from the tagged commit"):
            tool.verify(tmp_path / name)
    (out / agent).write_bytes(rebuilt)
    assert tool.pack(work, "gap-src-1")["release_identity"] == identity

    # A layer the tool would replace while the allow-list flags no path entering it is refused.
    real = allowlist.classify_paths
    monkeypatch.setattr(allowlist, "classify_paths", lambda paths: real([p for p in paths if not p.startswith("src/")]))
    with pytest.raises(release.ReleaseStop) as exc:
        tool.pack(tmp_path / "w-model", "gap-src-1")
    assert str(exc.value) == release.LAYER_MODEL_DISAGREES
    assert not (tmp_path / "w-model" / "out").exists()


def test_verify_refuses_a_class_a_release_whose_app_archive_is_not_the_base_bytes(
    tmp_path: Path, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    """The bundle is otherwise self-consistent (pack derived MANIFEST, sbom and packing
    record from the foreign member, re-signed), so this guard is the only refusal."""
    foreign = world.base_dir / f"app-ingest-{world.base_sha}.tar"
    real_copy = release._write_once_copy

    def copy_foreign_agent(out_dir: Path, name: str, src: Path, expected_sha256: str) -> None:
        if name.startswith("app-agent-"):
            src, expected_sha256 = foreign, sha256_bytes(foreign.read_bytes())
        real_copy(out_dir, name, src, expected_sha256)

    out = tmp_path / "work/out"
    monkeypatch.setattr(release, "_write_once_copy", copy_foreign_agent)
    world.tool.pack(out.parent)
    monkeypatch.undo()
    assert (out / f"app-agent-{world.merge_sha}.tar").read_bytes() == foreign.read_bytes()
    world.tool.resign(out, world.merge_sha)
    with pytest.raises(release.ReleaseStop) as exc:
        world.tool.verify(out)
    assert str(exc.value) == "STOP: app-agent archive differs from base bundle although the tagged tree replaces no layer"


# --- the ledger proof by content ---------------------------------------------


def _ledger_repo(tmp_path: Path) -> tuple[Path, str]:
    """A fork stand-in: an upstream base commit, then the site layer."""
    repo = tmp_path / "ledger"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("".join(f"a {n}\n" for n in range(1, 21)), encoding="utf-8")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Upstream base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "gap").mkdir()
    (repo / "gap/patches.md").write_text("# Gap patches\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"Create the gap fork\n\nUpstream-Release: {base}")
    return repo, base


def _edit_line(repo: Path, name: str, number: int, text: str, message: str) -> str:
    rows = (repo / name).read_text(encoding="utf-8").splitlines(keepends=True)
    rows[number - 1] = text + "\n"
    (repo / name).write_text("".join(rows), encoding="utf-8")
    _git(repo, "commit", "-q", "-am", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _ledger(repo: Path, section: bytes) -> str:
    path = repo / "gap/patches.md"
    path.write_bytes(path.read_bytes() + section)
    _git(repo, "commit", "-q", "-am", "Ledger")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def test_ledger_proof_refuses_an_unledgered_line_on_a_ledgered_path_until_main_reverts_it(tmp_path: Path):
    repo, base = _ledger_repo(tmp_path)
    patch = _edit_line(repo, "a.txt", 3, "gap 3", "Gap patch\n\nGap-Patch: GL#7")
    _ledger(repo, f"## GL#7 {patch}\n- path: a.txt\n".encode())
    stray = _edit_line(repo, "a.txt", 15, "unledgered", "Unledgered")
    _git(repo, "replace", stray, f"{stray}^")  # git would now show the clean commit before it

    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(repo, base, stray)

    assert str(refused.value) == ("STOP: upstream-owned content differs from gap_base plus the ledgered patches in: a.txt "
                                  "— ledger every upstream-owned change or revert it on main")
    _git(repo, "replace", "-d", stray)
    _git(repo, "revert", "--no-edit", stray)
    assert release.verify_ledger_proof(repo, base, _git(repo, "rev-parse", "HEAD").stdout.strip()) == ["a.txt"]


def test_ledger_proof_accepts_patches_merged_from_one_base_and_a_site_layer_only_entry(tmp_path: Path):
    """Two patches branched from the same commit change nearby lines of one
    file and merge cleanly; replayed in ledger order they still compose."""
    repo, base = _ledger_repo(tmp_path)
    fork = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "switch", "-q", "-c", "one", fork)
    one = _edit_line(repo, "a.txt", 5, "gap 5", "One\n\nGap-Patch: GL#8")
    _git(repo, "switch", "-q", "-c", "two", fork)
    two = _edit_line(repo, "a.txt", 7, "gap 7", "Two\n\nGap-Patch: GL#9")
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge one", "one")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge two", "two")
    (repo / "gap/README.md").write_text("site\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Site layer only")
    site = _git(repo, "rev-parse", "HEAD").stdout.strip()
    target = _ledger(repo, f"## GL#8 {one}\n- path: a.txt\n## GL#9 {two}\n- path: a.txt\n"
                           f"## GL#10 {site}\n".encode())

    assert release.verify_ledger_proof(repo, base, target) == ["a.txt"]


def test_ledger_proof_refuses_a_patch_that_needs_an_unledgered_change_until_main_ledgers_it(tmp_path: Path):
    repo, base = _ledger_repo(tmp_path)
    first = _edit_line(repo, "a.txt", 5, "unledgered 5", "Unledgered")
    patch = _edit_line(repo, "a.txt", 5, "gap 5", "Gap patch\n\nGap-Patch: GL#12")
    target = _ledger(repo, f"## GL#12 {patch}\n- path: a.txt\n".encode())

    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(repo, base, target)

    assert str(refused.value) == (f"STOP: gap patch {patch} does not apply to gap_base plus the ledgered patches "
                                  "before it — an unledgered change on main touches its paths: a.txt")
    (repo / "gap/patches.md").write_text(f"# Gap patches\n## GL#11 {first}\n- path: a.txt\n"
                                         f"## GL#12 {patch}\n- path: a.txt\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "Ledger GL#11")
    assert release.verify_ledger_proof(repo, base, _git(repo, "rev-parse", "HEAD").stdout.strip()) == ["a.txt"]


STANZA = "- name: x\n  a: 1\n  b: 2\n  c: 3\n"


def test_ledger_proof_replays_patches_from_one_base_as_git_merged_them(tmp_path: Path):
    """A file of identical stanzas: one patch adds a stanza at the top, another,
    branched from the same commit, edits stanza 2. git's merge puts that edit on
    stanza 2; the replay must put it there too, not at the old line numbers."""
    repo, _ = _ledger_repo(tmp_path)
    base = _commit(repo, {"s.yaml": ("title: base\n" + STANZA * 3).encode()}, "Upstream stanzas")
    _git(repo, "switch", "-q", "-c", "one", base)
    top = STANZA.replace("name: x", "name: y")
    one = _commit(repo, {"s.yaml": ("title: gap\n" + top + STANZA * 3).encode()}, "One\n\nGap-Patch: GL#61")
    _git(repo, "switch", "-q", "-c", "two", base)
    edited = STANZA.replace("b: 2", "b: 20")
    two = _commit(repo, {"s.yaml": ("title: base\n" + STANZA + edited + STANZA).encode()}, "Two\n\nGap-Patch: GL#62")
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge one", "one")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge two", "two")
    assert (repo / "s.yaml").read_text(encoding="utf-8") == "title: gap\n" + top + STANZA + edited + STANZA
    target = _ledger(repo, f"## GL#61 {one}\n- path: s.yaml\n## GL#62 {two}\n- path: s.yaml\n".encode())

    assert release.verify_ledger_proof(repo, base, target) == ["s.yaml"]


def test_ledger_proof_refuses_a_ledgered_merge_commit(tmp_path: Path):
    """A gap patch is one non-merge commit (ADR-0009 §3); a merge sha is refused."""
    repo, base = _ledger_repo(tmp_path)
    fork = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "switch", "-q", "-c", "feat", fork)
    patch = _edit_line(repo, "a.txt", 4, "gap 4", "Gap patch\n\nGap-Patch: GL#13")
    _git(repo, "switch", "-q", "main")
    # main holds the same change through another commit; the one the ledger names stayed on its branch.
    _edit_line(repo, "a.txt", 4, "gap 4", "Copied")
    target = _ledger(repo, f"## GL#13 {patch}\n- path: a.txt\n".encode())
    with pytest.raises(release.ReleaseStop, match=f"names {patch}, which is not an ancestor of {target}"):
        release.verify_ledger_proof(repo, base, target)
    _git(repo, "reset", "-q", "--hard", fork)
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge feat", "feat")
    merge = _git(repo, "rev-parse", "HEAD").stdout.strip()
    target = _ledger(repo, f"## GL#13 {merge}\n- path: a.txt\n".encode())

    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(repo, base, target)

    assert str(refused.value) == f"STOP: gap/patches.md names {merge}, which is a merge commit, not a gap patch commit"
    (repo / "gap/patches.md").write_text(f"# Gap patches\n## GL#13 {patch}\n- path: a.txt\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "Ledger the patch commit")
    assert release.verify_ledger_proof(repo, base, _git(repo, "rev-parse", "HEAD").stdout.strip()) == ["a.txt"]


def test_ledger_proof_reads_the_ledger_as_bytes(tmp_path: Path):
    """Free text that is not UTF-8 is free text, never a traceback."""
    repo, base = _ledger_repo(tmp_path)
    patch = _edit_line(repo, "b.txt", 1, "gap b", "Gap patch\n\nGap-Patch: GL#11")
    target = _ledger(repo, f"## GL#11 {patch}\n- path: b.txt\nNotes: ".encode() + b"caf\xe9\n")

    assert release.verify_ledger_proof(repo, base, target) == ["b.txt"]


# --- the Kind rehearsal lane (scripts/ci/gap_rehearsal.sh and gap_rehearsal_checks.py) --------
# What the lane does without a cluster runs here on the fixture release; its cluster steps
# are judged by the pure functions below.

LANE = REPO / "scripts/ci/gap_rehearsal.sh"
_LANE_RELEASE_FILES = ("scripts/airgap/common.sh", "scripts/airgap/image_identity.sh", "scripts/airgap/image_manifest.py",
                       "scripts/airgap/env_file.py", "scripts/airgap/map_values.py", *MODEL_CONFIG_FILES,
                       "scripts/airgap/release_facts.py",
                       "scripts/airgap/collection-policy.env", "scripts/gap/release.sh",
                       "scripts/gap/release.py", "scripts/gap/allowlist.py", "scripts/gap/sign_vault.py",
                       "scripts/gap/image_layers.py")
_AGENT_APP = "src/rosetta/agent/app.py"
# The lane's tools say each call in words in calls.log, and the test wrote what they answer.
# The fixture release's runner: a stage proves its checkout and passes the release's own stage
# guard, as load.sh and deploy.sh do before any write, and then only records itself; a deploy
# ends as deploy.sh ends, by recording a declared promotion. The smoke has no stage guard, as
# smoke.sh has none: it prints what the cluster's agent answers.
_STAGE_RUNNER = """#!/bin/sh
set -eu
cd "$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
if [ "$1" = artifacts:image ]; then  # the factory build: recorded, built by the test
    echo "build $(git rev-parse HEAD) $*" >> "$FAKE_CLUSTER/calls.log"
    exit 0
fi
[ -n "${ON_TAPE:-}" ] || exec taped sh scripts/tools/run-task.sh "$@"
echo "$1 asked${GAP_PROMOTE_IDENTITY:+, declared $GAP_PROMOTE_IDENTITY}" >> "$FAKE_CLUSTER/calls.log"
. scripts/airgap/common.sh
if [ "$1" = airgap:smoke ]; then
    exec "$KC" -n "$NAMESPACE" exec -i deploy/rag-agent -- smoke-report
fi
MANIFEST=dist/MANIFEST.txt
check_checkout_sha
check_gap_release_stage "$MANIFEST"
echo "$1 ran in $NAMESPACE at $IMAGE_SHA" >> "$FAKE_CLUSTER/calls.log"
if [ "$1" = airgap:deploy ]; then
    read -r deploys < "$FAKE_CLUSTER/deploys"
    echo "$((deploys + 1))" > "$FAKE_CLUSTER/deploys"
    record_gap_promotion
fi
"""
# The cluster: <n>/<namespace>/ holds what a namespace shows after the run's n-th airgap:deploy,
# its workloads (leaving.json: once before them) and the document each agent pod serves.
_LANE_KUBECTL = """#!/bin/sh
set -eu
[ "$*" != "config current-context" ] || { echo kind-rehearsal; exit 0; }
cd "$FAKE_CLUSTER"
say() { echo "$*" >> calls.log; }
[ "$1 $2" != "create namespace" ] || { say "namespace $3"; exit 0; }
[ "$1" = -n ] || exit 64
ns=$2 verb=$3 what=$4
read -r deploys < deploys
case "$verb $what" in
"get secret" | "get configmap" | "get networkpolicy") say "read $what/$5 of $ns"; cat "$ns/$what/$5" ;;
"get service") say "service $5 of $ns?"; [ -e "$ns/service/$5" ] ;;
"get serviceaccount") say "service account of $ns" ;;
"patch serviceaccount") say "pull secret of $ns" ;;
"create -f" | "apply -f") say "$verb in $ns"; cp "$5" "written-$(ls | grep -c written-)-$ns.json" ;;
"get deployments,statefulsets,pods")
    say "workloads of $ns"
    if [ -e "$deploys/$ns/leaving.json" ]; then
        cat "$deploys/$ns/leaving.json"; rm "$deploys/$ns/leaving.json"
    else
        cat "$deploys/$ns/workloads.json"
    fi ;;
"exec -i") say "smoke in $ns"; cat smoke; read -r rc < smoke-rc; exit "$rc" ;;
"exec "*) say "served by $what of $ns"; cat "$deploys/$ns/$what" ;;
*)
    if [ "${5:-} ${6:-}" = "-o json" ]; then
        say "emptiness of $ns"; cat "$ns/$what" 2>/dev/null || echo '{"kind": "List", "items": []}'
    else
        say "state of $ns"
    fi ;;
esac
"""
# The registry: the manifest stored under a digest, or nothing. For the differential, the export
# of an image the test built.
_LANE_SKOPEO = """#!/bin/sh
set -eu
cd "$FAKE_CLUSTER"
if [ "$1 $2" = "copy --quiet" ] && [ "$#" -eq 4 ]; then
    echo "export $3" >> calls.log
    role=${3#docker-daemon:gap-rehearsal/}
    exec cp "built/${role%%:*}.tar" "${4#oci-archive:}"
fi
[ "$1 $2" = "inspect --raw" ]
for ref in "$@"; do :; done
echo "registry manifest ${ref##*@sha256:}" >> calls.log
cat "registry/${ref##*@sha256:}"
"""
# Every start of python3, every `sh -c` and every stage of the lane (not what those start themselves).
# The green run tapes what a start printed, returned and said in calls.log. A later run plays that
# tape for each start that ended with at most UNTIL lines in calls.log and does the work only from there
# on; a start that is not the green run's ends it. Playing a start costs one process, or two when it printed.
_TAPED = r"""#!/bin/sh
set -eu
case "${0##*/}" in
sh) [ "$1" = -c ] || exec /bin/sh "$@"; set -- /bin/sh "$@" ;;
python3) set -- "$PYTHON" "$@" ;;
esac
[ -z "${ON_TAPE:-}" ] || exec "$@"
export ON_TAPE=1
said=$FAKE_CLUSTER/calls.log
read -r n < "$FAKE_CLUSTER/starts"
echo "$((n + 1))" > "$FAKE_CLUSTER/starts"
if [ -z "${UNTIL:-}" ]; then
    printf '%s\n' "$@" > "$TAPE/$n"
    lines=$(wc -l < "$said")
    rc=0
    "$@" > "$TAPE/$n.out" || rc=$?
    tail -n "+$((lines + 1))" "$said" > "$TAPE/$n.said"
    read -r deploys < "$FAKE_CLUSTER/deploys"
    echo "$rc $deploys $(wc -l < "$said")" > "$TAPE/$n.rc"
fi
read -r rc deploys ended < "$TAPE/$n.rc"
if [ -z "${UNTIL:-}" ]; then :
elif [ "$ended" -gt "$UNTIL" ]; then
    exec "$@"
else
    asked= taped=
    for part in "$@"; do asked="$asked$part
"; done
    while IFS= read -r part; do taped="$taped$part
"; done < "$TAPE/$n"
    [ "$asked" = "$taped" ] || { echo "not a start of the green run: $*" >&2; exit 97; }
    while IFS= read -r part; do echo "$part"; done < "$TAPE/$n.said" >> "$said"
fi
echo "$deploys" > "$FAKE_CLUSTER/deploys"
[ ! -s "$TAPE/$n.out" ] || cat "$TAPE/$n.out"
exit "$rc"
"""
# What scripts/airgap/smoke.sh prints for a search with hits, and with nothing ingested.
_SMOKE_REPORT = (
    "hits=3", "================", "                  AIR-GAP PRODUCTION ACCEPTANCE REPORT", "================",
    "Namespace:       {namespace}", "Agent /healthz:  OK (Qdrant, embedding, and representation gate operational)",
    'Smoke Search:    OK (Query: "IEA500I operator message")', "Tracing:       OFF (disabled)",
    "Status:          ACCEPTANCE CRITERIA PASSED", "================")
_SMOKE_NOTHING_INGESTED = (
    "hits=0", "SKIP: nothing ingested yet — run sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=<pvc> first",
    "Namespace:       {namespace}", "Agent /healthz:  OK (Qdrant, embedding, and representation gate operational)",
    "Smoke Search:    SKIPPED (Collection empty — nothing ingested yet)", "Tracing:       OFF (disabled)",
    "Status:          INFRASTRUCTURE READY (Corpus not yet ingested)")


def _lane(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["/bin/sh", str(LANE), *args], capture_output=True, text=True, check=False,
                          env={"PATH": os.environ["PATH"], **env})


def _lane_release(root: Path, keypairs: dict[str, Path]) -> tuple[Path, Path]:
    """An upstream release that ships the release tools and the agent's version line, its
    bundle in a handoff directory, and that release installed from it: the Kind job's shape."""
    from tests.helpers_airgap import write_signed_manifest

    line = gi.rehearsal_checks().MARKER_LINE.search((REPO / _AGENT_APP).read_text(encoding="utf-8"))
    assert line is not None
    fx = _release_and_fork(root, keypairs, {
        **{rel: (REPO / rel).read_bytes() for rel in _LANE_RELEASE_FILES},
        _AGENT_APP: b"lifespan = None\n" + line.group(0).encode() + b"\n",
        "scripts/tools/run-task.sh": _STAGE_RUNNER.encode(), ".gitignore": b".tools/\n"})
    base_tar, installed = root / "handoff" / fx.base_tar.name, root / "installed/qdrant-pdf-rag"
    base_tar.parent.mkdir()
    fx.base_tar.rename(base_tar)
    installed.parent.mkdir()
    _git(root, "clone", "-q", str(fx.remote), str(installed))
    _git(installed, "checkout", "-q", "--detach", fx.base_sha)
    # Installed, the workspace holds the bundle's own MANIFEST: a rehearsal is judged against it.
    manifest = (fx.base_dir / "MANIFEST.txt").read_text(encoding="utf-8")
    assert f"sha: {fx.base_sha}\n" in manifest and "origin: upstream\n" in manifest
    write_signed_manifest(installed / "dist", manifest, origin=None, key=keypairs["up_priv"])
    # Bootstrap copies every member into dist/: the base release's own agent archive is there.
    shutil.copy(fx.base_dir / f"app-agent-{fx.base_sha}.tar", installed / "dist")
    return base_tar, installed


def _factory_image(path: Path, repo: Path, commit: str, role: str = "agent") -> Path:
    """What the fixture's factory builds for one role from one commit (the ingest image's
    config is its own, as in the fixture release)."""
    def layer(directory: str) -> bytes:
        return gi.tree_layer(gi.layer_entries(f"app/{directory}", gi.tracked_files(repo, commit, directory)))

    gi.make_app_image(path, src_layer=layer("src"), scripts_layer=layer("scripts"),
                      workdir="/work" if role == "ingest" else "/app")
    return path


@pytest.fixture(scope="module")
def upstream(tmp_path_factory: pytest.TempPathFactory, keypairs: dict[str, Path]) -> SimpleNamespace:
    """What the lane starts from. The Kind job's environment names live registry and cluster
    credentials; the pack runs in a process without them."""
    root = tmp_path_factory.mktemp("lane")
    base_tar, installed = _lane_release(root, keypairs)
    credential = root / "live-credential"
    credential.write_text("{}", encoding="utf-8")
    env = {"HOME": str(root), "SNEAKERNET_TRUSTED_PUB": str(keypairs["up_pub"]),
           "KUBECONFIG": str(credential), "REGISTRY_AUTH_FILE": str(credential)}
    return SimpleNamespace(root=root, base_tar=base_tar, installed=installed, env=env)


def test_rehearsal_lane_prepares_rehearses_promotes_rolls_back_and_compares_with_a_factory_build(
    tmp_path: Path, upstream: SimpleNamespace
):
    """The lane's three commands on what one `prepare` made: it is a quarter of the time of this test. With the
    lane's ten other endings the `rehearse` part alone takes over 5 s: each is a run of the real script."""
    state = upstream.root / "state"
    proc = _lane("prepare", str(upstream.installed), str(upstream.base_tar), str(state), env=upstream.env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    values = dict(line.split("=", 1) for line in (state / "state.env").read_text().splitlines())
    prepared = SimpleNamespace(**vars(upstream), state=state, proc=proc, values=values)
    _prepare_ran_the_release_path_with_a_visible_src_change(prepared)
    for part in (_rehearse_promotes_rolls_back_to_the_base_and_deploys_again,
                 _differential_builds_each_role_from_the_tagged_commit_and_compares_it):
        (tmp_path / part.__name__).mkdir()
        part(tmp_path / part.__name__, prepared)


def _own_lane(prepared: SimpleNamespace, tmp_path: Path) -> tuple[Path, Path]:
    """A copy of the installed release and of the state directory, for a test that writes to them."""
    for name in ("installed", "state"):
        shutil.copytree(prepared.root / name, tmp_path / name, symlinks=True)
    return tmp_path / prepared.installed.relative_to(prepared.root), tmp_path / "state"


def _prepare_ran_the_release_path_with_a_visible_src_change(prepared: SimpleNamespace) -> None:
    proc, state, values = prepared.proc, prepared.state, prepared.values
    sha, version, base_sha = values["FORK_SHA"], values["MARKER_VERSION"], values["BASE_SHA"]
    assert base_sha == _git(prepared.installed, "rev-parse", "HEAD").stdout.strip() and values["MARKER_BASE"] == "0.1.0"
    assert re.fullmatch(r"0\.1\.0\+gap-rehearsal\.[0-9a-f]{12}", version)
    assert f"prepared: commit {sha}, release identity {values['IDENTITY']}, marked version {version}" in proc.stdout

    # The second workspace is the tagged commit, bootstrapped from the signed gap bundle.
    workspace = state / "gapbox/qdrant-pdf-rag"
    assert _git(workspace, "rev-parse", "HEAD").stdout.strip() == sha
    # A second fresh workspace holds the same signed members, for the promotion.
    promoted = state / "gapbox/qdrant-pdf-rag-promoted"
    assert sorted(p.name for p in (state / "gapbox").iterdir()) == ["qdrant-pdf-rag", "qdrant-pdf-rag-promoted"]
    assert _git(promoted, "rev-parse", "HEAD").stdout.strip() == sha
    assert (promoted / "dist/SHA256SUMS").read_bytes() == (workspace / "dist/SHA256SUMS").read_bytes()
    assert (promoted / f"dist/app-agent-{sha}.tar").read_bytes() == (workspace / f"dist/app-agent-{sha}.tar").read_bytes()
    assert not (promoted / "dist/gap-promotion.txt").exists()
    changed = _git(workspace, "diff", "--name-only", base_sha, sha).stdout.split()
    assert changed == ["gap/README.md", "gap/patches.md", _AGENT_APP]
    marked = (workspace / _AGENT_APP).read_bytes()
    assert f'version="{version}"'.encode() in marked and hashlib.sha256(marked).hexdigest() == values["MARKER_SHA256"]
    manifest = release.parse_manifest((workspace / "dist/MANIFEST.txt").read_text(encoding="utf-8"))[0]
    assert (manifest["origin"], manifest["signed"], manifest["gap_base"], manifest["sha"]) == (
        "gap", "ephemeral", base_sha, sha)
    assert sha256_bytes((workspace / "dist/SHA256SUMS").read_bytes()) == values["IDENTITY"]

    # The release path's own verdict lines, and both controls.
    evidence = state / "evidence"
    assert f"VERIFIED {sha} {values['IDENTITY']}" in (evidence / "verify.log").read_text()
    control = (evidence / "control-classify.log").read_text()
    assert "refused\trequirements.lock.txt\t" in control and allowlist.REFUSAL_MESSAGE in control
    tamper = (evidence / "control-tamper-verify.log").read_text()
    assert f"STOP: OCI image archive app-agent-{sha}.tar failed structural or digest verification" in tamper
    assert "VERIFIED" not in tamper
    assert "classify: refused requirements.lock.txt" in proc.stdout and "refused as expected (exit 1)" in proc.stdout
    proved = [
        "control: classify refused a tagged commit that changes requirements.lock.txt (exit 1)",
        f"verify: VERIFIED {sha} {values['IDENTITY']} (src change carried by layer replacement: {_AGENT_APP})",
        ("control: verify refused a re-signed bundle whose replaced layer was changed: "
         f"STOP: OCI image archive app-agent-{sha}.tar failed structural or digest verification"),
    ]
    assert (evidence / "proved.txt").read_text().splitlines() == proved
    assert [line for line in proc.stdout.splitlines() if line.startswith("gap rehearsal proved: ")] == [
        f"gap rehearsal proved: {line}" for line in proved]

    # The key is encrypted and private, its anchor is outside every bundle and workspace, and
    # neither the key nor its passphrase reaches the evidence; the spent copies are gone.
    assert (state / "signer").stat().st_mode & 0o777 == 0o700
    assert (state / "signer/gap.key").read_text().startswith("-----BEGIN ENCRYPTED PRIVATE KEY-----")
    passphrase = (state / "signer/passphrase").read_text()
    assert len(passphrase) == 64
    for item in evidence.iterdir():
        text = item.read_text()
        assert passphrase not in text and "PRIVATE KEY" not in text, item.name
    assert not any((state / name).exists() for name in ("work", "tampered", "scratch"))

    # One state directory per rehearsal: a second prepare changes nothing.
    again = _lane("prepare", str(prepared.installed), str(prepared.base_tar), str(state), env=prepared.env)
    assert again.returncode == 1 and "already exists; one directory per rehearsal" in again.stderr
    assert (state / "state.env").read_text().count(sha) == 1


def _kind_airgap_env(tmp_path: Path, lane: str) -> str:
    """airgap.env as the Kind job writes it for one lane: the example file bootstrap copies, then
    the job's own steps (run here as written, with the lane name filled in)."""
    import yaml

    text = (REPO / ".github/workflows/e2e.yml").read_text(encoding="utf-8")
    steps = yaml.safe_load(text)["jobs"]["kind-live-rehearsal"]["steps"]
    step = next(s for s in steps if s.get("name") == "Operator airgap.env (Kind stand-ins, never prod values)")
    script = step["run"].replace("${{ matrix.lane }}", lane)
    assert "${{" not in script
    box = tmp_path / f"kind-{lane}"
    workspace = box / "gapbox/qdrant-pdf-rag"
    workspace.mkdir(parents=True)
    shutil.copy2(REPO / "airgap.env.example", workspace / "airgap.env")
    subprocess.run(["bash", "-e", "-c", script], cwd=box, check=True, capture_output=True, env={
        "PATH": os.environ["PATH"], "SHA": "0123456789ab" + "c" * 28, "GITHUB_ENV": str(box / "github-env")})
    pull = "s|^PULL_SECRET=.*|PULL_SECRET=rehearsal-pull|"
    assert f"sed -i '{pull}' gapbox/qdrant-pdf-rag/airgap.env" in text
    subprocess.run(["sed", "-i", pull, str(workspace / "airgap.env")], check=True)
    return (workspace / "airgap.env").read_text(encoding="utf-8")


def _rehearse_promotes_rolls_back_to_the_base_and_deploys_again(tmp_path: Path, prepared: SimpleNamespace) -> None:
    checks = gi.rehearsal_checks()
    installed, state = _own_lane(prepared, tmp_path)
    promoted, evidence = state / "gapbox/qdrant-pdf-rag-promoted", state / "evidence"
    base_sha, sha, version, identity = (
        prepared.values[key] for key in ("BASE_SHA", "FORK_SHA", "MARKER_VERSION", "IDENTITY"))
    live, rehearsal, canary = "rag-kind-0123456789ab", "rag-kind-0123456789ab-gap", "Y2FuYXJ5LXNlY3JldA=="
    tools, tape = tmp_path / "tools", tmp_path / "tape"
    tools.mkdir()
    tape.mkdir()
    for name, text in (("kubectl", _LANE_KUBECTL), ("skopeo", _LANE_SKOPEO), ("taped", _TAPED), ("python3", _TAPED), ("sh", _TAPED),
                       ("sleep", '#!/bin/sh\necho "sleep $1" >> "$FAKE_CLUSTER/calls.log"\n')):
        (tools / name).write_text(text, encoding="utf-8")
        (tools / name).chmod(0o755)
    # The job's own file for this lane: the example's commented, empty and defaulted lines included.
    # Its IMAGE_SHA is the installed commit, as in the job. One model host is no Service here.
    layouts = {lane: _kind_airgap_env(tmp_path, lane).replace("IMAGE_SHA=0123456789ab" + "c" * 28, f"IMAGE_SHA={base_sha}")
               + f"KC={tools}/kubectl\nRERANK_BASE_URL=https://elsewhere:4000/v1\n"
               for lane in ("gap-rehearsal", "shared-gateway")}
    assert "\nGATEWAY_BASE_URL=   " in layouts["gap-rehearsal"] and "# shared API base" in layouts["gap-rehearsal"]
    assert "\nEMBED_BASE_URL=https://test-gateway:4000/v1\n" in layouts["gap-rehearsal"]
    assert "\nGATEWAY_BASE_URL=https://test-gateway:4000/v1\n" in layouts["shared-gateway"]
    assert "\nEMBED_BASE_URL=" not in layouts["shared-gateway"]
    assert f"\nIMAGE_SHA={base_sha}\n" in layouts["gap-rehearsal"]
    copied = [("secret", "test-gateway-keys"), ("secret", "rehearsal-pull"), ("configmap", "test-gateway-ca"),
              ("secret", "openobserve-credentials")]
    # The registry holds one manifest per release: it names the config of that release's agent
    # archive (a push recompresses layers, so the registry's manifest is not the archive's own),
    # and a pod's image id is that manifest's digest.
    archives = {base_sha: installed / f"dist/app-agent-{base_sha}.tar",
                sha: state / f"gapbox/qdrant-pdf-rag/dist/app-agent-{sha}.tar"}
    configs = {commit: checks.archive_config_digest(path) for commit, path in archives.items()}
    assert configs[base_sha] != configs[sha]
    manifests = {commit: json.dumps({"schemaVersion": 2, "mediaType": gi.OCI_MANIFEST, "config": {"digest": config},
                                     "layers": [{"digest": "sha256:" + "5" * 64}]}) for commit, config in configs.items()}
    digests = {commit: hashlib.sha256(text.encode()).hexdigest() for commit, text in manifests.items()}
    images = {commit: f"kind-registry:5000/rosetta-agent@sha256:{digest}" for commit, digest in digests.items()}

    def shows(after: int, namespace: str, commit: str, pod: int | None = None, served: str | None = None,
              ready: bool = True) -> dict[str, str]:
        """After the run's n-th airgap:deploy the namespace runs one agent pod of that commit."""
        name = f"rag-agent-{after if pod is None else pod}"
        answer = json.dumps({"info": {"version": served or {base_sha: "0.1.0", sha: version}[commit]}})
        return {f"{after}/{namespace}/{path}": text for path, text in (
            ("workloads.json", json.dumps(_agent_listing(_agent_pod(name, images[commit], ready=ready), replicas=1))),
            ("deploy/rag-agent", answer), (f"pod/{name}", answer))}

    def smoke(report: tuple[str, ...], code: int = 0) -> dict[str, str]:
        return {"smoke": "\n".join(report).format(namespace=live) + "\n", "smoke-rc": f"{code}\n"}

    cluster = {
        "calls.log": "", "deploys": "0\n", "starts": "0\n", **smoke(_SMOKE_REPORT),
        **{f"registry/{digests[commit]}": text for commit, text in manifests.items()},
        **{f"{live}/{kind}/{name}": json.dumps({
            "apiVersion": "v1", "kind": kind.capitalize().replace("map", "Map"), "data": {"value": canary},
            "metadata": {"name": name, "namespace": live, "uid": "u-3", "resourceVersion": "9"}}) for kind, name in copied},
        f"{live}/networkpolicy/rehearsal-default-deny-egress": json.dumps(_INSTALLED_POLICY),
        f"{live}/service/test-gateway": "",
        # After the rollback one pod of the promoted release is still being deleted when the lane
        # first lists the pods: it lists again instead of judging, or reading, a pod that is leaving.
        f"3/{live}/leaving.json": json.dumps(_agent_listing(
            _agent_pod("rag-agent-3", images[base_sha]), _agent_pod("rag-agent-2", images[sha], leaving=True), replicas=1)),
        **shows(0, live, base_sha), **shows(1, live, base_sha, pod=0), **shows(1, rehearsal, sha),
        **shows(2, live, sha), **shows(3, live, base_sha), **shows(4, live, sha)}

    def rehearse(name: str, layout: str, files: dict[str, str], **tape_env: str) -> tuple[
            subprocess.CompletedProcess[str], list[str], list[str]]:
        box = tmp_path / name
        for path, text in {**cluster, **files}.items():
            (box / path).parent.mkdir(parents=True, exist_ok=True)
            (box / path).write_text(text, encoding="utf-8")
        (installed / "airgap.env").write_text(layouts[layout], encoding="utf-8")
        (promoted / "dist/gap-promotion.txt").unlink(missing_ok=True)
        proc = _lane("rehearse", str(installed), str(state), rehearsal, env={
            **prepared.env, "PATH": f"{tools}:{os.environ['PATH']}", "KUBECTL": f"{tools}/kubectl", "FAKE_CLUSTER": str(box),
            "TAPE": str(tape), "PYTHON": str(shutil.which("python3")), "GITHUB_STEP_SUMMARY": str(box / "summary"), **tape_env})
        calls = [call for call, _ in itertools.groupby((box / "calls.log").read_text().splitlines())]
        return proc, calls, (box / "summary").read_text().splitlines()

    proc, calls, summary = rehearse("green", "gap-rehearsal", {})

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stderr.count("not settled yet: 1 agent pod(s) of an earlier rollout are still being deleted") == 1
    assert calls == [
        # Undeclared, the stage is refused by the release's own guard before it does anything.
        "airgap:load asked",
        f"namespace {rehearsal}",
        *[step for kind, name in copied for step in (f"read {kind}/{name} of {live}", f"create in {rehearsal}")],
        f"service account of {rehearsal}", f"pull secret of {rehearsal}",
        f"read networkpolicy/rehearsal-default-deny-egress of {live}",
        f"service elsewhere of {live}?", f"service test-gateway of {live}?", f"apply in {rehearsal}",
        f"emptiness of {rehearsal}",
        f"workloads of {live}",
        "airgap:load asked", f"airgap:load ran in {rehearsal} at {sha}",
        "airgap:deploy asked", f"airgap:deploy ran in {rehearsal} at {sha}",
        f"served by deploy/rag-agent of {rehearsal}", f"served by deploy/rag-agent of {live}", f"workloads of {live}",
        # The rehearsal pods' image, through the registry, against the gap bundle's archive.
        f"workloads of {rehearsal}", f"registry manifest {digests[sha]}",
        # Promotion: the same release from its second workspace, into the installed namespace.
        f"airgap:load asked, declared {identity}", f"airgap:load ran in {live} at {sha}",
        f"airgap:deploy asked, declared {identity}", f"airgap:deploy ran in {live} at {sha}",
        f"workloads of {live}", f"registry manifest {digests[sha]}", f"served by pod/rag-agent-2 of {live}",
        # Rollback: the base release's own workspace deploys, and its pods, version and smoke are read.
        "airgap:deploy asked", f"airgap:deploy ran in {live} at {base_sha}",
        f"workloads of {live}", "sleep 2", f"workloads of {live}", f"registry manifest {digests[base_sha]}",
        f"served by pod/rag-agent-3 of {live}", "airgap:smoke asked", f"smoke in {live}",
        # The next ordinary operation: the gap release again.
        "airgap:deploy asked", f"airgap:deploy ran in {live} at {sha}",
        f"workloads of {live}", f"registry manifest {digests[sha]}", f"served by pod/rag-agent-4 of {live}",
    ]
    refused = (evidence / "control-undeclared-load.log").read_text()
    assert "FAIL: this checkout is a gap release (origin: gap): it runs only as a declared rehearsal" in refused
    assert f"==> Gap release rehearsal: namespace={rehearsal} registry=kind-registry:5000" in proc.stdout
    # The copies of the platform's objects went to the rehearsal namespace only, and what was
    # read from its Secrets is nowhere under the state directory afterwards. A host that is no
    # Service of the installed namespace gets no alias.
    written = sorted((tmp_path / "green").glob("written-*"))
    assert [path.name for path in written] == [f"written-{n}-{rehearsal}.json" for n in range(5)]
    documents = [json.loads(path.read_text()) for path in written]
    assert [document["metadata"] for document in documents[:4]] == [{"name": name} for _, name in copied]
    assert [item["kind"] for item in documents[4]["items"]] == ["Service", "NetworkPolicy"]
    assert documents[4]["items"][0] == {
        "apiVersion": "v1", "kind": "Service", "metadata": {"name": "test-gateway"},
        "spec": {"type": "ExternalName", "externalName": f"test-gateway.{live}.svc.cluster.local"}}
    assert not (state / "private").exists()
    for item in state.rglob("*"):
        if item.is_file() and ".git" not in item.parts and item.suffix != ".tar":
            assert canary.encode() not in item.read_bytes(), item
    # Each stage ran under its own declaration: the promotion with the release identity, the
    # rollback from the upstream workspace with none, the redeploy on the promotion's record.
    marker = (promoted / "dist/gap-promotion.txt").read_text().splitlines()
    assert marker[:2] == ["gap_promotion: 1", f"release_identity: {identity}"] and f"namespace: {live}" in marker
    assert [line for line in proc.stdout.splitlines() if line.startswith("==> Gap release promotion: ")] == [
        f"==> Gap release promotion: release identity {identity} {why}" for why in (
            *["(the record must show its rehearsal passed)"] * 2, "(recorded at promotion in dist/gap-promotion.txt)")]
    assert not (installed / "dist/gap-promotion.txt").exists()
    # The ids and digests the lane compared are in the retained evidence, stage by stage.
    expected = {"rehearsal": (rehearsal, sha, base_sha, "rag-agent-1", None),
                "promotion": (live, sha, base_sha, "rag-agent-2", None),
                "rollback": (live, base_sha, sha, "rag-agent-3", "the base release ran before the rehearsal"),
                "redeploy": (live, sha, base_sha, "rag-agent-4", "the promotion's pods ran")}
    for stage, (namespace, commit, other, pod, compared) in expected.items():
        record = json.loads((evidence / f"images-{stage}.json").read_text())
        wanted = {
            "stage": stage, "namespace": namespace, "workload": "Deployment/rag-agent", "replicas": 1,
            "pods": [{"pod": pod, "image_id": images[commit]}],
            "registry_manifest_digest": "sha256:" + digests[commit], "registry_manifest_config_digest": configs[commit],
            "archive": f"app-agent-{commit}.tar", "archive_config_digest": configs[commit],
            "other_archive": f"app-agent-{other}.tar", "other_archive_config_digest": configs[other],
            "equal": True, "problems": []}
        if compared:
            wanted.update(image_ids_compared_with=compared, image_ids_compared=[images[commit]])
        assert record == wanted, stage
    for item in evidence.iterdir():
        text = item.read_text()
        assert "PRIVATE KEY" not in text and canary not in text and (state / "signer/passphrase").read_text() not in text, item
    # The verdicts the run observed are in its log, its evidence and the job summary alike.

    def image_line(commit: str) -> str:
        return (f"agent image: 1 of 1 rag-agent pods are ready and run {images[commit]}; the registry manifest under "
                f"that digest has the config {configs[commit]}, the config of app-agent-{commit}.tar")

    manifest_sha256 = hashlib.sha256((installed / "dist/MANIFEST.txt").read_bytes()).hexdigest()
    sums_sha256 = hashlib.sha256((installed / "dist/SHA256SUMS").read_bytes()).hexdigest()
    proved = [
        "control: an undeclared airgap:load from the gap workspace was refused by the stage guard (exit 1)",
        (f"rehearse-check: REHEARSE READY namespace={rehearsal} registry=kind-registry:5000 context=kind-rehearsal "
         "qdrant_release=qdrant app_release=mainframe-rag"),
        f"declared rehearsal: airgap:load and airgap:deploy of {sha} into {rehearsal} succeeded",
        (f"rehearsal namespace {rehearsal}, read inside the running agent pod: "
         f"marker: the agent serves OpenAPI version {version}"),
        f"installed namespace {live}, read inside the running agent pod: marker: the agent serves OpenAPI version 0.1.0",
        f"installed namespace {live}: installed release unchanged: 4 workloads and pods",
        (f"promotion: airgap:load and airgap:deploy of {sha} into {live}, declared with the release identity {identity}, "
         "succeeded"),
        f"installed namespace {live} after the promotion: {image_line(sha)}",
        (f"installed namespace {live} after the promotion, read inside each of its 1 running agent pods: "
         f"marker: the agent serves OpenAPI version {version}"),
        f"rollback: airgap:deploy of {base_sha} from the base release's own workspace into {live} succeeded",
        (f"installed namespace {live} after the rollback: {image_line(base_sha)}; the same image id as the base "
         "release ran before the rehearsal"),
        (f"installed namespace {live} after the rollback, read inside each of its 1 running agent pods: "
         "marker: the agent serves OpenAPI version 0.1.0"),
        (f"installed namespace {live} after the rollback: smoke: /healthz ok and the search returned hits "
         "(airgap:smoke reported ACCEPTANCE CRITERIA PASSED)"),
        (f"installed workspace after the rollback: installed release facts: commit {base_sha} with no tracked change, "
         f"MANIFEST sha256 {manifest_sha256} (origin: upstream, sha: {base_sha}), SHA256SUMS sha256 {sums_sha256}, "
         f"no promotion marker, NAMESPACE={live} INTERNAL_REGISTRY=kind-registry:5000 IMAGE_SHA={base_sha}; "
         "all as before the promotion"),
        (f"redeploy after the rollback: airgap:deploy of {sha} from the promoted workspace into {live}, with no "
         "declaration, succeeded"),
        f"installed namespace {live} after the redeploy: {image_line(sha)}; the same image id as the promotion's pods ran",
        (f"installed namespace {live} after the redeploy, read inside each of its 1 running agent pods: "
         f"marker: the agent serves OpenAPI version {version}"),
    ]
    assert (evidence / "proved.txt").read_text().splitlines()[-len(proved):] == proved
    assert summary == [f"- gap rehearsal proved: {line}" for line in proved]
    assert [line for line in proc.stdout.splitlines() if line.startswith("gap rehearsal proved: ")] == [
        f"gap rehearsal proved: {line}" for line in proved]

    # Each of these stops the lane with the check's own words, after the green run's steps and no
    # other, and leaves no Secret copy behind. The job summary ends with the last fact the run observed.
    # Up to its first call that can show something else (after that many deploys) a run is the green one.
    said = (tmp_path / "green/calls.log").read_text().splitlines()
    deployed = [0, *(n for n, call in enumerate(said) if call.startswith("airgap:deploy ran in "))]
    assert len(deployed) == 5
    left = {path: path.read_bytes() for path in (*state.iterdir(), *evidence.iterdir()) if path.is_file()}
    pods, smoked = f"workloads of {live}", f"smoke in {live}"
    for name, deploys, other, files, message, last, facts in (
        # The shared-gateway layout names no per-operation URL: the tooling's own fallback gives the
        # same endpoints, so the same objects and the same alias. A namespace in use is never loaded into.
        ("occupied", 0, None, {f"{rehearsal}/pods": json.dumps({"kind": "List", "items": [
            {"kind": "Pod", "metadata": {"name": "left-over"}}]})},
         f"target namespace {rehearsal} is not empty (1 existing object(s))", f"emptiness of {rehearsal}", 1),
        ("stale", 1, f"served by deploy/rag-agent of {rehearsal}", shows(1, rehearsal, sha, served="0.1.0"),
         "the agent does not serve the expected OpenAPI version", f"served by deploy/rag-agent of {rehearsal}", 3),
        ("moved", 1, pods, shows(1, live, base_sha, pod=9),
         "the rehearsal changed the installed release: Pod/rag-agent-0", f"workloads of {live}", 5),
        # The rollback deploy succeeds, yet the pods still run the gap release's image.
        ("not-restored", 3, pods, shows(3, live, sha),
         (f"the running image is not app-agent-{base_sha}.tar: the config digests differ; the image ids are not the ones "
          "the base release ran before the rehearsal"), f"registry manifest {digests[sha]}", 10),
        # The base images run, yet the agent still serves the marked version.
        ("still-served", 3, f"served by pod/rag-agent-3 of {live}", shows(3, live, base_sha, served=version),
         "the agent does not serve the expected OpenAPI version", f"served by pod/rag-agent-3 of {live}", 11),
        ("not-ready", 3, pods, shows(3, live, base_sha, ready=False),
         "the agent container of pod rag-agent-3 is not ready", f"workloads of {live}", 10),
        # A smoke that found nothing ingested exits 0 and proves nothing.
        ("no-hits", 3, smoked, smoke(_SMOKE_NOTHING_INGESTED),
         "the smoke found nothing ingested: its search proved nothing", f"smoke in {live}", 12),
        ("smoke-fails", 3, smoked, smoke(_SMOKE_REPORT, 1),
         "airgap:smoke from the base release's workspace failed after the rollback", f"smoke in {live}", 12),
        # After the rollback the same release must deploy again. A replayed promotion records nothing, so
        # the release refuses this deploy, and the summary ends before it.
        ("unrecorded", 3, "airgap:deploy asked", {}, "FAIL: this checkout is a gap release (origin: gap): it runs only as a declared rehearsal",
         "airgap:deploy asked", 14),
        # A redeploy the cluster does not apply.
        ("not-redeployed", 4, pods, shows(4, live, base_sha),
         f"the running image is not app-agent-{sha}.tar: the config digests differ",
         f"registry manifest {digests[base_sha]}", 15),
    ):
        for path, content in left.items():
            path.write_bytes(content)
        proc, stopped, summary = rehearse(
            name, "gap-rehearsal" if other else "shared-gateway", files,
            UNTIL=str(said.index(other, deployed[deploys]) if other else -1))
        assert proc.returncode == 1 and message in proc.stderr, (name, proc.stderr)
        assert stopped[-2:] == [last, f"state of {rehearsal}"], (name, stopped)
        assert stopped[:-2] == calls[:len(stopped) - 2], name
        assert not (state / "private").exists(), name
        assert summary == [f"- gap rehearsal proved: {line}" for line in proved[:facts]], name


def _differential_builds_each_role_from_the_tagged_commit_and_compares_it(tmp_path: Path, prepared: SimpleNamespace) -> None:
    """The factory build and the image export are stood in for (a recorded build, an archive
    the test made); the checkout, the build's inputs, the comparison and the verdicts are the lane's."""
    _, state = _own_lane(prepared, tmp_path)
    sha = prepared.values["FORK_SHA"]
    inputs, tools, built = tmp_path / "inputs", tmp_path / "tools", tmp_path / "built"
    for directory in (inputs / "wheelhouse", inputs / "bm25-weights", tools, built):
        directory.mkdir(parents=True)
    (tools / "skopeo").write_text(_LANE_SKOPEO, encoding="utf-8")
    (tools / "skopeo").chmod(0o755)
    run_env = {**prepared.env, "PATH": f"{tools}:{os.environ['PATH']}", "FAKE_CLUSTER": str(tmp_path),
               "GITHUB_STEP_SUMMARY": str(tmp_path / "summary")}
    for role in ("agent", "ingest"):
        _factory_image(built / f"{role}.tar", state / "fork", sha, role)

    proc = _lane("differential", str(state), str(inputs / "wheelhouse"), sys.executable, env=run_env)
    assert proc.returncode == 1 and "does not hold the build's wheelhouse and bm25-weights" in proc.stderr
    proc = _lane("differential", str(state), str(inputs), sys.executable, env=run_env)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (tmp_path / "calls.log").read_text().splitlines() == [step for role in ("agent", "ingest") for step in (
        (f"build {sha} artifacts:image ROLE={role} IMAGE_NAME=gap-rehearsal/{role} IMAGE_TAG={sha} "
         f"BUNDLE_DIR={inputs} PY={sys.executable}"), f"export docker-daemon:gap-rehearsal/{role}:{sha}")]
    # The build ran in a clean checkout of the tagged commit, not in either workspace.
    assert _git(state / "factory", "status", "--porcelain").stdout == ""
    evidence = state / "evidence"
    proved = (evidence / "proved.txt").read_text().splitlines()[-2:]
    for role, line in zip(("agent", "ingest"), proved, strict=True):
        report = json.loads((evidence / f"differential-{role}.json").read_text())
        assert (report["equal"], report["differences"], report["shown"]) == (True, 0, [])
        assert line.startswith(f"{role} image of {sha}, layer-replaced against a factory build: differential: equal over ")
    assert (tmp_path / "summary").read_text().splitlines() == [f"- gap rehearsal proved: {line}" for line in proved]
    assert not list(state.glob("factory-*.tar"))

    # A factory build of another tree is a red lane that names the file, and proves nothing.
    shutil.rmtree(state / "factory")
    _factory_image(built / "agent.tar", state / "fork", prepared.values["BASE_SHA"])
    proc = _lane("differential", str(state), str(inputs), sys.executable, env=run_env)
    assert proc.returncode == 1
    assert f"layer 2: app/{_AGENT_APP}: size, sha256 differ" in proc.stderr
    assert "differs from the factory build in 1 place(s)" in proc.stderr
    assert json.loads((evidence / "differential-agent.json").read_text())["equal"] is False
    assert (evidence / "proved.txt").read_text().splitlines()[-2:] == proved


def test_rehearsal_lane_stops_before_packing_when_the_agent_has_no_single_version_line(
    tmp_path: Path, upstream: SimpleNamespace
):
    installed = tmp_path / "installed"
    shutil.copytree(upstream.installed, installed, symlinks=True)
    app = installed / _AGENT_APP
    app.write_text(app.read_text() * 2, encoding="utf-8")
    _git(installed, "commit", "-q", "-am", "two version lines")
    state = tmp_path / "state"

    proc = _lane("prepare", str(installed), str(upstream.base_tar), str(state), env=upstream.env)

    assert proc.returncode == 1
    assert "holds 2 lines that set the agent's OpenAPI version; exactly one is expected" in proc.stderr
    assert not (state / "work").exists() and not (state / "state.env").exists()
    assert _git(state / "fork", "tag", "--list", "gap-rehearsal-*").stdout == ""


def test_rehearsal_lane_arguments_and_missing_inputs(tmp_path: Path):
    env = {"HOME": str(tmp_path)}
    for args in ((), ("promote",), ("prepare", "a"), ("rehearse", "a", "b"), ("differential", "a")):
        proc = _lane(*args, env=env)
        assert proc.returncode == 2 and proc.stderr.startswith("gap_rehearsal.sh prepare <installed-workspace>"), args
    lane = LANE.read_text()
    assert lane.count("check expect-refusal --rc") == 2 and '(umask 077 && mkdir "$STATE/private")' in lane
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    state.mkdir()
    bundle = tmp_path / "bundle.tar"
    bundle.write_bytes(b"")
    cases = [
        (("prepare", str(workspace), str(bundle), str(tmp_path / "new")), {}, "SNEAKERNET_TRUSTED_PUB"),
        (("prepare", str(workspace), str(bundle), str(tmp_path / "new")),
         {"SNEAKERNET_TRUSTED_PUB": str(bundle)}, "is not an installed release workspace"),
        (("prepare", str(workspace), str(tmp_path / "absent.tar"), str(tmp_path / "new")),
         {"SNEAKERNET_TRUSTED_PUB": str(bundle)}, "is not a file"),
        (("rehearse", str(workspace), str(state), "rehearsal"),
         {"SNEAKERNET_TRUSTED_PUB": str(bundle)}, "state.env is missing (did prepare finish?)"),
        (("differential", str(state), str(workspace), "python3"), {}, "state.env is missing (did prepare finish?)"),
    ]
    for args, extra, message in cases:
        proc = _lane(*args, env={**env, **extra})
        assert proc.returncode == 1 and message in proc.stderr, (args, proc.stderr)
    assert not (tmp_path / "new").exists()


def test_rehearsal_lane_marker_changes_exactly_the_agents_served_version():
    checks = gi.rehearsal_checks()
    source = (REPO / _AGENT_APP).read_text(encoding="utf-8")

    marked, base, version = checks.apply_marker(source, "0123456789ab")

    assert version == f"{base}+gap-rehearsal.0123456789ab"
    changed = [(a, b) for a, b in zip(source.splitlines(), marked.splitlines(), strict=True) if a != b]
    assert changed == [(f'app = FastAPI(title="rosetta agent", version="{base}", lifespan=lifespan)',
                        f'app = FastAPI(title="rosetta agent", version="{version}", lifespan=lifespan)')]
    assert checks.openapi_version({"info": {"version": version}}) == version
    for nonce in ("", "0123456789AB", "0123456789abc", "../../etc"):
        with pytest.raises(checks.CheckFailed, match="12 lowercase hex"):
            checks.apply_marker(source, nonce)
    with pytest.raises(checks.CheckFailed, match="holds 0 lines"):
        checks.apply_marker("app = FastAPI()\n", "0123456789ab")
    for document in ({}, {"info": {}}, {"info": {"version": 1}}, []):
        with pytest.raises(checks.CheckFailed, match="no info.version"):
            checks.openapi_version(document)


def test_rehearsal_lane_refusal_checks_follow_the_release_tools_own_lines():
    checks = gi.rehearsal_checks()
    # The fixed lines the lane waits for are the tools' own.
    assert allowlist.REFUSAL_MESSAGE.startswith(checks.CLASSIFY_REFUSAL)
    assert f'die "{checks.STAGE_GUARD_REFUSAL} — export GAP_REHEARSAL_INSTALLED_WORKSPACE' in (
        REPO / "scripts/airgap/common.sh").read_text(encoding="utf-8")
    assert f"{{archive_path.name}} {checks.LAYER_DIGEST_REFUSAL}" in (
        REPO / "scripts/gap/release.py").read_text(encoding="utf-8")

    refused = f"base_sha: a\ntarget_sha: b\nrefused\trequirements.lock.txt\tlock\n{allowlist.REFUSAL_MESSAGE}\n"
    checks.classify_refused(1, refused, "requirements.lock.txt")
    for rc, log, message in (
        (0, refused, "it must exit 1"),
        (2, refused, "it must exit 1"),
        (1, refused.replace("refused\t", "allowed-no-layer\t"), "did not list requirements.lock.txt as refused"),
        (1, refused.replace("requirements.lock.txt", "locks/x.json"), "did not list requirements.lock.txt as refused"),
        (1, "refused\trequirements.lock.txt\tlock\n", "fixed refusal line"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            checks.classify_refused(rc, log, "requirements.lock.txt")

    report = allowlist.classify_paths([_AGENT_APP, "gap/patches.md"]).to_dict()
    checks.classify_layer(report, _AGENT_APP)
    for paths, message in (
        (["gap/patches.md"], "exactly"),
        ([_AGENT_APP, "scripts/ingest.sh"], "exactly"),
        ([_AGENT_APP, "requirements.lock.txt"], "did not allow"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            checks.classify_layer(allowlist.classify_paths(paths).to_dict(), _AGENT_APP)

    guard = checks.refusal_line("stage-guard", None)
    assert guard == checks.STAGE_GUARD_REFUSAL
    checks.expect_refusal(201, f"FAIL: {guard} — export ...", guard, None)
    for rc, log, forbid, message in (
        (0, guard, None, "it must be refused"),
        (1, "FAIL: skopeo is not installed", None, "not with the expected refusal"),
        (1, f"{guard}\nVERIFIED x y", "VERIFIED", "still printed its success line"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            checks.expect_refusal(rc, log, guard, forbid)
    # A control that was given nothing to wait for has shown nothing.
    for nothing in ("", " \n"):
        with pytest.raises(checks.CheckFailed, match="no refusal line was given"):
            checks.expect_refusal(1, "any failure at all", nothing, None)
    # The layer control waits for the whole line, with the archive it changed.
    layer = checks.refusal_line("layer-digest", "app-agent-abc.tar")
    assert layer == "STOP: OCI image archive app-agent-abc.tar failed structural or digest verification"
    checks.expect_refusal(1, layer + "\n", layer, "VERIFIED")
    with pytest.raises(checks.CheckFailed, match="not with the expected refusal"):
        checks.expect_refusal(1, layer.replace("app-agent-", "app-ingest-"), layer, "VERIFIED")
    for name, archive in (("layer-digest", None), ("layer-digest", ""), ("stage-guard", "x.tar"), ("other", None)):
        with pytest.raises(checks.CheckFailed, match="no such refusal line"):
            checks.refusal_line(name, archive)


_INSTALLED_POLICY = {
    "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
    "metadata": {"name": "rehearsal-default-deny-egress", "namespace": "rag-kind-0123456789ab", "uid": "u-1"},
    "spec": {
        "podSelector": {"matchExpressions": [{"key": "app", "operator": "NotIn", "values": ["rag-openwebui"]}]},
        "policyTypes": ["Egress"],
        "egress": [
            {"to": [{"podSelector": {}}]},
            {"to": [{"ipBlock": {"cidr": "172.18.0.0/16"}}], "ports": [{"port": 6443, "protocol": "TCP"}]},
        ],
    },
}


def test_rehearsal_lane_settings_are_the_workspaces_own_resolution(tmp_path: Path):
    """The lane reads a workspace's settings through that workspace's common.sh, so the Kind
    job's airgap.env (the example file with its commented, empty lines) means what it means to
    the deploy; the records it gets back are read exactly."""
    checks = gi.rehearsal_checks()
    assert checks.settings_values(b"NAMESPACE=a\0EMBED_BASE_URL=https://h/v1?x=1 # not a comment\0PULL_SECRET=\0") == {
        "NAMESPACE": "a", "EMBED_BASE_URL": "https://h/v1?x=1 # not a comment", "PULL_SECRET": ""}
    for cut in (b"", b"NAMESPACE=a", b"NAMESPACE\0", b"=a\0"):
        with pytest.raises(checks.CheckFailed, match="resolved settings"):
            checks.settings_values(cut)
    with pytest.raises(checks.CheckFailed, match="IMAGE_SHA was not resolved"):
        checks.setting({"NAMESPACE": "a"}, "IMAGE_SHA")

    # An empty optional URL, a platform host name, an address and a value no URL reader accepts
    # are the deploy's to judge: none is refused here and none gets an alias.
    assert checks.gateway_hosts({
        "EMBED_BASE_URL": "https://test-gateway:4000/v1", "LLM_BASE_URL": "", "GATEWAY_BASE_URL": "# a comment",
        "RERANK_BASE_URL": "https://rerank.platform.example:8443/v1", "CONTEXT_LLM_BASE_URL": "http://[::1]:8000/v1",
    }) == ["test-gateway"]
    assert checks.gateway_hosts({"EMBED_BASE_URL": "https://Bad_Host:4000/v1", "LLM_BASE_URL": "http://[::1"}) == []
    assert checks.gateway_hosts({}) == []
    named = {"GATEWAY_API_KEY_SECRET": "test-gateway-keys", "PULL_SECRET": "rehearsal-pull",
             "GATEWAY_CA_CONFIGMAP": "test-gateway-ca"}
    assert checks.stand_in_objects({**named, "OTEL_BUNDLED": "1"}) == [
        ("secret", "test-gateway-keys"), ("secret", "rehearsal-pull"), ("configmap", "test-gateway-ca"),
        ("secret", "openobserve-credentials")]
    # Tracing not bundled, no pull secret: the deploy reads neither, so neither is copied.
    assert checks.stand_in_objects({**named, "PULL_SECRET": "", "OTEL_BUNDLED": "0"}) == [
        ("secret", "test-gateway-keys"), ("configmap", "test-gateway-ca")]


def test_rehearsal_namespace_gets_the_platforms_objects_and_no_workload():
    """What the lane creates before rehearse-check is of kinds that check does not count, and
    leaves the rehearsal namespace behind the installed namespace's egress boundary."""
    checks = gi.rehearsal_checks()

    listed = checks.stand_in_manifests(["test-gateway"], "rag-kind-0123456789ab", _INSTALLED_POLICY)

    kinds = [item["kind"] for item in listed["items"]]
    assert kinds == ["Service", "NetworkPolicy"]
    assert not {kind.lower() + "s" for kind in kinds} & {k.split(".")[0] for k in release._REHEARSAL_KINDS}
    # A bare Service name resolves only in its own namespace: the same name (the TLS name)
    # points at the installed namespace's stand-in. A platform host name needs no alias.
    assert listed["items"][0] == {
        "apiVersion": "v1", "kind": "Service", "metadata": {"name": "test-gateway"},
        "spec": {"type": "ExternalName",
                 "externalName": "test-gateway.rag-kind-0123456789ab.svc.cluster.local"}}
    policy = listed["items"][1]
    assert policy["metadata"] == {"name": "gap-rehearsal-default-deny-egress"}
    assert policy["spec"]["podSelector"] == _INSTALLED_POLICY["spec"]["podSelector"]
    assert policy["spec"]["policyTypes"] == ["Egress"]
    assert policy["spec"]["egress"] == [*_INSTALLED_POLICY["spec"]["egress"], {"to": [{
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "rag-kind-0123456789ab"}},
        "podSelector": {}}]}]
    assert release.check_rendered_egress({"items": [policy]}) == [policy]

    # No boundary to copy means no rehearsal, not a rehearsal without one.
    for broken, message in (
        ({**_INSTALLED_POLICY, "kind": "ConfigMap"}, "is not a NetworkPolicy"),
        ({**_INSTALLED_POLICY, "spec": {"podSelector": {}, "policyTypes": ["Egress"]}}, "does not restrict egress"),
        ({**_INSTALLED_POLICY, "spec": {**_INSTALLED_POLICY["spec"], "policyTypes": ["Ingress"]}}, "does not restrict egress"),
        ({**_INSTALLED_POLICY, "spec": {"policyTypes": ["Egress"], "egress": [{"ports": [{"port": 443}]}]}},
         "allows every destination"),
        ({**_INSTALLED_POLICY, "spec": {"policyTypes": ["Egress"], "egress": [{"to": []}]}},
         "allows every destination"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            checks.stand_in_manifests(["test-gateway"], "rag-kind-0123456789ab", broken)
    with pytest.raises(checks.CheckFailed, match="not a namespace name"):
        checks.stand_in_manifests([], "Not_A_Namespace", _INSTALLED_POLICY)
    with pytest.raises(checks.CheckFailed, match="not a Service name"):
        checks.stand_in_manifests(["a.b"], "rag-kind-0123456789ab", _INSTALLED_POLICY)
    assert [i["kind"] for i in checks.stand_in_manifests([], "rag-kind-0123456789ab", _INSTALLED_POLICY)["items"]] == [
        "NetworkPolicy"]

    secret = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque", "data": {"api-key": "c2VjcmV0"},
              "metadata": {"name": "test-gateway-keys", "namespace": "rag-kind-0123456789ab", "uid": "u-2",
                           "resourceVersion": "7", "ownerReferences": [{"name": "x"}],
                           "annotations": {"kubectl.kubernetes.io/last-applied-configuration": "{}"}}}
    # A copy carries no label, so it can never read as a Helm release Secret to rehearse-check.
    assert checks.portable_object(secret) == {
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque", "data": {"api-key": "c2VjcmV0"},
        "metadata": {"name": "test-gateway-keys"}}
    with pytest.raises(checks.CheckFailed, match="only a Secret or a ConfigMap"):
        checks.portable_object({"kind": "Deployment", "metadata": {"name": "rag-agent"}})


def test_rehearsal_lane_detects_any_change_to_the_installed_release():
    checks = gi.rehearsal_checks()

    def listing(generation=3, pod_uid="p-1", image="kind-registry:5000/agent@sha256:" + "a" * 64, extra=()):
        return {"kind": "List", "items": [
            {"kind": "Deployment", "metadata": {"name": "rag-agent", "uid": "d-1", "generation": generation}},
            {"kind": "StatefulSet", "metadata": {"name": "qdrant", "uid": "s-1", "generation": 1}},
            {"kind": "Pod", "metadata": {"name": "rag-agent-abc", "uid": pod_uid},
             "status": {"containerStatuses": [{"name": "agent", "imageID": image, "restartCount": 0}]}},
            *extra]}

    assert checks.unchanged(listing(), listing()) == 3
    restarted = listing()
    restarted["items"][2]["status"]["containerStatuses"][0]["restartCount"] = 1
    assert checks.unchanged(listing(), restarted) == 3  # a restart is not a change of release
    for after, name in (
        (listing(generation=4), "Deployment/rag-agent"),
        (listing(pod_uid="p-2"), "Pod/rag-agent-abc"),
        (listing(image="kind-registry:5000/agent@sha256:" + "b" * 64), "Pod/rag-agent-abc"),
        (listing(extra=({"kind": "Pod", "metadata": {"name": "new", "uid": "p-9"}},)), "Pod/new"),
    ):
        with pytest.raises(checks.CheckFailed, match=f"changed the installed release: {name}"):
            checks.unchanged(listing(), after)
    with pytest.raises(checks.CheckFailed, match="listed no workload"):
        checks.unchanged({"kind": "List", "items": []}, {"kind": "List", "items": []})
    with pytest.raises(checks.CheckFailed, match="not a Kubernetes List"):
        checks.unchanged({"kind": "Status"}, listing())


def _agent_listing(*pods: dict, replicas: int = 3, selector: dict | None = None) -> dict:
    return {"kind": "List", "items": [
        {"kind": "Deployment", "metadata": {"name": "rag-agent", "uid": "d-1", "generation": 4},
         "spec": {"replicas": replicas, "selector": {"matchLabels": selector or {"app": "rag-agent"}}}},
        {"kind": "StatefulSet", "metadata": {"name": "qdrant", "uid": "s-1", "generation": 1}},
        # Another workload on the agent image (the job's model stand-in is one) is not an agent pod.
        {"kind": "Pod", "metadata": {"name": "vllm-mock-1", "uid": "m-1", "labels": {"app": "vllm-mock"}},
         "status": {"phase": "Running", "containerStatuses": [
             {"name": "mock", "ready": True, "imageID": "kind-registry:5000/rosetta-agent@sha256:" + "9" * 64}]}},
        *pods]}


def _agent_pod(name: str, image: str, **changes: object) -> dict:
    status = {"name": "agent", "ready": changes.get("ready", True), "imageID": image}
    meta: dict = {"name": name, "uid": f"u-{name}", "labels": changes.get("labels", {"app": "rag-agent"})}
    if changes.get("leaving"):
        meta["deletionTimestamp"] = "2026-12-08T00:00:00Z"
    return {"kind": "Pod", "metadata": meta, "status": {
        "phase": changes.get("phase", "Running"),
        "containerStatuses": [{"name": "sidecar", "ready": True, "imageID": "r/proxy@sha256:" + "8" * 64}, status]}}


_BASE_IMAGE = "kind-registry:5000/rosetta-agent@sha256:" + "a" * 64
_GAP_IMAGE = "kind-registry:5000/rosetta-agent@sha256:" + "b" * 64


def test_rehearsal_lane_judges_only_the_ready_pods_of_one_settled_agent_rollout():
    checks = gi.rehearsal_checks()
    three = [_agent_pod(f"rag-agent-{i}", _BASE_IMAGE) for i in (2, 0, 1)]

    assert checks.agent_pods(_agent_listing(*three)) == (3, [(f"rag-agent-{i}", _BASE_IMAGE) for i in (0, 1, 2)])
    assert checks.one_image_digest(checks.agent_pods(_agent_listing(*three))[1]) == "sha256:" + "a" * 64

    # A rollout that has not settled is not judged yet: the lane lists again.
    for pods, message in (
        ([*three, _agent_pod("rag-agent-old", _GAP_IMAGE, leaving=True)], "1 agent pod\\(s\\) of an earlier rollout"),
        ([*three, _agent_pod("rag-agent-old", _GAP_IMAGE)], "wants 3 pod\\(s\\) and 4 are listed"),
        (three[:2], "wants 3 pod\\(s\\) and 2 are listed"),
    ):
        with pytest.raises(checks.NotSettled, match=message):
            checks.agent_pods(_agent_listing(*pods))
    # Everything else is a failure of the deploy it follows.
    for pods, message in (
        ([*three[:2], _agent_pod("rag-agent-1", _BASE_IMAGE, ready=False)], "agent container of pod rag-agent-1 is not ready"),
        ([*three[:2], _agent_pod("rag-agent-1", _BASE_IMAGE, phase="Pending")], "agent pod rag-agent-1 is not Running"),
        ([*three[:2], _agent_pod("rag-agent-1", "")], "pod rag-agent-1 reports no image id"),
        ([*three[:2], _agent_pod("rag-agent-1", "kind-registry:5000/rosetta-agent:tag")], "reports no image id"),
        ([*three[:2], _agent_pod("Not A Name", _BASE_IMAGE)], "no usable name"),
    ):
        with pytest.raises(checks.CheckFailed, match=message) as failed:
            checks.agent_pods(_agent_listing(*pods))
        assert not isinstance(failed.value, checks.NotSettled), message
    without_container = _agent_pod("rag-agent-1", _BASE_IMAGE)
    without_container["status"]["containerStatuses"].pop()
    with pytest.raises(checks.CheckFailed, match="agent container of pod rag-agent-1 is not ready"):
        checks.agent_pods(_agent_listing(*three[:2], without_container))
    for document, message in (
        ({"kind": "Status"}, "not a Kubernetes List"),
        ({"kind": "List", "items": three}, "lists 0 Deployments named rag-agent"),
        (_agent_listing(*three, replicas=0), "replicas and selector of Deployment rag-agent cannot be read"),
        ({"kind": "List", "items": [{"kind": "Deployment", "metadata": {"name": "rag-agent"},
                                     "spec": {"replicas": 1, "selector": {}}}]}, "replicas and selector"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            checks.agent_pods(document)
    # One rollout runs one image: a pod left on the other release is not averaged away.
    mixed = checks.agent_pods(_agent_listing(*three[:2], _agent_pod("rag-agent-1", _GAP_IMAGE)))[1]
    with pytest.raises(checks.CheckFailed, match="run 2 different images"):
        checks.one_image_digest(mixed)

    # The command the lane loops on: exit 3 asks for another listing, exit 1 stops the lane.
    def run(listing: dict, tmp: Path) -> subprocess.CompletedProcess[str]:
        (tmp / "listing.json").write_text(json.dumps(listing), encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-I", str(REPO / "scripts/ci/gap_rehearsal_checks.py"), "agent-pods",
             "--workloads", str(tmp / "listing.json"), "--pods-out", str(tmp / "pods.txt")],
            capture_output=True, text=True, check=False)

    import tempfile

    with tempfile.TemporaryDirectory() as scratch:
        tmp = Path(scratch)
        done = run(_agent_listing(*three), tmp)
        assert (done.returncode, done.stdout) == (0, "sha256:" + "a" * 64 + "\n")
        assert (tmp / "pods.txt").read_text() == "".join(f"rag-agent-{i} {_BASE_IMAGE}\n" for i in (0, 1, 2))
        (tmp / "pods.txt").unlink()
        for listing, code in (
            (_agent_listing(*three, _agent_pod("rag-agent-old", _GAP_IMAGE, leaving=True)), 3),
            (_agent_listing(*three[:2], _agent_pod("rag-agent-1", _BASE_IMAGE, ready=False)), 1),
            (_agent_listing(*three[:2], _agent_pod("rag-agent-1", _GAP_IMAGE)), 1),
        ):
            done = run(listing, tmp)
            assert (done.returncode, done.stdout) == (code, "") and not (tmp / "pods.txt").exists(), done.stderr


def test_rehearsal_lane_binds_the_running_agent_image_to_the_releases_own_archive(tmp_path: Path):
    """The pod's image id names a registry manifest; that manifest's config is the archive's.
    Fed: the release that should run, the other release still running, a registry answer that is
    not the manifest asked for, two releases that cannot be told apart, other ids than before."""
    checks = gi.rehearsal_checks()

    def layer(marker: bytes) -> bytes:
        return gi.tree_layer(gi.layer_entries("app/src", {"a.py": (0o644, marker)}))

    base, gap = tmp_path / "app-agent-base.tar", tmp_path / "app-agent-gap.tar"
    gi.make_app_image(base, src_layer=layer(b"X = 1\n"), scripts_layer=layer(b"S = 1\n"))
    gi.make_app_image(gap, src_layer=layer(b"X = 2\n"), scripts_layer=layer(b"S = 1\n"))
    configs = {path: checks.archive_config_digest(path) for path in (base, gap)}
    assert configs[base] != configs[gap]

    def pushed(path: Path) -> tuple[bytes, str]:
        manifest = json.dumps({"schemaVersion": 2, "config": {"digest": configs[path]}, "layers": []}).encode()
        return manifest, "kind-registry:5000/rosetta-agent@sha256:" + hashlib.sha256(manifest).hexdigest()

    (base_manifest, base_image), (gap_manifest, gap_image) = pushed(base), pushed(gap)
    before = _agent_listing(*[_agent_pod(f"rag-agent-old-{i}", base_image) for i in range(3)])
    restored = _agent_listing(*[_agent_pod(f"rag-agent-{i}", base_image) for i in range(3)])
    kept = _agent_listing(*[_agent_pod(f"rag-agent-{i}", gap_image) for i in range(3)])

    record, verdict = checks.pod_images("rollback", "ns", restored, base_manifest, base, gap, before, "the base ran before")

    assert record == {
        "stage": "rollback", "namespace": "ns", "workload": "Deployment/rag-agent", "replicas": 3,
        "pods": [{"pod": f"rag-agent-{i}", "image_id": base_image} for i in range(3)],
        "registry_manifest_digest": base_image.rpartition("@")[2], "registry_manifest_config_digest": configs[base],
        "archive": "app-agent-base.tar", "archive_config_digest": configs[base],
        "other_archive": "app-agent-gap.tar", "other_archive_config_digest": configs[gap],
        "image_ids_compared_with": "the base ran before", "image_ids_compared": [base_image],
        "equal": True, "problems": []}
    assert verdict == (
        f"agent image: 3 of 3 rag-agent pods are ready and run {base_image}; the registry manifest under that digest "
        f"has the config {configs[base]}, the config of app-agent-base.tar; the same image id as the base ran before")
    plain = checks.pod_images("rehearsal", "ns", kept, gap_manifest, gap)
    assert plain[0]["equal"] is True and "other_archive" not in plain[0] and "image_ids_compared" not in plain[0]
    assert plain[1].endswith(f"the config {configs[gap]}, the config of app-agent-gap.tar")

    for name, args, problems in (
        # The base images were not restored: the pods still run the gap release's image.
        ("gap image still running", (kept, gap_manifest, base, gap, before, "the base ran before"),
         ["the running image is not app-agent-base.tar: the config digests differ",
          "the image ids are not the ones the base ran before"]),
        # The registry answered with another manifest than the one the pods' image id names.
        ("another manifest", (restored, gap_manifest, base, gap, before, "the base ran before"),
         ["the manifest fetched from the registry is not the one the pods' image id names",
          "the running image is not app-agent-base.tar: the config digests differ"]),
        # Comparing a release with itself proves nothing about which of two releases runs.
        ("same archive twice", (restored, base_manifest, base, base, before, "the base ran before"),
         [("app-agent-base.tar and app-agent-base.tar hold the same image config, so this comparison cannot tell the "
           "two releases apart")]),
        # The right release, but not the image ids of the listing it is compared with.
        ("other ids than before", (restored, base_manifest, base, gap, kept, "the base ran before"),
         ["the image ids are not the ones the base ran before"]),
    ):
        record, _ = checks.pod_images("rollback", "ns", *args)
        assert (record["equal"], record["problems"]) == (False, problems), name
        assert record["pods"] and record["archive_config_digest"] == configs[base], name
    with pytest.raises(checks.CheckFailed, match="did not return a single-image manifest"):
        checks.pod_images("rollback", "ns", _agent_listing(*[_agent_pod(f"rag-agent-{i}", gap_image) for i in range(3)]),
                          json.dumps({"schemaVersion": 2, "manifests": []}).encode(), base)
    with pytest.raises(checks.CheckFailed, match="did not return a single-image manifest"):
        checks.pod_images("rollback", "ns", restored, b"not json", base)
    with pytest.raises(checks.CheckFailed, match="names no image config digest"):
        checks.pod_images("rollback", "ns", restored, b'{"config": {"digest": "latest"}}', base)
    with pytest.raises(checks.CheckFailed, match="has no description"):
        checks.pod_images("rollback", "ns", restored, base_manifest, base, gap, before, " ")
    with pytest.raises(checks.CheckFailed, match="not ready"):
        checks.pod_images("rollback", "ns", _agent_listing(
            *[_agent_pod(f"rag-agent-{i}", base_image, ready=i != 1) for i in range(3)]), base_manifest, base)

    # The command: the record is written before the verdict, and a failed comparison keeps it.
    files = {"restored": restored, "kept": kept, "before": before}
    for name, listing in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps(listing), encoding="utf-8")
    (tmp_path / "base-manifest.json").write_bytes(base_manifest)
    (tmp_path / "gap-manifest.json").write_bytes(gap_manifest)

    def run(workloads: str, manifest: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-I", str(REPO / "scripts/ci/gap_rehearsal_checks.py"), "pod-images", "--stage", "rollback",
             "--namespace", "ns", "--workloads", str(tmp_path / f"{workloads}.json"), "--manifest",
             str(tmp_path / f"{manifest}-manifest.json"), "--archive", str(base), "--other-archive", str(gap),
             "--same-as", str(tmp_path / "before.json"), "--same-as-label", "the base ran before",
             "--out", str(tmp_path / "images.json")], capture_output=True, text=True, check=False)

    done = run("restored", "base")
    assert (done.returncode, done.stdout) == (0, verdict + "\n")
    assert json.loads((tmp_path / "images.json").read_text())["equal"] is True
    done = run("kept", "gap")
    assert (done.returncode, done.stdout) == (1, "")
    assert "gap rehearsal check failed: the running image is not app-agent-base.tar: the config digests differ; the " in (
        done.stderr)
    kept_record = json.loads((tmp_path / "images.json").read_text())
    assert kept_record["equal"] is False and {pod["image_id"] for pod in kept_record["pods"]} == {gap_image}


def test_rehearsal_lane_smoke_verdict_needs_the_smokes_own_report_of_a_search_with_hits():
    checks = gi.rehearsal_checks()
    # The lines the lane waits for are smoke.sh's own.
    source = (REPO / "scripts/airgap/smoke.sh").read_text(encoding="utf-8")
    assert f'echo "{checks.SMOKE_NAMESPACE}$NAMESPACE"' in source
    assert f'echo "{checks.SMOKE_HEALTH}"' in source
    assert f'echo "{checks.SMOKE_SEARCH}\\"$QUERY\\")"' in source
    assert f'echo "{checks.SMOKE_PASSED}"' in source
    assert f'echo "{checks.SMOKE_NOT_INGESTED}"' in source

    passed = "\n".join(_SMOKE_REPORT).format(namespace="rag-kind-0123456789ab")
    checks.smoke_passed(passed, "rag-kind-0123456789ab")
    for log, message in (
        ("\n".join(_SMOKE_NOTHING_INGESTED).format(namespace="rag-kind-0123456789ab"), "found nothing ingested"),
        (passed, "did not report on the installed release's namespace"),
        (passed.replace("Smoke Search:    OK", "Smoke Search:    SKIPPED"), "did not report /healthz ok and a search"),
        (passed.replace("Agent /healthz:  OK", "Agent /healthz:  FAIL"), "did not report /healthz ok and a search"),
        (passed.replace("Status:          ACCEPTANCE CRITERIA PASSED", ""), "did not report its acceptance criteria"),
        # The lane's own words about a smoke are not the smoke's report.
        ("gap rehearsal proved: smoke: ACCEPTANCE CRITERIA PASSED in rag-kind-0123456789ab", "did not report on"),
        ("", "did not report on"),
    ):
        namespace = "rag-kind-0123456789ab-gap" if log is passed else "rag-kind-0123456789ab"
        with pytest.raises(checks.CheckFailed, match=message):
            checks.smoke_passed(log, namespace)


def test_rehearsal_lane_requires_the_installed_releases_facts_to_be_the_bases_after_the_rollback():
    checks = gi.rehearsal_checks()
    base = "1" * 40
    manifest = f"sha: {base}\ndate: 2026-11-20T00:00:00Z\nsigned: true\norigin: upstream\n".encode()
    facts = {"head": base, "tracked_changes": "0", "manifest_sha256": hashlib.sha256(manifest).hexdigest(),
             "sums_sha256": "2" * 64, "promotion_marker": "absent"}
    settings = {"NAMESPACE": "rag-kind-0123456789ab", "INTERNAL_REGISTRY": "kind-registry:5000", "IMAGE_SHA": base,
                "PULL_SECRET": ""}

    def text(**changes: str) -> str:
        return "".join(f"{key}={value}\n" for key, value in {**facts, **changes}.items())

    def judge(before: str | None = None, after: str | None = None, settings_after: dict | None = None,
              document: bytes = manifest, namespace: str = "rag-kind-0123456789ab") -> str:
        return checks.installed_facts(text() if before is None else before, text() if after is None else after,
                                      settings, settings if settings_after is None else settings_after,
                                      document, base, namespace)

    assert judge() == (
        f"installed release facts: commit {base} with no tracked change, MANIFEST sha256 {facts['manifest_sha256']} "
        f"(origin: upstream, sha: {base}), SHA256SUMS sha256 {'2' * 64}, no promotion marker, "
        f"NAMESPACE=rag-kind-0123456789ab INTERNAL_REGISTRY=kind-registry:5000 IMAGE_SHA={base}; all as before the promotion")

    gap_manifest = manifest.replace(b"origin: upstream", b"origin: gap") + b"gap_base: x\n"
    other = f"sha: {'3' * 40}\norigin: upstream\n".encode()
    for name, kwargs, message in (
        ("another commit", {"after": text(head="3" * 40)}, "not at the base release's commit"),
        ("a tracked change", {"after": text(tracked_changes="1")}, "has tracked changes"),
        ("a promotion marker", {"after": text(promotion_marker="present")}, "holds a gap promotion marker"),
        ("another MANIFEST", {"after": text(manifest_sha256=hashlib.sha256(other).hexdigest()), "document": other},
         "does not name the base release's commit"),
        ("a gap MANIFEST", {"after": text(manifest_sha256=hashlib.sha256(gap_manifest).hexdigest()),
                            "document": gap_manifest}, "is not an upstream release's"),
        ("the MANIFEST read is not the one hashed", {"document": manifest + b"\n"}, "changed while it was read"),
        ("another checksum list", {"after": text(sums_sha256="4" * 64)}, "changed since before the promotion: sums_sha256"),
        ("another namespace", {"settings_after": {**settings, "NAMESPACE": "elsewhere"}},
         "changed since before the promotion: NAMESPACE"),
        ("another registry", {"settings_after": {**settings, "INTERNAL_REGISTRY": "other:5000"}},
         "changed since before the promotion: INTERNAL_REGISTRY"),
        ("a fact that was not read", {"after": text(head="")}, "were not all read"),
        ("facts cut short", {"after": "head=" + base + "\n"}, "were not all read"),
        ("not this namespace", {"namespace": "rag-kind-0123456789ab-gap"}, "does not resolve to its namespace"),
    ):
        with pytest.raises(checks.CheckFailed, match=message):
            judge(**kwargs)
            pytest.fail(name)
    # The base was another commit all along: unchanged, and still not the base release's.
    with pytest.raises(checks.CheckFailed, match="does not resolve to its namespace and the base release's commit"):
        checks.installed_facts(text(), text(), {**settings, "IMAGE_SHA": "5" * 40}, {**settings, "IMAGE_SHA": "5" * 40},
                               manifest, base, "rag-kind-0123456789ab")
    with pytest.raises(checks.CheckFailed, match="IMAGE_SHA was not resolved"):
        judge(settings_after={"NAMESPACE": "rag-kind-0123456789ab", "INTERNAL_REGISTRY": "kind-registry:5000"})
