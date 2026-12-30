"""scripts/airgap/load.sh against a stub registry: which bundles it refuses before it pushes anything, and how it
proves what the registry serves after each push. The forms of MANIFEST.txt and SHA256SUMS are judged in
test_airgap_release_facts.py."""

import io
import json
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
from scripts.airgap import image_manifest

from tests.helpers_airgap import (
    GAP_MANIFEST_LINES,
    copy_gap_tools,
    copy_repo_files,
    gap_release_anchor,
    gap_release_key,
    installed_workspace,
    make_bin_tree,
    plant_stdlib_shadows,
    record_gap_promotion,
    release_anchor,
    release_identity,
    release_key,
    run_sh,
    sha256_bytes,
    sign_sums,
    system_path,
    write_git_identity_stub,
    write_stub,
)
from tests.helpers_image_inventory import DOCKER_MANIFEST, oci_archive, tar_bytes
from tests.helpers_task_artifact import TASK_ASSET, copy_task_tools
from tests.test_airgap_bootstrap_sh import _small_task

IMAGE_SHA = "b" * 40
REGISTRY = "reg.internal:5000"
# The bundle member of each image. Every bundle has the first five; the two of Open WebUI and the decompiler's are optional.
TAR = {
    "qdrant": "qdrant-image.tar",
    "openobserve": "openobserve-image.tar",
    "otelcol": "otelcol-image.tar",
    "ingest": f"app-ingest-{IMAGE_SHA}.tar",
    "agent": f"app-agent-{IMAGE_SHA}.tar",
    "openwebui": "openwebui-image.tar",
    "openwebui_proxy": "openwebui-proxy-image.tar",
    "decompiler": "decompiler-image.tar",
    "oauth_proxy": "oauth-proxy-image.tar",
}
ALWAYS = ("qdrant", "openobserve", "otelcol", "ingest", "agent")
# The tag that load pushes each to, which the chart renders.
TAG = {
    "qdrant": "qdrant/qdrant:v1.19.2-unprivileged",
    "openobserve": "openobserve/openobserve:v1.2.0",
    "otelcol": "otel/opentelemetry-collector-contrib:0.160.0",
    "ingest": f"rosetta-ingest:{IMAGE_SHA}",
    "agent": f"rosetta-agent:{IMAGE_SHA}",
    "openwebui": "rosetta-openwebui:v0.13.4-slim",
    "openwebui_proxy": "nginxinc/nginx-unprivileged:1.30.6-alpine",
    "decompiler": "rosetta-decompiler:src-e3b0c44298fc1c14",  # of no sources: the clone here has none
}
REF = {image: f"{REGISTRY}/{tag}" for image, tag in TAG.items()}

# A registry with one file for each tag: the manifest that the last push stored. Beside the bundle's archives,
# .skopeo-stub/pushed/<member>.raw is what a push of the member stores (nothing without that file), and an archive in
# .skopeo-stub/swap takes the member's place just before skopeo opens it. Every call is logged. With SKOPEO_FAILS every
# read ends with these words.
STUB_SKOPEO = r"""#!/bin/sh
printf '%s\n' "$*" >> "$SKOPEO_LOG"
stored() { printf '%s/registry/%s.raw' "$SKOPEO_STATE" "$(printf '%s' "${1#docker://}" | tr '/:@' '___')"; }
verb=$1
for arg in "$@"; do from=$to; to=$arg; done
case "$verb $from" in
  "inspect "*)
    [ -z "${SKOPEO_FAILS:-}" ] || { echo "$SKOPEO_FAILS" >&2; exit 1; }
    cat "$(stored "$to")" 2>/dev/null || { echo "reading manifest in ${to#docker://}: manifest unknown" >&2; exit 1; } ;;
  "copy docker://"*) cp "$(stored "$from")" "$(stored "$to")" ;;
  "copy oci-archive:"*)
    archive=${from#oci-archive:}
    member=${archive##*/}
    stub=${archive%/*}/.skopeo-stub
    mkdir -p "$SKOPEO_STATE/registry"
    if [ -f "$stub/swap/$member" ]; then
      mv "$stub/swap/$member" "$archive"
      mv "$stub/swap/$member.raw" "$stub/pushed/"
    fi
    [ ! -f "$stub/pushed/$member.raw" ] || cp "$stub/pushed/$member.raw" "$(stored "$to")" ;;
  *) echo "stub skopeo: not a call that load makes: $*" >&2; exit 1 ;;
esac
"""


def _digest(raw: bytes) -> str:
    return f"sha256:{sha256_bytes(raw)}"


def _config_of(image: str) -> str:
    return _digest(f"config-{image}".encode())


def _manifest(config: str, *layers: bytes) -> bytes:
    """An image manifest as far as load compares it: the config digest and the layers."""
    return json.dumps({"config": {"digest": config}, "layers": [{"digest": _digest(layer)} for layer in layers]}).encode()


def _write_member(path: Path, image: str) -> bytes:
    """The archive of one image, as pack.sh takes it from a registry; returns its manifest."""
    return oci_archive(path, f"config-{image}".encode(), [f"layer-{image}".encode()], manifest_type=DOCKER_MANIFEST,
                       compressed=True)


