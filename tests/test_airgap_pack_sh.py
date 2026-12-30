"""scripts/airgap/pack.sh against a stub registry and a throwaway git repository: what it refuses before it pulls an
image, and the signed bundle that it writes. Also here: which workflow may sign, and the builder of the reference
docs, whose archives are untrusted."""

import gzip
import json
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from typing import NamedTuple

import pytest
from scripts.airgap import decompiler_image, image_manifest, reference_docs
from scripts.dependency_lock import LockError
from scripts.image_inventory import check_containerfile_bases, inventory

from tests.helpers_airgap import (
    REFDOCS_FIXTURE_SETS,
    REPO,
    copy_chart,
    copy_license_inputs,
    copy_repo_files,
    gap_release_anchor,
    make_bin_tree,
    plant_stdlib_shadows,
    release_anchor,
    release_key,
    run_sh,
    set_openwebui_pin,
    sha256_bytes,
    symlink_tools,
    system_path,
    tar_file,
    tar_gz,
    tar_link,
    write_reference_docs_fixture,
    write_stub,
)
from tests.helpers_image_inventory import (
    image_files,
    oci_archive,
    write_docker_archive,
    write_image,
)
from tests.helpers_task_artifact import (
    TASK_ASSET,
    TASK_BINARY_SHA256,
    TASK_SHA256,
    copy_task_tools,
    task_archive,
)

# A registry that has the archives of pack-images/. pack reads an archive itself, so a copy is its only call.
STUB_SKOPEO = r"""#!/bin/sh
printf '%s\n' "$*" >> "$SKOPEO_LOG"
[ "$1" = copy ] || { echo "stub skopeo: not a call that pack makes: $*" >&2; exit 1; }
for to in "$@"; do :; done
member=${to##*/}
case "$member" in app-ingest-*) member=app-ingest.tar ;; app-agent-*) member=app-agent.tar ;; esac
cp "$PACK_TEST_IMAGES/$member" "${to#oci-archive:}"
"""

# pack finds these host tools and no other one: a CI runner has a real skopeo.
TOOLS = ("sh", "dirname", "awk", "sed", "git", "tar", "sha256sum", "date", "basename", "cat", "chmod", "cp", "mkdir", "rm",
         "grep", "tr", "cut", "head", "ls", "openssl", "python3", "mktemp", "uname", "gzip", "cmp")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def _write_app_images(root: Path, files: dict[str, bytes | None]) -> None:
    """The registry's two app images; a layer of its own gives each its own digests."""
    for role in ("ingest", "agent"):
        write_image(root / "pack-images" / f"app-{role}.tar", [files, {f"app/{role}": role.encode()}], compressed=True)


@pytest.fixture(scope="module")
def checkout(tmp_path_factory) -> Path:
    """The clean clone on the connected host, with its tools and the registry's images. A test packs a copy of it."""
    root = tmp_path_factory.mktemp("pack") / "checkout"
    root.mkdir()
    make_bin_tree(root, ["common.sh", "pack.sh", "bootstrap.sh"])
    copy_task_tools(root)
    copy_repo_files(root, "images.txt", "requirements.lock.txt", "scripts/dependency_lock.py", "scripts/image_inventory.py")
    for directory in ("locks", "images"):
        shutil.copytree(REPO / directory, root / directory)
    copy_license_inputs(root)
    set_openwebui_pin(root, "sha256:PENDING")
    copy_chart(root)
    write_reference_docs_fixture(root)
    for relative, text in {
            "README.md": "Hello", "AGENTS.md": "# Agents\n", "docs/architecture.md": "# Architecture\n",
            "docs/adr/0001-fixture.md": "# ADR\n", ".agents/qdrant-skills-provenance.md": "provenance\n",
            ".agents/skills/qdrant-sizing/SKILL.md": "# Sizing\n", "charts/rosetta/Chart.yaml": "name: rosetta\n",
            "Taskfile.yml": "version: '3'\ntasks:\n  probe:\n    cmds: ['printf packed-task-ok']\n",
            "airgap.env.example": "INTERNAL_REGISTRY=fixture\n"}.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text)
    _git(root, "init", "-b", "main")
    (root / ".git/info/exclude").write_text("refdocs-cache/\n")  # the operator's cache, not packed source
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "init")

    symlink_tools(root, TOOLS)
    write_stub(root / "bin/skopeo", STUB_SKOPEO)
    (root / "pack-images").mkdir()
    for image in ("qdrant", "openobserve", "otelcol", "openwebui", "openwebui-proxy", "decompiler"):
        oci_archive(root / f"pack-images/{image}-image.tar", f"config-{image}".encode(), [f"layer-{image}".encode()],
                    compressed=True)
    _write_app_images(root, image_files(root))
    return root


@pytest.fixture
def pack_tree(checkout, tmp_path) -> Path:
    return shutil.copytree(checkout, tmp_path / "checkout", symlinks=True)