def _set_pushed(artdir: Path, image: str, raw: bytes) -> None:
    """What the registry stores when this member is pushed."""
    (artdir / ".skopeo-stub/pushed" / f"{TAR[image]}.raw").write_bytes(raw)


def _make_artifacts(artdir: Path, sha: str = IMAGE_SHA, optional: tuple[str, ...] = ()) -> None:
    """A signed bundle of this commit with these optional images."""
    pushed = artdir / ".skopeo-stub/pushed"
    pushed.mkdir(parents=True, exist_ok=True)
    task, task_lines = _small_task()  # load compares the archive with its pin and never unpacks it
    members = {**task, "repo.bundle": b"bundle\n", "sbom.json": b"{}\n"}
    for name, content in members.items():
        (artdir / name).write_bytes(content)
    names = [*members, "MANIFEST.txt"]
    manifest = f"sha: {sha}\ndate: 2026-09-05T00:00:00Z\nimage_format: oci-archive\norigin: upstream\n{task_lines}"
    for image in (*ALWAYS, *optional):
        names.append(TAR[image].replace(IMAGE_SHA, sha))
        raw = _write_member(artdir / names[-1], image)
        (pushed / f"{names[-1]}.raw").write_bytes(raw)
        manifest += f"{image}_digest: {_digest(raw)}\n{image}_config_digest: {_config_of(image)}\n"
    if "decompiler" in optional:
        manifest += f"decompiler: ghcr.io/packed/{TAG['decompiler']}\n"
    (artdir / "MANIFEST.txt").write_text(manifest)
    (artdir / "SHA256SUMS").write_text("".join(f"{'0' * 64}  {name}\n" for name in names))
    _edit_manifest_and_resign(artdir, key=release_key())


def _edit_manifest_and_resign(artdir: Path, edit=lambda text: text, key: Path | None = None) -> None:
    """Edit the MANIFEST, list every member as it is now and sign the list; a key given here signs from now on."""
    (artdir / "MANIFEST.txt").write_text(edit((artdir / "MANIFEST.txt").read_text()))
    sums = artdir / "SHA256SUMS"
    names = [line.split("  ")[1] for line in sums.read_text().splitlines()]
    sums.write_text("".join(f"{sha256_bytes((artdir / name).read_bytes())}  {name}\n" for name in names))
    if key is not None:
        shutil.copy(key, artdir / "signing.key")
        (artdir / "sneakernet-signing.pub").unlink(missing_ok=True)
    sign_sums(artdir)


@pytest.fixture
def load_tree(tmp_path):
    """The clone on the bastion, with a stub registry. A bundle goes into its dist/."""
    root = tmp_path / "clone"
    root.mkdir()
    make_bin_tree(root, ["common.sh", "load.sh"])
    copy_task_tools(root)
    (root / "scripts/tools/task-pin.txt").write_bytes(_small_task()[0]["task-pin.txt"])
    write_stub(root / "bin" / "skopeo", STUB_SKOPEO)
    write_git_identity_stub(root, IMAGE_SHA)
    return root


def _run_load(root: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """load.sh with the anchor of the key that signs every bundle here."""
    return run_sh(root / "scripts/airgap/load.sh", {
        "PATH": system_path(root / "bin"), "SKOPEO_LOG": str(root / "skopeo.log"),
        "SKOPEO_STATE": str(root / "skopeo-state"), "IMAGE_SHA": IMAGE_SHA, "INTERNAL_REGISTRY": REGISTRY,
        "SNEAKERNET_TRUSTED_PUB": str(release_anchor()), **env}, root)


def _calls(root: Path, verb: str) -> list[str]:
    return [line for line in (root / "skopeo.log").read_text().splitlines() if line.startswith(verb)]


def _stored(root: Path, ref: str) -> Path:
    """The stub registry's file for a tag."""
    return root / "skopeo-state/registry" / f"{re.sub('[/:@]', '_', ref)}.raw"


def _refused_before_any_push(root: Path, message: str, **env: str) -> subprocess.CompletedProcess[str]:
    run = _run_load(root, **env)
    assert run.returncode == 1, run.stdout + run.stderr
    assert message in run.stderr, run.stderr
    assert not (root / "skopeo.log").exists(), "load reads the archives itself: no registry call before a refusal"
    return run


# --- refused before an archive is read ---


def test_load_missing_artifacts_fails_closed(load_tree):
    _refused_before_any_push(load_tree, "packed artifacts not found")


def test_load_corrupted_checksum_fails(load_tree):
    """The archive still reads as the image that the manifest names: only its checksum shows that it has changed.
    A listed member that is not there is no less a refusal."""
    _make_artifacts(load_tree / "dist")
    away = (load_tree / "dist/sbom.json").rename(load_tree / "sbom.json")
    _refused_before_any_push(load_tree, "sbom.json: No such file")
    away.rename(load_tree / "dist/sbom.json")
    with (load_tree / "dist" / TAR["qdrant"]).open("ab") as archive:
        archive.write(bytes(512))
    (load_tree / "dist/sbom.json").write_bytes(b"")
    refused = _refused_before_any_push(load_tree, "FAIL: missing, empty or damaged: sbom.json qdrant-image.tar.")
    assert "qdrant-image.tar: FAILED" in refused.stdout
    assert "If your registry holds the image already, you may delete qdrant-image.tar instead" in refused.stderr


_LIST_REFUSED = ("FAIL: SHA256SUMS is not the checksum list this release writes (each line: 64 lowercase hex "
                 "characters, two spaces, one member name; each member once) — do not trust this bundle; nothing "
                 "was pushed\n")


def test_load_refuses_a_signed_checksum_list_the_release_reader_refuses(load_tree):
    """The list has a form that sha256sum -c takes. Without a new signature it reads as a changed list; signed, the
    form itself is refused, by a dry-run too."""
    listed = load_tree / "dist" / "SHA256SUMS"
    _make_artifacts(listed.parent)
    listed.write_text(listed.read_text().replace("  sbom.json\n", " *sbom.json\n"))
    unsigned = _refused_before_any_push(load_tree, "SHA256SUMS signature verification failed — do not trust this bundle")
    assert _LIST_REFUSED not in unsigned.stderr
    sign_sums(listed.parent)
    assert "OK" not in _refused_before_any_push(load_tree, _LIST_REFUSED).stdout, "a member was checked first"
    assert "skopeo copy" not in _refused_before_any_push(load_tree, _LIST_REFUSED, AIRGAP_DRYRUN="1").stdout


def test_load_trusted_pub_mismatch_refuses(load_tree):
    """The other release key signed it and both anchors are configured: the origin says which one counts."""
    _make_artifacts(load_tree / "dist")
    _edit_manifest_and_resign(load_tree / "dist", key=gap_release_key())
    _refused_before_any_push(load_tree, "FAIL: bundle pubkey does not match SNEAKERNET_TRUSTED_PUB, the release trust "
                             "anchor for the bundle's origin (upstream)",
                             SNEAKERNET_GAP_TRUSTED_PUB=str(gap_release_anchor()))


def test_load_manifest_sha_mismatch_fails_closed(load_tree):
    _make_artifacts(load_tree / "dist", sha="c" * 40)
    _refused_before_any_push(load_tree, f"FAIL: IMAGE_SHA={IMAGE_SHA} does not match the packed MANIFEST sha "
                             f"({'c' * 40}) — wrong SHA for this sneakernet bundle\n")


_FORMAT_REFUSED = ("FAIL: bundle image format is not oci-archive (a docker-archive bundle from an older release, or "
                   "an unknown format) — load an older approved release with that release's own bootstrap.sh and "
                   "load.sh in a separate workspace; nothing was pushed\n")
_ORIGIN_REFUSED = ("FAIL: packed MANIFEST declares its release origin more than once or with an unknown value — "
                   "exactly one line, origin: upstream or origin: gap, is accepted; use the signed bundle's "
                   "MANIFEST.txt\n")


@pytest.mark.parametrize(("packed", "message"), [
    ("image_format: docker-archive\n", _FORMAT_REFUSED),
    ("image_format: oci-archive\nimage_format: oci-archive\n", _FORMAT_REFUSED),
    ("image_format: oci-archive\nnote\n", _ORIGIN_REFUSED),
], ids=["docker-archive", "image-format-twice", "line-without-separator"])
def test_load_refuses_a_signed_manifest_the_release_reader_refuses(load_tree, packed, message):
    """A bundle of an older release, and one row for each question that load alone asks the release reader."""
    _make_artifacts(load_tree / "dist")
    _edit_manifest_and_resign(load_tree / "dist", lambda text: text.replace("image_format: oci-archive\n", packed))
    _refused_before_any_push(load_tree, message)


def test_load_signed_missing_task_member_refuses_before_push(load_tree):
    listed = load_tree / "dist" / "SHA256SUMS"
    _make_artifacts(listed.parent)
    (listed.parent / "task-LICENSE").write_text("Signed, and not the licence of the pinned tool.\n")
    _edit_manifest_and_resign(listed.parent)
    _refused_before_any_push(load_tree, "Task license checksum mismatch")
    listed.write_text("".join(line for line in listed.read_text().splitlines(True) if TASK_ASSET not in line))
    sign_sums(listed.parent)
    _refused_before_any_push(load_tree, f"Task member missing from SHA256SUMS: {TASK_ASSET}")


# --- a gap release (ADR-0009): its own anchor, and only in a declared stage ---


def _gap_bundle(root: Path) -> dict[str, str]:
    """A bundle that the gap release key signed; returns its anchor setting."""
    _make_artifacts(root / "dist")
    _edit_manifest_and_resign(root / "dist", lambda text: text.replace(
        "origin: upstream\n", "origin: gap\n" + GAP_MANIFEST_LINES), gap_release_key())
    return {"SNEAKERNET_GAP_TRUSTED_PUB": str(gap_release_anchor())}


def _passes_the_stage(root: Path, **env: str) -> str:
    """The stage lets the run go on. Another Task pin in the workspace ends it at a later check, before the archives."""
    (root / "scripts/tools/task-pin.txt").write_text("another pin\n")
    return _refused_before_any_push(root, "bundled Task pin differs from approved workspace", **env).stdout


def test_load_accepts_a_gap_release_only_with_the_gap_anchor(load_tree):
    """And only in a declared stage, here its promotion. A load does not record the promotion, so the next one is
    refused until a deploy that rolled out has recorded it."""
    anchor = _gap_bundle(load_tree)
    _refused_before_any_push(load_tree, "no release trust anchor is configured for the bundle's origin (gap)")
    identity = release_identity(load_tree / "dist")
    loaded = _run_load(load_tree, **anchor, GAP_PROMOTE_IDENTITY=identity)
    assert loaded.returncode == 0, loaded.stderr
    assert len(_calls(load_tree, "copy")) == 5
    (load_tree / "skopeo.log").unlink()
    _refused_before_any_push(load_tree, "this checkout is a gap release (origin: gap)", **anchor)
    record_gap_promotion(load_tree, identity, "mainframe-rag", REGISTRY)
    assert "(recorded at promotion in dist/gap-promotion.txt)" in _passes_the_stage(load_tree, **anchor)


def test_gap_rehearsal_load_refuses_a_changed_fixed_tag_on_the_live_registry(load_tree):
    """The bundle has another Qdrant image than the installed release under the same tag: a rehearsal pushes it to a
    registry path of its own, never to the installed one."""
    anchor = _gap_bundle(load_tree)
    copy_gap_tools(load_tree)
    write_stub(load_tree / "bin" / "kubectl", "#!/bin/sh\n[ \"$*\" = 'config current-context' ] && echo rehearsal-ctx\n")
    installed = installed_workspace(load_tree, f"NAMESPACE='rosetta-prod'\nINTERNAL_REGISTRY='{REGISTRY}'\n",
                                    f"qdrant_digest: sha256:{'0' * 64}\n")
    env = {**anchor, "INTERNAL_REGISTRY": "", "GAP_REHEARSAL_INSTALLED_WORKSPACE": str(installed),
           "GAP_REHEARSAL_KUBE_CONTEXT": "rehearsal-ctx"}
    settings = load_tree / "airgap.env"
    settings.write_text(f"NAMESPACE='rosetta-reh'\nINTERNAL_REGISTRY='{REGISTRY}'\n")
    refused = _refused_before_any_push(load_tree, "gap release rehearsal refused", **env)
    assert "fixed-tag third-party image" in refused.stderr
    settings.write_text(f"NAMESPACE='rosetta-reh'\nINTERNAL_REGISTRY='{REGISTRY}/rehearsal'\n")
    assert f"registry={REGISTRY}/rehearsal " in _passes_the_stage(load_tree, **env)


# --- an image that is in the registry already ---


def test_load_goes_on_without_an_image_file_only_when_the_registry_holds_the_signed_image(load_tree):
    """Asked before the first push. The registry's own manifest of the image counts too: the configuration is signed.
    The decompiler's image is asked for only where the site has it on."""
    dist = load_tree / "dist"
    _make_artifacts(dist, optional=("openwebui", "openwebui_proxy", "decompiler"))
    (dist / TAR["decompiler"]).unlink()
    app = (dist / TAR["agent"]).rename(load_tree / TAR["agent"])
    _refused_before_any_push(load_tree, f"{TAR['agent']}: No such file")
    app.rename(dist / TAR["agent"])

    left_out = ("qdrant", "otelcol", "openwebui_proxy")
    for image in left_out:
        (dist / TAR[image]).unlink()
    _stored(load_tree, "").parent.mkdir(parents=True)
    _stored(load_tree, REF["qdrant"]).write_bytes(_manifest(_config_of("qdrant"), b"layer, compressed again"))
    _stored(load_tree, REF["openwebui_proxy"]).write_bytes(_manifest(_config_of("an older one"), b"layer"))
    # One refusal names every file that has to travel, each with its cause.
    refused = _run_load(load_tree, DECOMPILER_ENABLED="true")
    assert refused.returncode == 1 and _calls(load_tree, "copy") == []
    assert f"    {TAR['otelcol']}: the registry has no image {REF['otelcol']}\n" in refused.stderr
    assert f"    {TAR['openwebui_proxy']}: {REF['openwebui_proxy']} is another image\n" in refused.stderr
    assert f"Put {TAR['otelcol']} {TAR['openwebui_proxy']} {TAR['decompiler']} of this release into {dist}" in refused.stderr
    assert TAR["qdrant"] not in refused.stderr and "load the bundle" not in refused.stderr

    for image in left_out[1:]:
        _stored(load_tree, REF[image]).write_bytes(_manifest(_config_of(image), b"layer"))
    (load_tree / "skopeo.log").unlink()
    run = _run_load(load_tree)
    assert run.returncode == 0, run.stderr
    assert f"Loaded 4 images into {REGISTRY} " in run.stdout and "3 more were there already" in run.stdout
    assert [call.split("docker://")[1] for call in _calls(load_tree, "copy")] == [
        REF[image] for image in TAG if image not in (*left_out, "decompiler")]
    calls = (load_tree / "skopeo.log").read_text().splitlines()
    assert calls[:3] == [f"inspect --raw docker://{REF[image]}" for image in left_out]
    assert f"{TAR['decompiler']} is not in the bundle and not needed" in run.stdout and REF["decompiler"] not in str(calls)


@pytest.mark.parametrize(("words", "asked", "says"), [
    ("pinging container registry reg: dial tcp: connection refused", 1, "the registry could not be reached"),
    ("reading manifest v1 in reg/x: authentication required", 1, "the registry did not accept the login"),
    # Quay's answer both for a repository that does not exist and for one that the login may not read.
    ("reading manifest v1 in reg/x: unauthorized: access to the requested resource is not authorized", 2,
     "skopeo's words above do not tell whether"),
], ids=["no-connection", "login", "not-told"])
def test_load_names_no_file_to_transfer_when_the_registry_did_not_say_what_it_holds(load_tree, words, asked, says):
    _make_artifacts(load_tree / "dist")
    for image in ("qdrant", "otelcol"):
        (load_tree / "dist" / TAR[image]).unlink()
    refused = _run_load(load_tree, SKOPEO_FAILS=words)
    assert refused.returncode == 1 and refused.stderr.count(words) == asked == len(_calls(load_tree, ""))
    assert says in refused.stderr and f"{TAR['qdrant']} {TAR['otelcol']}" in refused.stderr
    assert "of this release into" not in refused.stderr


# --- refused for what an archive holds ---
# List and signature hold here: only the MANIFEST's digests and the archive's own descriptors show the difference.


def test_load_refuses_consistent_archive_of_another_image(load_tree):
    """An optional member is bound like the first five."""
    dist = load_tree / "dist"
    _make_artifacts(dist, optional=("openwebui",))
    other = _digest(_write_member(dist / TAR["openwebui"], "someone-else"))
    _edit_manifest_and_resign(dist)
    _refused_before_any_push(load_tree, f"openwebui-image.tar digest {other} does not match MANIFEST openwebui_digest")


def test_load_refuses_manifest_without_config_digest_before_any_push(load_tree):
    _make_artifacts(load_tree / "dist")
    _edit_manifest_and_resign(load_tree / "dist", lambda text: text.replace("qdrant_config_digest: ", "note: "))
    _refused_before_any_push(load_tree, "MANIFEST.txt has no qdrant_config_digest entry")


def test_load_refuses_manifest_config_digest_that_is_not_the_archives(load_tree):
    _make_artifacts(load_tree / "dist")
    _edit_manifest_and_resign(load_tree / "dist", lambda text: text.replace(_config_of("qdrant"), _config_of("other")))
    _refused_before_any_push(load_tree, "image config does not match MANIFEST qdrant_config_digest")


def test_load_refuses_tampered_oci_blob_before_any_push(load_tree):
    _make_artifacts(load_tree / "dist")
    _flip(load_tree / "dist" / TAR["qdrant"], "layer")
    _edit_manifest_and_resign(load_tree / "dist")
    _refused_before_any_push(load_tree, "qdrant-image.tar: an image blob is missing or does not match its digest")


def _open(path: Path) -> tuple[dict[str, bytes | None], dict, dict]:
    """The members of an image archive, its index and its manifest."""
    with tarfile.open(path) as archive:
        members = {item.name: archive.extractfile(item).read() if item.isfile() else None for item in archive}
    index = json.loads(members["index.json"])
    return members, index, json.loads(members[_blob(index["manifests"][0])])


def _blob(descriptor: dict) -> str:
    return f"blobs/sha256/{descriptor['digest'][7:]}"


def _flip(path: Path, part: str) -> None:
    """Change one byte of a blob; its size stays."""
    members, index, manifest = _open(path)
    name = _blob({"manifest": index["manifests"][0], "config": manifest["config"], "layer": manifest["layers"][0]}[part])
    members[name] = bytes([members[name][0] ^ 1]) + members[name][1:]
    path.write_bytes(tar_bytes(members))


def _read_archive(path: Path) -> int:
    """The verdict that load and pack ask for: 0, 4 (not one image) or 6 (a blob is not what its descriptor says)."""
    out = path.with_suffix(".manifest")
    verdict = image_manifest.main(["archive", str(path), str(out)])
    assert out.exists() is (verdict == 0)
    return verdict


@pytest.mark.parametrize("part", ["layer", "config", "manifest"])
def test_the_archive_reader_checks_every_blob_against_its_descriptor(tmp_path, part):
    _write_member(tmp_path / "image.tar", "otelcol")
    _flip(tmp_path / "image.tar", part)
    assert _read_archive(tmp_path / "image.tar") == 6


_OCI = "application/vnd.oci.image"


@pytest.mark.parametrize("edit", [
    lambda entry, manifest: entry.update(mediaType=f"{_OCI}.manifest.v1+json"),
    lambda entry, manifest: manifest.update(mediaType=f"{_OCI}.manifest.v1+json"),
    lambda entry, manifest: manifest["config"].update(mediaType=f"{_OCI}.config.v1+json"),
    lambda entry, manifest: manifest["layers"][0].update(mediaType=f"{_OCI}.layer.v1.tar+zstd"),
    lambda entry, manifest: manifest["layers"][0].update(mediaType=f"{_OCI}.layer.v1.tar+gzip"),
], ids=["index entry", "manifest", "config", "layer of a type no image has here", "layer"])
def test_the_archive_reader_wants_every_media_type_of_one_family(tmp_path, edit):
    """One part of a Docker image says that it is an OCI one. The digests hold: the index names the edited manifest."""
    path = tmp_path / "image.tar"
    _write_member(path, "otelcol")
    members, index, manifest = _open(path)
    entry = index["manifests"][0]
    edit(entry, manifest)
    raw = json.dumps(manifest).encode()
    entry.update(digest=_digest(raw), size=len(raw))
    path.write_bytes(tar_bytes({**members, _blob(entry): raw, "index.json": json.dumps(index).encode()}))
    assert _read_archive(path) == 4


@pytest.mark.parametrize(("name", "kind"), [
    (None, tarfile.REGTYPE), ("link", tarfile.SYMTYPE), ("link", tarfile.LNKTYPE),
], ids=["shadowed blob", "symlink member", "hardlink member"])
def test_the_archive_reader_wants_plain_members_with_one_name_each(tmp_path, name, kind):
    """Another reader could take the second copy of a blob, or follow the link, and see other bytes."""
    path = tmp_path / "image.tar"
    _write_member(path, "otelcol")
    assert _read_archive(path) == 0
    path.with_suffix(".manifest").unlink()
    added = tarfile.TarInfo(name or _blob(_open(path)[2]["config"]))
    added.type, added.linkname = kind, "index.json"
    with tarfile.open(path, "a") as archive:
        archive.addfile(added)
    assert _read_archive(path) == 4


def test_the_same_image_packed_again_is_the_same_file(tmp_path):
    """A site keeps the file of an earlier bundle: other times, another order and another index name nothing new."""
    first, second = tmp_path / "first.tar", tmp_path / "second.tar"
    raw = _write_member(first, "qdrant")
    members, index, _ = _open(first)
    index["annotations"] = {"packed": "again"}
    members["index.json"] = json.dumps(index).encode()
    with tarfile.open(second, "w") as archive:
        for name, data in reversed(members.items()):
            item = tarfile.TarInfo(name)
            item.mtime, item.uname, item.type = 1_700_000_000, "packer", tarfile.DIRTYPE if data is None else tarfile.REGTYPE
            item.size = len(data or b"")
            archive.addfile(item, io.BytesIO(data or b""))
    assert first.read_bytes() != second.read_bytes()
    for path in (first, second):
        assert image_manifest.main(["repack", str(path), str(tmp_path / "manifest")]) == 0
        assert (tmp_path / "manifest").read_bytes() == raw
    assert first.read_bytes() == second.read_bytes()
    with tarfile.open(first) as archive:
        written = [(item.name, item.isdir(), item.mode) for item in archive][:2]
    # A directory that the archive does not name, skopeo makes and gives to root, which only root can do.
    assert written == [("blobs", True, 0o755), ("blobs/sha256", True, 0o755)]


# --- skopeo's own directory has to hold the largest archive ---


def _free_kilobytes(root: Path, free: int) -> None:
    write_stub(root / "bin" / "df", f"#!/bin/sh\necho 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
               f"echo 'stub 9999999999 9999999999 {free} 99% /'\n")


_NO_ROOM = ("skopeo temporary directory from SKOPEO_ARGS --tmpdir (default /var/tmp) is missing, not writable, or has "
            "less than 0.3 GB (or the largest image member) free")


@pytest.mark.parametrize("free", [None, 100], ids=["missing-dir", "no-space"])
def test_load_refuses_a_skopeo_tmpdir_before_any_push(load_tree, free):
    _make_artifacts(load_tree / "dist")
    if free is not None:
        (load_tree / "work-tmp").mkdir()
        _free_kilobytes(load_tree, free)
    _refused_before_any_push(load_tree, _NO_ROOM, SKOPEO_ARGS=f"--tmpdir {load_tree}/work-tmp")


def test_load_counts_optional_openwebui_member_in_skopeo_tmpdir_space(load_tree):
    """Open WebUI can be the largest member. Only its reported size is large here."""
    _make_artifacts(load_tree / "dist", optional=("openwebui",))
    _free_kilobytes(load_tree, 400000)
    write_stub(load_tree / "bin" / "wc", '#!/bin/sh\ncase "$(readlink /proc/self/fd/0)" in\n'
               '  *openwebui-image.tar) echo 999999999 ;;\n  *) exec /usr/bin/wc "$@" ;;\nesac\n')
    _refused_before_any_push(load_tree, _NO_ROOM, SKOPEO_ARGS=f"--tmpdir={load_tree}")


# --- after each push: what the registry serves ---


def test_load_refuses_unreadable_registry_after_push(load_tree):
    """skopeo says that the push worked, and the registry holds nothing."""
    _make_artifacts(load_tree / "dist")
    (load_tree / "dist/.skopeo-stub/pushed" / f"{TAR['qdrant']}.raw").unlink()
    run = _run_load(load_tree)
    assert run.returncode == 1 and f"cannot read back registry image {REF['qdrant']}" in run.stderr
    assert "Loaded" not in run.stdout


def test_load_refuses_registry_manifest_list_for_tag(load_tree):
    _make_artifacts(load_tree / "dist")
    _set_pushed(load_tree / "dist", "qdrant", b'{"schemaVersion": 2, "manifests": []}')
    run = _run_load(load_tree)
    assert run.returncode == 1 and f"registry image {REF['qdrant']} is not a single-image manifest" in run.stderr
    assert "Loaded" not in run.stdout


def test_load_preserves_layer_count_requirement(tmp_path, capsys):
    """Other layer digests under the same config are the same image, compressed again; another number is not."""
    packed, served = tmp_path / "packed", tmp_path / "served"
    packed.write_bytes(_manifest("sha256:" + "a" * 64, b"layer"))
    for layers, verdict in (((b"layer, compressed again",), 0), ((b"layer", b"another"), 5)):
        served.write_bytes(_manifest("sha256:" + "a" * 64, *layers))
        assert image_manifest.main(["load", str(packed), str(served), _digest(packed.read_bytes())]) == verdict
    assert capsys.readouterr().out == _digest(_manifest("sha256:" + "a" * 64, b"layer, compressed again")) + "\n"


def test_load_refuse_then_fix_next_run_passes(load_tree):
    """An archive swapped between its check and its push: the registry's image is compared with the manifest that was
    checked, not with the file. The bundle, unpacked again beside the clone, then loads. Two archives stay where they
    are: the retired console sidecar (ADR-0018), and one that the signed list does not name."""
    bundle = load_tree.parent
    _make_artifacts(bundle, optional=("oauth_proxy",))
    swap = bundle / ".skopeo-stub/swap"
    swap.mkdir()
    (swap / f"{TAR['qdrant']}.raw").write_bytes(_write_member(swap / TAR["qdrant"], "someone-else"))
    refused = _run_load(load_tree)
    assert refused.returncode == 1 and "Loaded" not in refused.stdout
    assert f"registry image {REF['qdrant']} is not the packed image" in refused.stderr
    assert image_manifest.image_config(_stored(load_tree, REF["qdrant"]).read_bytes())[0] == _config_of("someone-else")

    _make_artifacts(bundle, optional=("oauth_proxy",))
    entries = {line.split(": ")[0] for line in (bundle / "MANIFEST.txt").read_text().splitlines()}
    assert {"oauth_proxy_digest", "oauth_proxy_config_digest"} <= entries  # as in a bundle with the console
    unlisted = bundle / TAR["openwebui"]
    unlisted.write_bytes(b"of the bundle before this one")
    # A registry may write the manifest anew. It is the same image, and the digest to pin is the registry's.
    _set_pushed(bundle, "agent", _manifest(_config_of("agent"), b"layer, compressed again"))
    (load_tree / "skopeo.log").unlink()
    run = _run_load(load_tree)
    assert run.returncode == 0, run.stderr
    assert f"Loaded 5 images into {REGISTRY}" in run.stdout
    assert sorted(_calls(load_tree, "copy")) == sorted(
        f"copy oci-archive:{load_tree}/../{TAR[image]} docker://{REF[image]}" for image in ALWAYS)
    assert len(_calls(load_tree, "inspect")) == 5
    for image in ALWAYS:
        served = _stored(load_tree, REF[image]).read_bytes()
        assert image_manifest.image_config(served)[0] == _config_of(image)
        assert f"verified {REF[image]}@{_digest(served)}\n" in run.stdout
    assert unlisted.read_bytes() == b"of the bundle before this one"


def test_load_verifies_optional_signed_member_like_the_others(load_tree):
    """Open WebUI and its proxy (ADR-0007) and the decompiler, on or off, from a bundle directory given by name, into a path of the registry, with a
    site's skopeo options: both calls reach the registry in the same way, and what only a copy understands goes to the
    copy alone."""
    bundle, registry = load_tree / "bundle", f"{REGISTRY}/team"
    _make_artifacts(bundle, optional=("openwebui", "openwebui_proxy", "decompiler"))
    (load_tree / "dist").mkdir()  # what lies here from an older bundle is not looked at
    (load_tree / "dist/SHA256SUMS").touch()
    options = f"--dest-cert-dir /certs --authfile /a.json --format v2s2 --src-tls-verify=false --tmpdir {load_tree}"
    run = _run_load(load_tree, AIRGAP_BUNDLE_DIR=str(bundle), INTERNAL_REGISTRY=registry, INSECURE_REGISTRY="true",
                    SKOPEO_ARGS=options)
    assert run.returncode == 0, run.stderr
    assert f"Loaded 8 images into {registry} " in run.stdout
    assert sorted(_calls(load_tree, "copy")) == sorted(
        f"copy {options} --dest-tls-verify=false oci-archive:{bundle}/{TAR[image]} docker://{registry}/{tag}"
        for image, tag in TAG.items())
    assert sorted(_calls(load_tree, "inspect")) == sorted(
        f"inspect --raw --cert-dir /certs --authfile /a.json --tls-verify=false docker://{registry}/{tag}"
        for tag in TAG.values())
    for ref in (f"{registry}/{tag}" for tag in TAG.values()):
        assert f"verified {ref}@{_digest(_stored(load_tree, ref).read_bytes())}\n" in run.stdout


def test_load_runs_no_stdlib_shadow_next_to_the_verifier(load_tree):
    """image_manifest.py decides which digests are accepted. A module of the standard library's name beside it, as
    source or as bytecode, must not run in it: every python3 on the bastion starts isolated."""
    _make_artifacts(load_tree / "dist")
    marker = load_tree.parent / "ran.log"
    python = shutil.which("python3", path=system_path())
    plant_stdlib_shadows(load_tree, {"scripts/airgap": ("argparse", "hashlib")}, marker, "py", python)
    plant_stdlib_shadows(load_tree, {"scripts/airgap": ("json", "tarfile")}, marker, "pyc", python)
    run = _run_load(load_tree)
    assert run.returncode == 0, run.stderr
    assert not marker.exists(), marker.read_text()
    # Both plants are live: without -I the same script loads them.
    subprocess.run([python, "scripts/airgap/image_manifest.py", "config"], cwd=load_tree, input=b"{}",
                   capture_output=True, check=False)
    assert "/hashlib.py\n" in marker.read_text() and "/tarfile.pyc\n" in marker.read_text()


def test_load_dryrun_is_hermetic_and_not_release_verified(load_tree):
    """Before a bundle is there it names the five images, and an optional one's where an archive of it is."""
    plain = _run_load(load_tree, AIRGAP_DRYRUN="1")
    assert plain.returncode == 0, plain.stderr
    assert f"Loaded 5 images into {REGISTRY} (dry-run)" in plain.stdout
    assert "registry image identity not release-verified" in plain.stdout
    (load_tree / "dist").mkdir()
    for image in ("openwebui", "decompiler"):
        (load_tree / "dist" / TAR[image]).touch()
    named = _run_load(load_tree, AIRGAP_DRYRUN="1")
    assert "Loaded 7 images" in named.stdout
    for image in ("openwebui", "decompiler"):
        assert f"oci-archive:{load_tree}/dist/{TAR[image]} docker://{REF[image]}\n" in named.stdout
    assert not (load_tree / "skopeo.log").exists()


def test_the_ci_service_images_reach_the_ci_path_and_the_settings_name_their_digests(load_tree):
    """ci_service_images.sh, in the workspace and registry that load.sh leaves."""
    copy_repo_files(load_tree, "scripts/airgap/ci_service_images.sh", "images.txt", ".gitlab-ci.yml")
    _make_artifacts(load_tree / "dist")
    digests = {}
    _stored(load_tree, "").parent.mkdir(parents=True)
    for image in ("qdrant", "openobserve"):
        raw = (load_tree / "dist/.skopeo-stub/pushed" / f"{TAR[image]}.raw").read_bytes()
        _stored(load_tree, REF[image]).write_bytes(raw)
        digests[image] = _digest(raw)
    log = load_tree / "skopeo.log"
    env = {"PATH": system_path(load_tree / "bin"), "SKOPEO_LOG": str(log), "SKOPEO_STATE": str(load_tree / "skopeo-state"),
           "INTERNAL_REGISTRY": REGISTRY, "SKOPEO_ARGS": "--dest-authfile /run/auth.json --tmpdir /work/tmp"}

    def run(ci_path):
        log.unlink(missing_ok=True)
        done = subprocess.run(["sh", "scripts/airgap/ci_service_images.sh", ci_path], cwd=load_tree, env=env,
                              capture_output=True, text=True, check=False)
        return done, _calls(load_tree, "copy")

    # Another path: both images are copied, with the push login for both ends, and named by the digest found there.
    done, copies = run("quay.internal/ci-tools")
    assert done.returncode == 0, done.stderr
    assert copies == [
        f"copy --src-authfile /run/auth.json --dest-authfile /run/auth.json docker://{REGISTRY}/{image} "
        f"docker://quay.internal/ci-tools/{image}"
        for image in ("qdrant/qdrant:v1.19.2-unprivileged", "openobserve/openobserve:v1.2.0")]
    assert done.stdout.splitlines()[-2:] == [
        f"  CI_QDRANT_IMAGE=quay.internal/ci-tools/qdrant/qdrant@{digests['qdrant']}",
        f"  CI_OPENOBSERVE_IMAGE=quay.internal/ci-tools/openobserve/openobserve@{digests['openobserve']}"]
    # The path load.sh filled: nothing to copy, and nothing to set for an image the pipeline names already.
    pipeline = load_tree / ".gitlab-ci.yml"
    pipeline.write_text(re.sub(r'(?m)^(  CI_QDRANT_IMAGE: ".*@)sha256:[0-9a-f]{64}"$',
                               lambda m: f'{m[1]}{digests["qdrant"]}"', pipeline.read_text()))
    done, copies = run(REGISTRY)
    assert done.returncode == 0 and copies == [], done.stderr
    assert "CI_QDRANT_IMAGE: leave it unset" in done.stdout
    assert f"CI_OPENOBSERVE_IMAGE={REGISTRY}/openobserve/openobserve@{digests['openobserve']}" in done.stdout
    # The CI registry says that it took the image, and has nothing.
    kept = _stored(load_tree, REF["qdrant"].replace(REGISTRY, "quay.internal/ci-tools"))
    kept.unlink()
    kept.symlink_to("/dev/null")
    done, copies = run("quay.internal/ci-tools")
    assert done.returncode != 0 and len(copies) == 1 and "CI_QDRANT_IMAGE" not in done.stdout
    # An image that is not the bundle's is neither copied nor named.
    _stored(load_tree, REF["qdrant"]).write_bytes(_manifest(_config_of("other"), b"layer"))
    done, copies = run("quay.internal/ci-tools")
    assert done.returncode != 0 and copies == [] and "CI_QDRANT_IMAGE" not in done.stdout
    assert "is not the packed image" in done.stderr