def _run_pack(root: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return run_sh(root / "scripts/airgap/pack.sh", {
        "PATH": str(root / "bin"), "SKOPEO_LOG": str(root / "skopeo.log"),
        "PACK_TEST_IMAGES": str(root / "pack-images"), "AIRGAP_APP_REGISTRY": "ghcr.io/pack-test",
        "SNEAKERNET_SIGNING_KEY": str(release_key()), "AIRGAP_TASK_ARCHIVE": str(task_archive()),
        "AIRGAP_REFDOCS_CACHE": str(root / "refdocs-cache"), **env}, root)


# --- refused before an image is pulled ---


def _refused_before_any_pull(root: Path, *messages: str, **env: str) -> None:
    run = _run_pack(root, **env)
    assert run.returncode != 0, run.stdout
    assert [message for message in messages if message not in run.stderr] == [], run.stderr
    assert not (root / "skopeo.log").exists()
    assert not list((root / "dist").glob("SHA256SUMS*"))


def test_pack_missing_skopeo_fails_closed(pack_tree):
    (pack_tree / "bin/skopeo").unlink()
    _refused_before_any_pull(pack_tree, "skopeo is required on the connected pack host")


def test_pack_missing_signing_key_fails_closed(pack_tree):
    _refused_before_any_pull(pack_tree, "SNEAKERNET_SIGNING_KEY file not found",
                             SNEAKERNET_SIGNING_KEY=str(pack_tree / "no.key"))


def test_pack_outside_git_repo_fails_closed(pack_tree):
    (pack_tree / ".git").rename(pack_tree / "moved")
    _refused_before_any_pull(pack_tree, "run from a git clone of the repository")


def test_pack_sha_mismatch_fails_closed(pack_tree):
    _refused_before_any_pull(pack_tree, "is not the checked-out commit", "airgap.env", IMAGE_SHA="f" * 40)


def test_pack_refuses_several_chart_archives(pack_tree):
    chart = next((pack_tree / "charts").glob("qdrant-*.tgz"))
    shutil.copy(chart, chart.with_name("qdrant-9.9.9.tgz"))
    _refused_before_any_pull(pack_tree, "exactly one vendored Qdrant chart is required")


def test_pack_refuses_a_re_added_oauth_proxy_pin_before_any_copy(pack_tree):
    """The packer's fixed refusal is the migration for the retired member and MANIFEST fields."""
    with (pack_tree / "images.txt").open("a") as pins:
        pins.write("registry.redhat.io/openshift4/ose-oauth-proxy:v4.14 sha256:" + "b" * 64 + "\n")
    _refused_before_any_pull(pack_tree, "oauth-proxy-image.tar", "ADR-0018")


def test_pack_refuses_unreviewed_license_change_before_any_image_call(pack_tree):
    """pack only asks the licence inventory; what that refuses is in its own tests."""
    with (pack_tree / "licenses/vendored/qdrant-skills/LICENSE").open("a") as text:
        text.write("\nchanged\n")
    _refused_before_any_pull(pack_tree, "license inventory check failed", "license-inventory: FAIL")


def test_pack_refuses_a_containerfile_base_digest_off_the_pin(pack_tree):
    """pack only asks the check of the recipes; the forms are below and in test_dependency_lock.py."""
    recipe = pack_tree / "images/Containerfile.ingest"
    recipe.write_text(re.sub(r"@sha256:[0-9a-f]{64}", "@sha256:" + "0" * 64, recipe.read_text()))
    _refused_before_any_pull(pack_tree, "Containerfile base digest check failed")


def test_pack_refuses_a_decompiler_image_of_other_sources(pack_tree):
    """The deploy asks for the tag of this commit's sources, so a bundle with another image could never be deployed."""
    _refused_before_any_pull(pack_tree, f"must end in /rosetta-decompiler:{decompiler_image.tag(pack_tree)}",
                             AIRGAP_DECOMPILER_IMAGE="ghcr.io/pack-test/rosetta-decompiler:src-0123456789abcdef")


@pytest.mark.parametrize("directive", [
    "COPY --from=evil.example/img:latest / /x",
    "COPY --from=docker.io/library/busybox@sha256:" + "a" * 64 + " / /x",  # by digest, and not in images.txt
    "COPY --from=missingstage \\\n    / /x",
], ids=["copy-external", "copy-digest-not-in-images", "continued"])
def test_pack_refuses_a_containerfile_that_reads_from_an_external_image(tmp_path, directive):
    """A non-FROM image reference is as unpinned as an off-pin FROM."""
    copy_repo_files(tmp_path, "images.txt", "locks/cp314-linux-x86_64.json", "images/Containerfile.agent")
    check_containerfile_bases(tmp_path)
    with (tmp_path / "images/Containerfile.agent").open("a") as recipe:
        recipe.write(f"\n{directive}\n")
    with pytest.raises(LockError, match="copies from or mounts a non-stage image"):
        check_containerfile_bases(tmp_path)


@pytest.mark.parametrize("dirt", ["modified", "assume-unchanged", "skip-worktree", "staged"])
def test_pack_refuses_a_dirty_tree_before_signing(pack_tree, dirt):
    """The git bundle records clean HEAD, so a dirty tree must not be signed. Two index flags hide the edit."""
    if dirt in ("assume-unchanged", "skip-worktree"):
        _git(pack_tree, "update-index", f"--{dirt}", "README.md")
    (pack_tree / "README.md").write_text("tampered\n")
    if dirt == "staged":
        _git(pack_tree, "add", "README.md")
    _refused_before_any_pull(pack_tree, "pack tree is not the clean checked-out commit")


def test_pack_rejects_bad_task_before_image_calls(pack_tree):
    (pack_tree / "unapproved.tar.gz").write_bytes(b"not Task")
    _refused_before_any_pull(pack_tree, "Task archive", AIRGAP_TASK_ARCHIVE=str(pack_tree / "unapproved.tar.gz"))


def test_pack_refuses_a_tampered_reference_docs_archive_before_pulling_images(pack_tree):
    with min((pack_tree / "refdocs-cache").iterdir()).open("ab") as cached:
        cached.write(b"tampered")
    _refused_before_any_pull(pack_tree, "cached archive does not match the pinned sha256",
                             "reference docs could not be packed")


# --- the bundle ---


EARLIER = ("app-agent-0.tar", "qdrant-pdf-rag-{}.tar")  # of a pack before the refused one


class Packed(NamedTuple):
    root: Path
    refused: subprocess.CompletedProcess[str]
    left: set[str]  # what the refused run left in dist/
    run: subprocess.CompletedProcess[str]


def _packed_twice(root: Path) -> Packed:
    """Two runs in one clone. For the first the registry has one image as a docker archive, so it is refused with
    dist/ half filled. The second one is an ordinary pack."""
    _git(root, "branch", "other", _git(root, "commit-tree", "-p", "HEAD", "-m", "not merged", "HEAD^{tree}"))
    member = root / "pack-images/otelcol-image.tar"
    good = member.read_bytes()
    write_docker_archive(member, [{"etc/otelcol": b"otelcol"}])
    (root / "dist").mkdir(exist_ok=True)
    for earlier in EARLIER:
        (root / "dist" / earlier.format(_git(root, "rev-parse", "HEAD"))).touch()
    refused = _run_pack(root)
    left = {path.name for path in (root / "dist").iterdir()}
    member.write_bytes(good)
    (root / "skopeo.log").unlink()
    return Packed(root, refused, left, _run_pack(root))


def _pinned(root: Path, image: str) -> str:
    """The image by the digest in images.txt, without its tag: skopeo refuses a reference that has both."""
    return re.search(rf"(?m)^(\S*{image}):\S+\s+(sha256:\S+)$", (root / "images.txt").read_text()).expand(r"\1@\2")


def _digests(root: Path, member: str) -> tuple[str, str]:
    """The manifest digest and the config digest of a registry image."""
    with tarfile.open(root / "pack-images" / member) as archive:
        entry = json.load(archive.extractfile("index.json"))["manifests"][0]
        manifest = json.load(archive.extractfile(f"blobs/sha256/{entry['digest'][7:]}"))
    return entry["digest"], manifest["config"]["digest"]


def _platform_images_are_files_of_their_image_alone(root: Path, *images: str) -> None:
    """Not as skopeo wrote them, with the time of the pull. What the same file means: the load suite."""
    for image in images:
        again = shutil.copy(root / f"pack-images/{image}-image.tar", root / "again.tar")
        assert image_manifest.main(["repack", again, os.devnull]) == 0
        assert (root / f"dist/{image}-image.tar").read_bytes() == Path(again).read_bytes(), image


def _bootstrap(root: Path, directory: Path, **env: str) -> Path:
    """Unpack the tarball of this clone elsewhere and run the bootstrap.sh in it; returns the workspace."""
    directory.mkdir()
    with tarfile.open(next((root / "dist").glob("qdrant-pdf-rag-*.tar"))) as archive:
        archive.extractall(directory, filter="data")
    run = run_sh(Path("bootstrap.sh"), {"PATH": system_path(), **env}, directory)
    assert run.returncode == 0, run.stdout + run.stderr
    return directory / "qdrant-pdf-rag"


def test_pack_refuses_an_unverified_image_then_builds_a_tarball_that_a_bastion_accepts(pack_tree, tmp_path):
    packed = _packed_twice(pack_tree)
    _refused_an_image_member_that_is_not_a_verified_oci_archive(packed)
    _is_a_verified_tarball(packed)
    _origin_is_signed_and_the_real_guard_accepts_it_with_both_anchors(packed, tmp_path)


def _is_a_verified_tarball(packed: Packed) -> None:
    root, run = packed.root, packed.run
    assert run.returncode == 0, run.stderr
    dist, head = root / "dist", _git(root, "rev-parse", "HEAD")
    # Work on another branch is no part of the release, so it must not travel under its signature.
    assert _git(root, "bundle", "list-heads", "dist/repo.bundle").splitlines() == [f"{head} HEAD", f"{head} refs/heads/main"]

    members = {"qdrant": "qdrant-image.tar", "openobserve": "openobserve-image.tar", "otelcol": "otelcol-image.tar",
               "ingest": f"app-ingest-{head}.tar", "agent": f"app-agent-{head}.tar"}
    refs = {"qdrant": _pinned(root, "qdrant/qdrant"), "openobserve": _pinned(root, "openobserve/openobserve"),
            "otelcol": _pinned(root, "otel/opentelemetry-collector-contrib"),
            "ingest": f"ghcr.io/pack-test/rosetta-ingest:{head}", "agent": f"ghcr.io/pack-test/rosetta-agent:{head}"}
    # Each image as the registry has it, with no conversion. Open WebUI is not among them: its pin is pending.
    assert (root / "skopeo.log").read_text().splitlines() == [
        f"copy --preserve-digests docker://{refs[image]} oci-archive:{dist}/{member}" for image, member in members.items()]
    assert "Open WebUI pin is sha256:PENDING: not bundled" in run.stdout

    lines = (dist / "MANIFEST.txt").read_text().splitlines()
    manifest = dict(line.split(": ", 1) for line in lines)
    assert len(manifest) == len(lines), "a key stands twice"
    assert not [key for key in manifest if key.startswith(("openwebui", "oauth_proxy", "decompiler"))]
    docs_sha = sha256_bytes((dist / "reference-docs.tar.gz").read_bytes())
    # The digests are those of the bundled archives, not the ones that images.txt has for the pull.
    digests = {image: _digests(root, member.replace(f"-{head}", "")) for image, member in members.items()}
    expected = {"sha": head, "image_format": "oci-archive", "signed": "ephemeral", "origin": "upstream", **refs,
                **{f"{image}_digest": digest for image, (digest, _) in digests.items()},
                **{f"{image}_config_digest": config for image, (_, config) in digests.items()},
                "task_sha256": TASK_SHA256, "task_binary_sha256": TASK_BINARY_SHA256,
                "chart_sha256": sha256_bytes(next((root / "charts").glob("qdrant-*.tgz")).read_bytes()),
                "reference_docs_sha256": docs_sha, "reference_docs_sets": "2"}
    assert {key: manifest.get(key) for key in expected} == expected

    sbom = json.loads((dist / "sbom.json").read_text())
    assert sbom["image_sha"] == head
    assert {image["name"]: image["digest"] for image in sbom["images"]} == {
        **{image: digests[image][0] for image in ("qdrant", "openobserve", "otelcol")},
        **{f"app-{role}": digests[role][0] for role in ("ingest", "agent")}}
    assert [sbom["host_tools"][0][key] for key in ("sha256", "license", "license_file")] == [TASK_SHA256, "MIT", "task-LICENSE"]
    assert sbom["reference_docs"]["sha256"] == docs_sha
    assert [docs["id"] for docs in sbom["reference_docs"]["sets"]] == list(REFDOCS_FIXTURE_SETS)

    _platform_images_are_files_of_their_image_alone(root, "qdrant", "openobserve", "otelcol")

    # The tarball holds these members and no other; the signed list has the checksum of each.
    signed = {"bootstrap.sh", "repo.bundle", "reference-docs.tar.gz", TASK_ASSET, "task-pin.txt", "task-LICENSE",
              *members.values(), "MANIFEST.txt", "PACKING_RECORD.txt", "sbom.json",
              "THIRD-PARTY-NOTICES.txt", "sneakernet-signing.pub"}
    tarball = dist / f"qdrant-pdf-rag-{head}.tar"
    with tarfile.open(tarball) as archive:
        assert sorted(archive.getnames()) == sorted([*signed, "SHA256SUMS", "SHA256SUMS.sig"])
    assert sorted((dist / "SHA256SUMS").read_text().splitlines()) == sorted(
        f"{sha256_bytes((dist / name).read_bytes())}  {name}" for name in signed)
    assert (dist / f"{tarball.name}.sha256").read_text() == f"{sha256_bytes(tarball.read_bytes())}  {tarball.name}\n"

    notices = (dist / "THIRD-PARTY-NOTICES.txt").read_text()
    # The fixture changes image pins, so the repository's own release approval does not hold for this inventory.
    for text in ("Apache License", "MIT License", "Components awaiting owner decision: 0",
                 "Owner approval of this inventory: stale\n", "docs:demo-guide  [approved]", "docs:demo-site  [approved]",
                 "licence texts: reference-docs/sets/demo-guide/LICENSE in reference-docs.tar.gz",
                 "licence texts: reference-docs/sets/demo-site/COPYING in reference-docs.tar.gz"):
        assert text in notices
    assert "pymupdf==" not in notices.split("COMPONENTS")[0]
    record = (dist / "PACKING_RECORD.txt").read_text()
    for text in ("Task host tool:", "Third-party notices: THIRD-PARTY-NOTICES.txt",
                 "Reference docs:      reference-docs.tar.gz (2 upstream doc sets",
                 sha256_bytes((dist / "sneakernet-signing.pub").read_bytes())):  # of the public key, never of the other
        assert text in record
    assert "Open WebUI Image" not in record


def _origin_is_signed_and_the_real_guard_accepts_it_with_both_anchors(packed: Packed, tmp_path: Path) -> None:
    """The tarball on a bastion: its own bootstrap.sh makes a workspace whose Task runs and whose reference docs are
    whole, and the guard of the live stages accepts the signed origin. The gap key in the upstream role is refused."""
    both = {"SNEAKERNET_TRUSTED_PUB": str(release_anchor()), "SNEAKERNET_GAP_TRUSTED_PUB": str(gap_release_anchor())}
    workspace = _bootstrap(packed.root, tmp_path / "fresh offline extraction", **both)
    probe = subprocess.run([workspace / ".tools/bin/task", "probe"], cwd=workspace, env={"PATH": system_path()},
                           capture_output=True, text=True, check=False)
    assert (probe.returncode, probe.stdout) == (0, "packed-task-ok"), probe.stderr
    _assert_reference_docs(packed.root, workspace / "dist/reference-docs")

    def guard(**anchors: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["sh", "-c", ". scripts/airgap/common.sh; MANIFEST=dist/MANIFEST.txt; check_checkout_sha",
             "scripts/airgap/guard"], cwd=workspace, capture_output=True, text=True, check=False,
            env={"PATH": system_path(), "HOME": str(tmp_path), **anchors})

    accepted = guard(**both)
    assert (accepted.returncode, accepted.stderr) == (0, "")
    swapped = guard(SNEAKERNET_TRUSTED_PUB=str(gap_release_anchor()))
    assert swapped.returncode == 1
    assert swapped.stderr.startswith("FAIL: bundle pubkey does not match SNEAKERNET_TRUSTED_PUB, the release "
                                     "trust anchor for the bundle's origin (upstream)")


def _assert_reference_docs(tree: Path, unpacked: Path) -> None:
    """Exactly the kept subsets, the licence files and the project docs, byte for byte, with an index and a complete
    checksum list."""
    kept = {"demo-guide": ("LICENSE", "docs/index.md", "docs/deep/page.md"), "demo-site": ("COPYING", "content/a.md")}
    expected = {f"sets/{ident}/{name}": REFDOCS_FIXTURE_SETS[ident]["files"][name]
                for ident, names in kept.items() for name in names}
    for name in ("README.md", "AGENTS.md", "LICENSE", "licenses/vendored/qdrant-skills/LICENSE", "NOTICE.qdrant-skills",
                 "docs/architecture.md", "docs/adr/0001-fixture.md", ".agents/qdrant-skills-provenance.md",
                 ".agents/skills/qdrant-sizing/SKILL.md"):
        expected[f"project/{name}"] = (tree / name).read_bytes()
    found = {p.relative_to(unpacked).as_posix(): p.read_bytes() for p in unpacked.rglob("*") if p.is_file()}
    sums, index = found.pop("FILES.sha256").decode(), found["INDEX.md"].decode()
    assert sorted(sums.splitlines()) == sorted(f"{sha256_bytes(body)}  {name}" for name, body in found.items())
    del found["INDEX.md"]
    assert found == expected
    assert f"Packed from commit `{_git(tree, 'rev-parse', 'HEAD')}`" in index
    assert "| demo-guide | Fixture demo-guide | 1.0 | fixture/demo-guide@0123abc | MIT | `sets/demo-guide/` | 3 |" in index
    assert "| demo-site | Fixture demo-site | 1.0 | fixture/demo-site@0123abc | BSD-2-Clause | `sets/demo-site/` | 2 |" in index
    # The unlicensed upstream manuals are not shipped; the index says so.
    assert "OpenObserve (openobserve.ai/docs) are not included: upstream publishes them with no licence." in index


def _refused_an_image_member_that_is_not_a_verified_oci_archive(packed: Packed) -> None:
    """pack binds digests only from an archive that it has read whole. A changed blob: the load suite."""
    assert packed.refused.returncode != 0
    assert "otelcol-image.tar is not a single-image oci-archive" in packed.refused.stderr
    assert "otelcol-image.tar" in packed.left and not [name for name in packed.left if name.startswith("SHA256SUMS")]
    assert not [name for name in packed.left if name.startswith("qdrant-pdf-rag") or name == EARLIER[0]]


def test_pack_bundles_the_optional_images_and_runs_no_stdlib_shadow(pack_tree, tmp_path):
    """ADR-0007: with a recorded pin the image and its allow-list proxy join the bundle, and the decompiler's when it is
    named; its bootstrap.sh takes them. The upstream image that ours is built from is never pulled. This run has a trusted key and says so.
    The signing key is set while pack runs, so every python3 start is isolated: a module of the standard library's
    name that a group-only change adds beside a script or at the root, as source or as bytecode, does not run."""
    marker = tmp_path / "ran.log"
    python = shutil.which("python3", path=str(pack_tree / "bin"))
    planted = [
        *plant_stdlib_shadows(pack_tree, {"": ("json",), "scripts": ("argparse", "hashlib"),
                                          "scripts/airgap": ("argparse", "hashlib")}, marker, "py", python),
        *plant_stdlib_shadows(pack_tree, {"scripts": ("json",), "scripts/airgap": ("json", "tarfile")}, marker, "pyc", python)]
    set_openwebui_pin(pack_tree, "sha256:" + "e" * 64)
    _git(pack_tree, "add", "-f", *planted)
    _git(pack_tree, "commit", "-qam", "record the pin, and a group-only change")
    decompiler = f"ghcr.io/pack-test/rosetta-decompiler:{decompiler_image.tag(pack_tree)}"
    run = _run_pack(pack_tree, SNEAKERNET_KEY_TRUSTED="true", AIRGAP_DECOMPILER_IMAGE=decompiler)
    assert run.returncode == 0, run.stderr
    assert not marker.exists(), marker.read_text()
    # Both forms are live: without -I the same script loads them.
    subprocess.run([python, "scripts/license_inventory.py", "--root", ".", "check"], cwd=pack_tree, capture_output=True,
                   check=False)
    assert "/argparse.py\n" in marker.read_text() and "/json.pyc\n" in marker.read_text()

    assert (pack_tree / "dist/SHA256SUMS.sig").is_file()
    assert "Open WebUI pin is sha256:PENDING" not in run.stdout
    dist = pack_tree / "dist"
    manifest, listed, notices, record = (
        (dist / name).read_text() for name in ("MANIFEST.txt", "SHA256SUMS", "THIRD-PARTY-NOTICES.txt", "PACKING_RECORD.txt"))
    assert "signed: true\n" in manifest
    calls = (pack_tree / "skopeo.log").read_text().splitlines()
    images = json.loads((dist / "sbom.json").read_text())["images"]
    assert len(calls) == len(images) == 8
    # What it is built from stands in no lock of ours.
    built = next(image for image in images if image["name"] == "decompiler").pop("built_from")
    assert [entry["name"] for entry in built] == ["ghidra", "jdk"] and all(len(entry["sha256"]) == 64 for entry in built)
    for name, ref in (("openwebui", f"ghcr.io/yonatan895/rosetta-openwebui@sha256:{'e' * 64}"),
                      ("openwebui-proxy", _pinned(pack_tree, "nginxinc/nginx-unprivileged")),
                      ("decompiler", decompiler)):
        assert f"copy --preserve-digests docker://{ref} oci-archive:{dist}/{name}-image.tar" in calls
        digest, config = _digests(pack_tree, f"{name}-image.tar")
        fact = name.replace("-", "_")
        assert f"\n{fact}: {ref}\n{fact}_digest: {digest}\n{fact}_config_digest: {config}\n" in manifest
        assert {"name": name, "ref": ref, "digest": digest} in images
        assert f"  {name}-image.tar\n" in listed
        assert name == "decompiler" or f"image:{name}  [approved]" in notices
    _platform_images_are_files_of_their_image_alone(pack_tree, "openwebui", "openwebui-proxy", "decompiler")
    assert "LicenseRef-Open-WebUI-License" in notices
    assert f"Open WebUI Image:    ghcr.io/yonatan895/rosetta-openwebui@sha256:{'e' * 64}\n" in record
    _bootstrap(pack_tree, tmp_path / "unpacked")


def test_pack_rejects_actual_inventory_drift_before_signing(pack_tree):
    """An app image has a package that its lock does not name."""
    files = image_files(pack_tree)
    files["opt/app-root/lib/python3.14/site-packages/injected-1.0.dist-info/METADATA"] = b"Name: injected\nVersion: 1.0\n"
    _write_app_images(pack_tree, files)
    run = _run_pack(pack_tree)
    assert run.returncode != 0 and "SBOM reconciliation failed" in run.stderr
    assert not list((pack_tree / "dist").glob("SHA256SUMS*"))


def test_the_sbom_refuses_an_image_receipt_that_omits_a_package(checkout, tmp_path):
    files = image_files(checkout)
    receipt = json.loads(files["opt/rag-locks/installed-inventory.json"])
    receipt["packages"].popitem()
    files["opt/rag-locks/installed-inventory.json"] = json.dumps(receipt).encode()
    write_image(tmp_path / "image.tar", [files])
    with pytest.raises(LockError, match="image receipt omits or misattributes installed packages"):
        inventory(checkout, tmp_path / "image.tar")


# --- the release signing key is reachable only from the protected path

_SIGNING_ENV = "release-signing"
_MAIN_REF = "refs/heads/main"


def _workflow_jobs():
    import yaml

    for path in sorted((REPO / ".github" / "workflows").glob("*.yml")):
        doc = yaml.safe_load(path.read_text())
        for name, job in (doc.get("jobs") or {}).items():
            yield path.name, name, job


def test_signing_secret_and_trusted_flag_only_on_protected_release_path():
    """Same-repo PR workflows get repository secrets, so the secret lives in a protected
    environment (main only) and every read and the trusted flag are gated on the main ref."""
    seen = 0
    for wf, name, job in _workflow_jobs():
        steps = job.get("steps") or []
        text = json.dumps(job)
        reads_key = "secrets.SNEAKERNET_SIGNING_KEY" in text
        sets_trusted = re.search(r"SNEAKERNET_KEY_TRUSTED=true", text) is not None
        if not (reads_key or sets_trusted):
            continue
        seen += 1
        where = f"{wf}:{name}"
        env = job.get("environment")
        env_name = env.get("name") if isinstance(env, dict) else env
        assert env_name and _SIGNING_ENV in str(env_name), f"{where}: no {_SIGNING_ENV} environment"
        # Branch dispatches must fall back to an environment without the secret.
        assert _MAIN_REF in str(env_name), f"{where}: environment not selected by main ref"
        assert "pull_request" not in str(job.get("if", "")), f"{where}: PR-triggerable"
        for step in steps:
            step_text = json.dumps(step)
            if "secrets.SNEAKERNET_SIGNING_KEY" in step_text:
                for value in (step.get("env") or {}).values():
                    if "secrets.SNEAKERNET_SIGNING_KEY" in str(value):
                        assert _MAIN_REF in str(value), f"{where}: secret read not gated on main"
            if "SNEAKERNET_KEY_TRUSTED=true" in step_text:
                run = step.get("run", "")
                before = run.split("SNEAKERNET_KEY_TRUSTED=true")[0]
                assert "GITHUB_REF" in before and "refs/heads/main" in before, (
                    f"{where}: trusted flag not guarded by the main ref")
                assert "GITHUB_EVENT_NAME" in before, f"{where}: trusted flag not guarded by event"
    assert seen, "signing step not found: update this contract if it moved"


def _eval_gha(expr: str, event: str, ref: str, secret: str = "SECRET") -> str:
    """Evaluate the `a && b && 'x' || 'y'` subset of a workflow expression."""
    body = re.fullmatch(r"\s*\$\{\{(.*)\}\}\s*", str(expr), re.DOTALL)
    assert body, f"not a plain expression: {expr!r}"
    py = body.group(1).replace("&&", " and ").replace("||", " or ")
    py = py.replace("github.event_name", repr(event)).replace("github.ref", repr(ref))
    py = py.replace("secrets.SNEAKERNET_SIGNING_KEY", repr(secret))
    assert not re.search(r"[A-Za-z_]\w*\.\w", re.sub(r"'[^']*'", "", py)), f"unknown context: {expr!r}"
    return str(eval(py, {"__builtins__": {}}))


def test_only_manual_main_dispatch_signs_and_nightly_packs_ephemeral():
    """Schedule on main packs with the ephemeral key (no approval prompt);
    only workflow_dispatch on main reaches release-signing, the secret and trust."""
    import yaml

    doc = yaml.safe_load((REPO / ".github" / "workflows" / "e2e.yml").read_text())
    job = doc["jobs"]["airgap-package"]
    step = next(s for s in job["steps"] if s.get("name") == "airgap-pack")
    key_expr = step["env"]["SNEAKERNET_SIGNING_KEY"]
    cond = re.search(r"if (\[[^\n]*\]); then\s*\n\s*export SNEAKERNET_KEY_TRUSTED=true", step["run"])
    assert cond, "trusted-flag guard not found"
    matrix = [
        ("schedule", _MAIN_REF, "branch-unsigned", "", False),
        ("workflow_dispatch", _MAIN_REF, _SIGNING_ENV, "SECRET", True),
        ("workflow_dispatch", "refs/heads/feature", "branch-unsigned", "", False),
        ("schedule", "refs/heads/feature", "branch-unsigned", "", False),
        ("pull_request", "refs/pull/1/merge", "branch-unsigned", "", False),
        ("push", _MAIN_REF, "branch-unsigned", "", False),
    ]
    for event, ref, env_name, secret, trusted in matrix:
        where = f"{event}@{ref}"
        assert _eval_gha(job["environment"], event, ref) == env_name, where
        assert _eval_gha(key_expr, event, ref) == secret, where
        out = subprocess.run(
            ["sh", "-c", f"{cond.group(1)} && echo trusted"], capture_output=True, text=True, check=False,
            env={"PATH": os.environ["PATH"], "GITHUB_REF": ref, "GITHUB_EVENT_NAME": event})
        assert (out.stdout.strip() == "trusted") is trusted, f"{where}: trusted flag"


def test_only_the_signed_run_publishes_the_decompiler_image_and_builds_it_only_where_the_registry_says_it_has_none(tmp_path):
    """The tag names the sources, so what stands under it is never made again: a site has it already. A registry that
    does not answer is no reason to build. Any other run neither asks nor publishes: its bundle is without the image."""
    import yaml

    jobs = yaml.safe_load((REPO / ".github" / "workflows" / "e2e.yml").read_text())["jobs"]
    look, *build = jobs["image-decompiler"]["steps"][1:]
    assert jobs["image-decompiler"]["environment"] == jobs["airgap-package"]["environment"]  # the maintainer's approval
    assert all(step["if"] == "steps.image.outputs.missing == 'true'" for step in build)
    wrote = [step.get("run", "") for step in build]
    done = [next(i for i, run in enumerate(wrote) if word in run) for word in ("docker build", "pytest", "check_junit_clean.py", "docker push")]
    assert done == sorted(done) and done[-1] == len(wrote) - 1
    pack = next(s for s in jobs["airgap-package"]["steps"] if s.get("name") == "airgap-pack")
    assert pack["env"]["AIRGAP_DECOMPILER_IMAGE"] == "${{ needs.image-decompiler.outputs.image }}"
    write_stub(tmp_path / "docker", '#!/bin/sh\ncase "$1" in login) cat >/dev/null ;; buildx) echo "$SAID" >&2; exit "$RC" ;; *) exit 9 ;; esac\n')
    for event, ref, rc, said, missing in (
        ("workflow_dispatch", _MAIN_REF, 0, "Name: it", "false"),
        ("workflow_dispatch", _MAIN_REF, 1, "ERROR: ghcr.io/x: not found", "true"),
        ("workflow_dispatch", _MAIN_REF, 1, "ERROR: 503 Service Unavailable", None),
        ("workflow_dispatch", "refs/heads/feature", 1, "ERROR: ghcr.io/x: not found", "false"),
        ("schedule", _MAIN_REF, 1, "ERROR: ghcr.io/x: not found", "false"),
    ):
        out = tmp_path / "out"
        out.write_text("")
        run = subprocess.run(["bash", "-e", "-c", look["run"]], cwd=REPO, capture_output=True, text=True, check=False, env={
            "PATH": system_path(tmp_path), "GITHUB_REPOSITORY_OWNER": "Owner", "GITHUB_REF": ref, "GITHUB_EVENT_NAME": event, "GITHUB_OUTPUT": str(out),
            "GITHUB_STEP_SUMMARY": os.devnull, "GITHUB_TOKEN": "t", "GITHUB_ACTOR": "a", "RC": str(rc), "SAID": said})
        image = [f"image=ghcr.io/owner/rosetta-decompiler:{decompiler_image.tag(REPO)}"] if (event, ref) == ("workflow_dispatch", _MAIN_REF) else []
        assert out.read_text().split() == (image if missing is None else [*image, f"missing={missing}"]), run.stderr
        assert (run.returncode == 0) == (missing is not None)


def test_openwebui_product_image_is_the_pinned_upstream_plus_one_ownership_layer():
    """ADR-0007 R1: images/openwebui/Containerfile derives from exactly the upstream
    slim digest recorded in images.txt, adds no content (no COPY/ADD, no installs,
    no downloads) and ends as a non-root UID in group 0 (restricted-v2)."""
    text = (REPO / "images" / "openwebui" / "Containerfile").read_text()
    instructions = [line.split(None, 1) for line in text.replace("\\\n", " ").splitlines()
                    if line.strip() and not line.lstrip().startswith("#")]
    froms = [parts[1].strip() for parts in instructions if parts[0] == "FROM"]
    pins = {p[0]: p[1] for p in (line.split() for line in (REPO / "images.txt").read_text().splitlines()
                                 if line.strip() and not line.lstrip().startswith("#")) if len(p) >= 2}
    upstream = next(k for k in pins if k.startswith("ghcr.io/open-webui/open-webui:"))
    assert froms == [f"{upstream.partition(':')[0]}@{pins[upstream]}"]
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", pins[upstream])
    forbidden = {"COPY", "ADD"}
    assert not forbidden & {parts[0] for parts in instructions}
    runs = " ".join(parts[1] for parts in instructions if parts[0] == "RUN")
    assert not re.search(r"\b(pip|npm|apt|apt-get|apk|curl|wget|dnf|microdnf)\b", runs)
    assert [parts[1].strip() for parts in instructions if parts[0] == "USER"][-1] == "1000:0"
    # The derived pin is named for the product repository and the same upstream tag.
    derived = next(k for k in pins if k.startswith("ghcr.io/yonatan895/rosetta-openwebui:"))
    assert derived.partition(":")[2] == upstream.partition(":")[2]


# --- the builder of the reference docs: archives are untrusted, pins fail closed ---

DOC_ROOT = "doc-set-0123abc"
GOOD_DOC_ENTRIES = [tar_file(f"{DOC_ROOT}/LICENSE", b"MIT License\n"), tar_file(f"{DOC_ROOT}/docs/index.md", b"# Index\n"),
                    tar_file(f"{DOC_ROOT}/src/main.go", b"package main\n")]


def _refdocs_build(tmp_path: Path, archives: dict[str, bytes], *options: str, **row) -> int:
    """The builder's verdict on sets with these archives, one set each; a field given here replaces the good one."""
    sets = [{"id": name, "component": name, "version": "1", "source": "fixture", "url": f"https://example.invalid/{name}",
             "sha256": sha256_bytes(data), "license": "MIT", "license_files": ["LICENSE"], "include": ["docs/**"], **row}
            for name, data in archives.items()]
    (tmp_path / "manifest.json").write_text(json.dumps({"schema_version": 1, "sets": sets}))
    # What git archive --format=tar gives: no top-level directory.
    project = tar_gz([tar_file("LICENSE", b"project licence\n"), tar_file("docs/a.md", b"a\n")])
    (tmp_path / "project.tar").write_bytes(gzip.decompress(project))
    return reference_docs.main([
        "build", "--manifest", str(tmp_path / "manifest.json"), "--project-tar", str(tmp_path / "project.tar"),
        "--work", str(tmp_path / "work"), "--source-sha", "a" * 40, "--mtime", "1700000000",
        "--output", str(tmp_path / "reference-docs.tar.gz"), *options])


def _refdocs_cached(tmp_path: Path, entries: list, **row) -> int:
    """One set, whose archive of these entries is in the offline cache."""
    data = tar_gz(entries)
    (tmp_path / "cache").mkdir(exist_ok=True)
    (tmp_path / "cache" / sha256_bytes(data)).write_bytes(data)
    return _refdocs_build(tmp_path, {"doc-set": data}, "--cache", str(tmp_path / "cache"), "--offline", **row)


def test_reference_docs_builder_keeps_the_subset_and_licence_only(tmp_path, monkeypatch, capsys):
    """What is not kept may be a link or have any name: a pinned archive has such names in its test snapshots."""
    entries = [*GOOD_DOC_ENTRIES, tar_link(f"{DOC_ROOT}/LINK", "LICENSE"), tar_file(f"{DOC_ROOT}/docs/sample.zip", b"PK"), *(
        tar_file(f"{DOC_ROOT}/snapshots/{name}", b"left out\n")
        for name in ("snap\N{HORIZONTAL ELLIPSIS}shot.snap", "caf\xe9.go", "c1\x85control.go", "back\\slash.go", "del\x7f.go",
                     "new\nline.go"))]
    out = tmp_path / "reference-docs.tar.gz"
    assert _refdocs_cached(tmp_path, entries) == 0
    printed = capsys.readouterr()
    assert "reference-docs: OK sets=1 files=" in printed.out and "snapshots" not in printed.out + printed.err
    with tarfile.open(out) as archive:
        members = archive.getmembers()
        assert all(m.isreg() and m.mode == 0o644 and m.mtime == 1700000000 for m in members)
        assert sorted(m.name for m in members) == [
            "reference-docs/FILES.sha256", "reference-docs/INDEX.md", "reference-docs/project/LICENSE",
            "reference-docs/project/docs/a.md", "reference-docs/sets/doc-set/LICENSE",
            "reference-docs/sets/doc-set/docs/index.md"]
        assert archive.extractfile("reference-docs/sets/doc-set/docs/index.md").read() == b"# Index\n"
        for name in ("FILES.sha256", "INDEX.md"):
            assert b"snapshots" not in archive.extractfile(f"reference-docs/{name}").read()
    # The same pins and commit give the same bytes, a day later too.
    first = out.read_bytes()
    out.unlink()
    later = time.time() + 86400
    monkeypatch.setattr(time, "time", lambda: later)
    assert _refdocs_cached(tmp_path, entries) == 0 and out.read_bytes() == first


@pytest.mark.parametrize("broken", [None, "set-1"])
def test_reference_docs_builder_downloads_several_sets_at_once(tmp_path, monkeypatch, broken):
    """The downloads are most of the packing time. Two of them must be under way together (the barrier
    ends the test otherwise), the member is the one a cache gives, and a wrong archive still refuses the pack."""
    archives = {f"set-{n}": tar_gz([tar_file(f"{DOC_ROOT}/LICENSE", b"MIT\n"), tar_file(f"{DOC_ROOT}/docs/{n}.md", b"x\n")])
                for n in range(2)}
    together = threading.Barrier(2, timeout=5)

    def download(url, target):
        together.wait()
        name = url.rpartition("/")[2]
        target.write_bytes(archives["set-0" if name == broken else name])  # a good archive, not the pinned one

    monkeypatch.setattr(reference_docs, "download", download)
    out = tmp_path / "reference-docs.tar.gz"
    assert _refdocs_build(tmp_path, archives) == (1 if broken else 0)
    assert not list((tmp_path / "work").iterdir())
    assert out.exists() is (broken is None)
    if not broken:
        downloaded = out.read_bytes()
        out.unlink()
        (tmp_path / "cache").mkdir()
        for data in archives.values():
            (tmp_path / "cache" / sha256_bytes(data)).write_bytes(data)
        assert _refdocs_build(tmp_path, archives, "--cache", str(tmp_path / "cache"), "--offline") == 0
        assert out.read_bytes() == downloaded


_UNSAFE = "absolute, escapes or is unusual"


@pytest.mark.parametrize(("entry", "needle"), [
    # A name that bootstrap.sh would refuse at the site is refused here, where the member would keep it.
    (tar_file(f"{DOC_ROOT}/docs/new\nline.md", b"x"), _UNSAFE),
    (tar_file(f"{DOC_ROOT}/docs/trailing.md\n", b"x"), _UNSAFE),  # $ in a pattern also matches before a final newline
    (tar_file(f"{DOC_ROOT}/docs/caf\xe9.md", b"x"), _UNSAFE),
    (tar_file(f"{DOC_ROOT}/docs/back\\slash.md", b"x"), _UNSAFE),
    (tar_link(f"{DOC_ROOT}/docs/link.md", "../../../etc/passwd"), "is a link or special file"),
    (tar_link(f"{DOC_ROOT}/docs/hard.md", f"{DOC_ROOT}/LICENSE", tarfile.LNKTYPE), "is a link or special file"),
    # The structure of the archive counts for every member, kept or not: src/ is not.
    (tar_file(f"{DOC_ROOT}/src/../../escape.go", b"x"), _UNSAFE),
    (tar_file(f"{DOC_ROOT}/src/./dot.go", b"x"), _UNSAFE),
    (tar_file(f"{DOC_ROOT}/src//empty.go", b"x"), _UNSAFE),
    (tar_file("/src/abs\xe9.go", b"x"), _UNSAFE),
    (tar_file(f"{DOC_ROOT}/src/main.go", b"again"), "holds a member name twice"),
    (tar_file("second-root/src/x\xe9.go", b"x"), "more than one top-level directory"),
], ids=["newline", "trailing-newline", "non-ascii", "backslash", "symlink", "hardlink", "discarded-dotdot", "discarded-dot",
        "discarded-empty", "discarded-absolute", "discarded-duplicate", "discarded-second-root"])
def test_reference_docs_builder_refuses_an_unsafe_archive(tmp_path, capsys, entry, needle):
    assert _refdocs_cached(tmp_path, [*GOOD_DOC_ENTRIES, entry]) == 1
    refused = capsys.readouterr().err
    assert "reference-docs: FAIL: set doc-set: " in refused and needle in refused
    assert not list(tmp_path.glob("reference-docs.tar.gz*"))


@pytest.mark.parametrize(("row", "needle"), [
    ({"sha256": "0" * 64}, "is not in the offline cache"),
    ({"sha256": "0" * 64 + "\n"}, "sha256 must be 64 lowercase hex digits"),  # the pin names a file of the cache
    ({"id": "doc-set\n"}, "a reference docs set id is invalid or duplicated"),  # and the id a shipped directory
    ({"license_files": ["LICENSE", "NOTICE"]}, "licence file NOTICE is missing from the archive"),
    ({"license_files": ["LICENSE", "LICEN\xc7E"]}, "license_files must be plain relative paths"),  # it always ships
    ({"license_files": []}, "a set must name its licence files"),
    ({"license": "NOASSERTION"}, "every set needs an upstream redistribution licence"),
], ids=["sha-mismatch", "pin-newline", "id-newline", "missing-licence", "licence-name", "no-licence-files",
        "unlicensed-with-files"])
def test_reference_docs_builder_refuses_a_set_it_may_not_ship(tmp_path, capsys, row, needle):
    assert _refdocs_cached(tmp_path, GOOD_DOC_ENTRIES, **row) == 1
    assert needle in capsys.readouterr().err
    assert not list(tmp_path.glob("reference-docs.tar.gz*"))


def test_repository_reference_docs_manifest_is_valid(capsys):
    manifest = REPO / "scripts/airgap/reference-docs.json"
    assert reference_docs.main(["check", "--manifest", str(manifest)]) == 0
    assert capsys.readouterr().out == "reference-docs: manifest OK sets=37\n"
    sources = " ".join(row["url"] for row in json.loads(manifest.read_text())["sets"])
    for unlicensed in ("qdrant/landing_page", "open-webui/docs", "openobserve/openobserve-docs"):
        assert unlicensed not in sources
