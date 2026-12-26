"""The signed dev kit (ADR-0009 §8): pack.sh, install.sh, link-tools.sh, and kit image layout."""

import ast
import functools
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from scripts import devkit_key
from scripts import license_inventory as li
from scripts.devkit import issue_snapshot

from tests import helpers_devkit_commands as kitcmd
from tests.helpers_airgap import (
    REPO,
    copy_chart,
    copy_license_inputs,
    make_bin_tree,
    plant_stdlib_shadows,
    symlink_tools,
    write_stub,
)
from tests.helpers_devkit_kit import INSTALLER, _git, session
from tests.helpers_image_inventory import tar_bytes
from tests.helpers_posix_shells import posix_shells
from tests.helpers_task_artifact import TASK_ASSET

TOOLS = ("sh", "dirname", "basename", "awk", "sed", "git", "tar", "gzip", "sha256sum", "date", "cat",
         "chmod", "cp", "mkdir", "rm", "mv", "grep", "tr", "cut", "head", "ls", "openssl", "python3",
         "mktemp", "uname", "cmp", "find", "sort", "uniq", "du", "wc", "env")
ORAS_EXE = b"MZ fake oras.exe for the kit tests\n"
ORAS_LINUX = b"\x7fELF fake linux oras for the kit tests\n"
ORAS_LICENSE = b"Apache License 2.0 (test copy)\n"
TASK_LICENSE = b"MIT License (task test copy)\n"
HERDR_LICENSE = b"Apache License 2.0 (herdr test copy)\r\n"
# The Windows herdr pins: (pin, archive ending, archive prefix, kit directory, override variable).
HERDR_WINDOWS = (("herdr-core-windows-pin.txt", ".zip", "", "herdr-core-windows", "DEVKIT_HERDR_CORE_WINDOWS_ARCHIVE"),
                 ("herdr-app-windows-pin.txt", ".tar.gz", "herdr-app/", "herdr-app-windows",
                  "DEVKIT_HERDR_APP_WINDOWS_ARCHIVE"))
# The agents VM scripts the kit carries (agents-vm/), as tracked in the repository.
AGENTS_VM_SOURCES = ("scripts/devkit/agents_vm.py", "scripts/devkit/agents-vm.env.example",
                     "scripts/devkit/_agents_vm/__init__.py", "scripts/devkit/_agents_vm/config.py",
                     "scripts/devkit/_agents_vm/containers.py", "scripts/devkit/_agents_vm/fence.py")
ISSUES = {
    1118: {"title": "Tracker", "body": "the plan", "comments": [f"decision {n}" for n in range(3)]},
    588: {"title": "Parking lot", "body": "findings", "comments": []},
}
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"

# Stub registry: `skopeo copy oci:DIR docker://REPO:TAG` stores DIR's manifest bytes under the tag and
# the digest; `skopeo inspect --raw docker://REF` serves them. Knobs reproduce registries that convert
# images or move tags. The log holds a line per call, each argument behind a unit separator.
STUB_SKOPEO = r'''#!/bin/sh
set -eu
{ printf '\037%s' "$@"; echo; } >> "$SKOPEO_LOG"
for arg; do from=${to:-}; to=$arg; done
stored() {
    ref=${1#docker://}
    case "$ref" in *@*) path=${ref%%@*}/${ref#*@} ;; *) path=${ref%:*}/${ref##*:} ;; esac
    path=$STUB_REGISTRY/$path
}
case "$1 $from" in
    copy\ docker://*) cp -R "$DEVKIT_TEST_LAYOUT" "${to#oci:}" ;;
    copy\ *)
        [ -z "${STUB_COPY_FAIL:-}" ] || exit 1
        layout=${from#oci:}
        digest=$(sed 's/.*"digest": "\(sha256:[0-9a-f]*\)".*/\1/' "$layout/index.json")
        for ref in "$to" "${to%:*}@$digest"; do
            stored "$ref"
            mkdir -p "${path%/*}"
            cp "$layout/blobs/sha256/${digest#sha256:}" "$path"
        done ;;
    inspect\ *)
        stored "$to"
        [ -f "$path" ] || exit 1
        case "$to" in *@*) changed=${STUB_CONVERT:-} ;; *) changed=${STUB_TAG_MOVED:-} ;; esac
        sed "s/\"schemaVersion\":2/\"schemaVersion\":${changed:+ }2/" "$path" ;;
    *) exit 2 ;;
esac
'''

STUB_OC = r'''#!/bin/sh
printf '%s\n' "$*" >> "$OC_LOG"
printf '%s\n' "$STUB_POD_IMAGE_ID"
'''


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fenced_after(marker: str, path: Path) -> str:
    """The ```powershell block that follows a marker line, as its exact text."""
    lines = path.read_text(encoding="utf-8").split("\n")
    start = lines.index(marker)
    assert lines[start + 1] == "```powershell"
    end = lines.index("```", start + 2)
    return "".join(line + "\n" for line in lines[start + 2:end])


def oci_layout(directory: Path, marker: bytes) -> str:
    """Write a real one-image OCI layout directory; return its manifest digest."""
    blobs = directory / "blobs" / "sha256"
    blobs.mkdir(parents=True)

    def put(data: bytes, media_type: str) -> dict:
        digest = hashlib.sha256(data).hexdigest()
        (blobs / digest).write_bytes(data)
        return {"mediaType": media_type, "digest": f"sha256:{digest}", "size": len(data)}

    layer = tar_bytes({"opt/devkit/marker": marker})
    config = json.dumps({"os": "linux", "architecture": "amd64", "rootfs": {
        "type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer).hexdigest()]}}).encode()
    manifest = json.dumps({"schemaVersion": 2, "mediaType": OCI_MANIFEST,
                           "config": put(config, "application/vnd.oci.image.config.v1+json"),
                           "layers": [put(layer, "application/vnd.oci.image.layer.v1.tar")]},
                          separators=(",", ":")).encode()
    entry = put(manifest, OCI_MANIFEST)
    (directory / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [entry]}))
    (directory / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    return entry["digest"]


class _GitHub(BaseHTTPRequestHandler):
    issues: dict = ISSUES

    def do_GET(self):
        path, _, query = self.path.partition("?")
        parts = path.strip("/").split("/")
        body: object
        if len(parts) == 5 and parts[3] == "issues":
            number = int(parts[4])
            issue = self.issues[number]
            body = {"number": number, "title": issue["title"], "body": issue["body"], "state": "open",
                    "labels": [{"name": "tracker"}], "user": {"login": "maintainer"},
                    "html_url": f"https://github.com/acme/kit/issues/{number}"}
        else:
            page = int(dict(item.split("=") for item in query.split("&"))["page"])
            comments = self.issues[int(parts[4])]["comments"]
            body = [] if page > 1 else [{"id": index, "body": text, "user": {"login": "maintainer"}}
                                        for index, text in enumerate(comments)]
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def github():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GitHub)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def installed_name(member: str) -> str:
    """Where the runbook installs an agents-vm/ kit member, relative to scripts/devkit/ (a kit
    member name cannot start with "_": the package travels as package/, __init__.py as init.py)."""
    if member == "package/init.py":
        return "_agents_vm/__init__.py"
    return member.replace("package/", "_agents_vm/", 1)


def pin_members(text: str) -> dict[str, str]:
    """A Windows herdr pin's member lines, as {kit-relative name: sha256}."""
    return {line.split()[2]: line.split()[1] for line in text.splitlines() if line.startswith("member: ")}


def herdr_files(pin: str) -> dict[str, bytes]:
    """The fixture's fake bytes for each member the real pin names (the licence is a real-looking text)."""
    return {name: HERDR_LICENSE if name == "LICENSE" else f"fake {pin} {name}\n".encode()
            for name in pin_members((REPO / "scripts/tools" / pin).read_text())}


def write_archive(path: Path, files: dict[str, bytes], prefix: str = "") -> None:
    if path.suffix == ".zip":
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in files.items():
                archive.writestr(prefix + name, data)
    else:
        with tarfile.open(path, "w:gz") as archive:
            for name, data in files.items():
                info = tarfile.TarInfo(prefix + name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))


def _pinned_archive(tree: Path, pin: str, name: str, files: dict[str, bytes], binary: str, prefix: str = "") -> Path:
    """Write a fake archive, and the tree's copy of the real pin with the digests of the fake (the
    archive's, the binary's, the licence's and every member's)."""
    archive = tree / name
    write_archive(archive, files, prefix)
    digests = {"sha256": archive.read_bytes(), "binary-sha256": files[binary], "license-sha256": files["LICENSE"]}
    lines = []
    for line in (REPO / "scripts/tools" / pin).read_text().splitlines():
        field, _, value = line.partition(": ")
        if field == "member":
            member = value.split()[1]
            line = f"member: {_sha(files[member])} {member}"
        elif field in digests:
            line = f"{field}: {_sha(digests[field])}"
        lines.append(line)
    (tree / "scripts/tools" / pin).write_text("\n".join(lines) + "\n")
    return archive


def _write_archives(tree: Path) -> dict[str, Path]:
    """Every pinned archive the pack reads, as a small fake, by its override variable."""
    env = {
        "DEVKIT_ORAS_ARCHIVE": _pinned_archive(tree, "oras-windows-pin.txt", "oras_1.3.4_windows_amd64.zip",
                                               {"oras.exe": ORAS_EXE, "LICENSE": ORAS_LICENSE}, "oras.exe"),
        "DEVKIT_ORAS_LINUX_ARCHIVE": _pinned_archive(tree, "oras-pin.txt", "oras_1.3.4_linux_amd64.tar.gz",
                                                     {"oras": ORAS_LINUX, "LICENSE": ORAS_LICENSE}, "oras"),
        "DEVKIT_TASK_ARCHIVE": _pinned_archive(tree, "task-pin.txt", TASK_ASSET,
                                               {"task": b"fake task\n", "LICENSE": TASK_LICENSE}, "task"),
    }
    for pin, ending, prefix, _, variable in HERDR_WINDOWS:
        binary = li.read_pin(REPO, pin)["binary"]
        env[variable] = _pinned_archive(tree, pin, pin + ending, herdr_files(pin), binary, prefix)
    return env


def _inventory(tree: Path) -> dict:
    return json.loads((tree / "licenses/inventory.json").read_text())


def _write_inventory(tree: Path, inventory: dict, *, approve: bool = True) -> None:
    """Record the tree's inventory; with ``approve`` the kit approval names its current
    digest (a test stand-in for the owner's record, never the repository's)."""
    if approve:
        inventory["devkit"]["approval"] = {"approval_ref": "test-owner-record",
                                           "approved_digest": li.kit_scope_digest(inventory)}
    (tree / "licenses/inventory.json").write_text(json.dumps(inventory, indent=2, sort_keys=True) + "\n")


def _resolve_kit_inventory(tree: Path) -> None:
    """The fixture's owner: rebind the tool records to the fake pins, resolve every
    open kit decision and approve the result, so a pack can pass the licence gate."""
    inventory = _inventory(tree)
    for entry in inventory["devkit"]["components"]:
        if entry["kind"] == "tool":
            pin = li.read_pin(tree, entry["bind"]["pin"].removeprefix("scripts/tools/"))
            entry["bind"].update({k: pin[k] for k in li.KIT_TOOL_FIELDS if k in pin})
        if entry["status"] == "pending-owner-decision":
            entry.update(status="approved", approval_ref="test-owner-record")
    # The release scope records the Task pin too.
    task = next(entry["bind"] for entry in inventory["components"] if entry["id"] == "tool:task")
    task["files"][0]["sha256"] = _sha((tree / "scripts/tools/task-pin.txt").read_bytes())
    task["pin_license_sha256"] = task["bundle_member"]["sha256"] = _sha(TASK_LICENSE)
    _write_inventory(tree, inventory)


def _commit_inventory(ctx, inventory: dict, *, approve: bool = True) -> None:
    _write_inventory(ctx["tree"], inventory, approve=approve)
    _git(ctx["tree"], "commit", "-q", "-am", "inventory")


def _set_pin(tree: Path, digest: str, key: str | None = None) -> None:
    (tree / "scripts/tools/devkit-pin.txt").write_text(f"key: {key or devkit_key.key(tree)}\ndigest: {digest}\n")


@functools.cache
def _key_pair(_name: str) -> tuple[bytes, bytes]:
    """The private and the public PEM of a test key, made once per process."""
    key = subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"],
                         check=True, capture_output=True).stdout
    return key, subprocess.run(["openssl", "pkey", "-pubout"], input=key, check=True, capture_output=True).stdout


def _host(tmp: Path, root: Path) -> dict[str, str]:
    """The release key pair in `tmp`, and an environment whose PATH is root/bin: the real tools, the stubs."""
    (root / "bin").mkdir(exist_ok=True)
    symlink_tools(root, TOOLS)
    write_stub(root / "bin/skopeo", STUB_SKOPEO)
    write_stub(root / "bin/oc", STUB_OC)
    for name, pem in zip(("signing.key", "release-signing.pub"), _key_pair("release"), strict=True):
        (tmp / name).write_bytes(pem)
    return {"PATH": str(root / "bin"), "HOME": str(tmp), "SKOPEO_LOG": str(tmp / "skopeo.log"),
            "OC_LOG": str(tmp / "oc.log"), "STUB_REGISTRY": str(tmp / "registry"),
            "SNEAKERNET_SIGNING_KEY": str(tmp / "signing.key")}


@pytest.fixture
def pack_tree(tmp_path, github):
    tree = tmp_path / "repo"
    tree.mkdir()
    make_bin_tree(tree, ["common.sh", "image_manifest.py"])
    (tree / "scripts/devkit").mkdir()
    for name in ("pack.sh", "install.sh", "issue_snapshot.py", "snapshot-issues.txt"):
        shutil.copy(REPO / "scripts/devkit" / name, tree / "scripts/devkit" / name)
    for relative in ("scripts/devkit_key.py", "scripts/dependency_lock.py", "requirements.lock.txt",
                     "requirements.dev.lock.txt", "images.txt", "deploy/workspace/bastion.template.yaml",
                     "docs/runbooks/devkit-windows.md", "docs/adr/0009-gap-fork.md",
                     "scripts/tools/helm-pin.txt", "scripts/tools/oc-pin.txt", "scripts/tools/install-task.sh",
                     "scripts/tools/task-artifact.sh", "scripts/tools/install-helm.sh",
                     "docs/runbooks/agents-vm-windows.md", *AGENTS_VM_SOURCES):
        (tree / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / relative, tree / relative)
    shutil.copytree(REPO / "locks", tree / "locks")
    shutil.copytree(REPO / "images", tree / "images")
    copy_license_inputs(tree)
    copy_chart(tree)
    archives = _write_archives(tree)
    _resolve_kit_inventory(tree)
    layout = tmp_path / "registry-layout"
    digest = oci_layout(layout, b"pinned")
    _set_pin(tree, digest)
    _git(tree, "init", "-q", "-b", "main")
    with (tree / ".git/config").open("a") as config:
        config.write('[user]\n\tname = Test\n\temail = test@example.com\n'
                     '[remote "origin"]\n\turl = https://github.com/acme/kit.git\n')
    _git(tree, "add", ".")
    _git(tree, "commit", "-q", "-m", "init")
    env = {**_host(tmp_path, tree), "DEVKIT_TEST_LAYOUT": str(layout), "DEVKIT_GITHUB_API": github,
           **{name: str(path) for name, path in archives.items()}}
    return {"tree": tree, "env": env, "digest": digest, "pub": tmp_path / "release-signing.pub", "tmp": tmp_path}


@pytest.fixture
def signed(tmp_path):
    """(ctx, kit): a signed kit as install.sh reads one, copied as plain bytes without modes. That it
    reads what pack.sh writes is shown on a packed kit, below."""
    kit = tmp_path / f"mfr-devkit-{'c' * 64}"
    digest = oci_layout(kit / "image", b"pinned")
    config = json.loads((kit / "image/blobs/sha256" / digest[7:]).read_bytes())["config"]["digest"]
    for source in ("scripts/devkit/install.sh", "scripts/airgap/image_manifest.py"):
        shutil.copyfile(REPO / source, kit / Path(source).name)
    (kit / "oras.exe").write_bytes(ORAS_EXE)
    (kit / "oras").write_bytes(ORAS_LINUX)
    (kit / "MANIFEST.txt").write_text(
        f"kit: {kit.name}\nkey: {'c' * 64}\nimage_digest: {digest}\nimage_config_digest: {config}\n"
        f"image_format: oci-layout\noras_sha256: {_sha(ORAS_EXE)}\noras_linux_sha256: {_sha(ORAS_LINUX)}\n"
        "license_gate: enforced\nsigned: ephemeral\n")
    ctx = {"env": _host(tmp_path, tmp_path), "digest": digest, "pub": tmp_path / "release-signing.pub", "tmp": tmp_path}
    shutil.copyfile(ctx["pub"], kit / "sneakernet-signing.pub")
    names = sorted(p.relative_to(kit).as_posix() for p in kit.rglob("*") if p.is_file())
    (kit / "SHA256SUMS").write_text("".join(f"{_sha((kit / name).read_bytes())}  {name}\n" for name in names))
    (kit / "SHA256SUMS.sha256").write_text(f"{_sha((kit / 'SHA256SUMS').read_bytes())}  SHA256SUMS\n")
    _sign(kit, "release")
    return ctx, kit


def _sign(kit: Path, name: str) -> None:
    (kit.parent / f"{name}.key").write_bytes(_key_pair(name)[0])
    subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(kit.parent / f"{name}.key"), "-out",
                    str(kit / "SHA256SUMS.sig"), str(kit / "SHA256SUMS")], check=True)


def run_pack(ctx, *args, **env):
    return subprocess.run(["sh", "scripts/devkit/pack.sh", *args], cwd=ctx["tree"], capture_output=True,
                          text=True, env={**ctx["env"], **env}, check=False)


def kit_dir(ctx) -> Path:
    kits = sorted((ctx["tree"] / "dist").glob("mfr-devkit-*"))
    assert len(kits) == 1, kits
    return kits[0]


def refused(ctx, done, *messages: str) -> None:
    """The pack failed with these messages and left no kit."""
    assert done.returncode != 0
    assert [message for message in messages if message not in done.stderr] == [], done.stderr
    assert not list((ctx["tree"] / "dist").glob("mfr-devkit-*"))


def run_install(ctx, kit: Path, *args, **env):
    full = {**ctx["env"], "MFR_SESSION_DIR": str(session(ctx)), "SNEAKERNET_TRUSTED_PUB": str(ctx["pub"]), **env}
    full = {k: v for k, v in full.items() if v is not None}
    return subprocess.run(["sh", str(kit / "install.sh"), "--registry", "quay.example/mf/devkit", *args],
                          capture_output=True, text=True, env=full, check=False)


def _header_comment(script: Path) -> list[str]:
    """The comment block after the shebang, up to the first line that is not a comment."""
    lines = script.read_text(encoding="utf-8").splitlines()[1:]
    end = next(i for i, line in enumerate(lines) if not line.startswith("#"))
    return lines[:end]


@pytest.mark.parametrize("script", ["scripts/devkit/install.sh", "scripts/devkit/pack.sh"])
def test_help_prints_the_header_comment_only_and_names_every_option(script, tmp_path):
    path = REPO / script
    empty_env = tmp_path / "airgap.env"
    empty_env.write_text("")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "AIRGAP_ENV": str(empty_env)}
    result = subprocess.run(["sh", str(path), "--help"], cwd=REPO, capture_output=True, text=True,
                            env=env, check=False)
    assert result.returncode == 0, result.stderr
    printed = result.stdout.splitlines()
    assert printed == _header_comment(path)
    assert printed and all(line.startswith("#") for line in printed)
    labels = re.findall(r"^ {8}(-[-a-z|]+)\)", path.read_text(encoding="utf-8"), re.MULTILINE)
    options = {opt for label in labels for opt in label.split("|")} - {"-h", "--help"}
    assert options, labels
    for option in sorted(options):
        assert option in result.stdout, option


def _manifest(kit: Path) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in (kit / "MANIFEST.txt").read_text().splitlines():
        name, _, value = line.partition(": ")
        if name != "pin_sha256":
            fields[name] = value
    return fields


def test_a_packed_kit_binds_its_pins_holds_exactly_its_files_and_installs(pack_tree):
    done = run_pack(pack_tree)
    assert done.returncode == 0, done.stderr
    kit = kit_dir(pack_tree)
    _signed_plain_files_bind_the_pins(pack_tree, kit, done.stdout)
    _agents_vm_and_windows_herdr_files_are_exact(pack_tree, kit)
    _notices_name_every_kit_component(pack_tree, kit)
    _install_pushes_reads_back_and_checks_the_pod(pack_tree, kit)


def _signed_plain_files_bind_the_pins(ctx, kit, stdout):
    tree = ctx["tree"]
    expected_key, expected_inputs = devkit_key.key(tree), devkit_key.inputs(tree)
    assert kit.name == f"mfr-devkit-{expected_key}"
    # Plain files only: no link, no archive member at the top, NTFS-safe names.
    every = sorted(p for p in kit.rglob("*"))
    assert all(p.is_dir() or (p.is_file() and not p.is_symlink()) for p in every)
    assert not [p for p in kit.iterdir() if p.suffix in (".tar", ".zip", ".tgz", ".gz")]
    assert not [p for p in every if ":" in p.relative_to(kit).as_posix()]
    files = {p.relative_to(kit).as_posix() for p in every if p.is_file()}
    sums = dict(reversed(line.split("  ", 1)) for line in (kit / "SHA256SUMS").read_text().splitlines())
    assert set(sums) == files - {"SHA256SUMS", "SHA256SUMS.sig", "SHA256SUMS.sha256"}
    assert all(_sha((kit / name).read_bytes()) == want for name, want in sums.items())
    verify = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(ctx["pub"]), "-signature",
                             str(kit / "SHA256SUMS.sig"), str(kit / "SHA256SUMS")], capture_output=True, check=False)
    assert verify.returncode == 0
    fingerprint = _sha((kit / "SHA256SUMS").read_bytes())
    assert (kit / "SHA256SUMS.sha256").read_text() == f"{fingerprint}  SHA256SUMS\n"
    assert f"Trust anchor (publish on GitHub, carry separately): {fingerprint[:16]}" in stdout
    printed = stdout.split("----- anchor bootstrap -----\n", 1)[1].split("----- end anchor bootstrap -----", 1)[0]
    assert printed == fenced_after("<!-- devkit-anchor-bootstrap -->", tree / "docs/adr/0009-gap-fork.md")
    fields = _manifest(kit)
    assert fields["key"] == expected_key
    assert fields["image_digest"] == ctx["digest"]
    assert fields["image_format"] == "oci-layout"
    assert fields["commit"] == _git(tree, "rev-parse", "HEAD")
    assert fields["snapshot_issues"] == "1118 588"
    assert fields["oras_sha256"] == _sha(ORAS_EXE)
    assert fields["oras_linux_sha256"] == _sha(ORAS_LINUX)
    pins = [line.split(" ", 2)[1:] for line in (kit / "MANIFEST.txt").read_text().splitlines()
            if line.startswith("pin_sha256: ")]
    assert [path for _, path in pins] == expected_inputs
    assert all(_sha((tree / path).read_bytes()) == digest for digest, path in pins)
    # The extracted binaries, not their archives.
    assert (kit / "oras.exe").read_bytes() == ORAS_EXE
    assert (kit / "oras").read_bytes() == ORAS_LINUX
    for member, source in (("install.sh", "scripts/devkit/install.sh"),
                           ("bastion.template.yaml", "deploy/workspace/bastion.template.yaml"),
                           ("devkit-windows.md", "docs/runbooks/devkit-windows.md"),
                           ("image_manifest.py", "scripts/airgap/image_manifest.py")):
        assert (kit / member).read_bytes() == (tree / source).read_bytes()
    snapshot = json.loads((kit / "issues.json").read_text())
    assert snapshot["snapshot_time"] == fields["snapshot_time"]
    assert [(i["number"], [c["body"] for c in i["comments"]]) for i in snapshot["issues"]] == [
        (1118, ISSUES[1118]["comments"]), (588, [])]
    sbom = json.loads((kit / "sbom.json").read_text())
    assert sbom["image"]["digest"] == ctx["digest"] and sbom["kit_key"] == expected_key
    assert fields["license_status"].startswith("OK (") and "kit_unresolved=0 kit_approval=current" in fields["license_status"]
    # Enforced by default, even with an ephemeral key.
    assert fields["license_gate"] == "enforced" and fields["signed"] == "ephemeral"
    assert (kit / "task-LICENSE").read_bytes() == TASK_LICENSE


def _agents_vm_and_windows_herdr_files_are_exact(ctx, kit):
    """agents-vm/ holds the tracked agents VM files and nothing else (no bytecode), runs from
    the kit alone, and the Windows herdr directories hold exactly the pinned member files."""
    tree = ctx["tree"]
    shipped = {p.relative_to(kit / "agents-vm").as_posix() for p in (kit / "agents-vm").rglob("*") if p.is_file()}
    # The package travels as package/ (a member name cannot start with "_"); the runbook
    # installs it as _agents_vm/.
    assert {installed_name(name) for name in shipped} == {
        source.removeprefix("scripts/devkit/") for source in AGENTS_VM_SOURCES}
    assert {"agents_vm.py", "agents-vm.env.example", "package/init.py"} <= shipped
    installed = ctx["tmp"] / "opt/mfr-agents/scripts/devkit"
    for name in shipped:
        source = tree / "scripts/devkit" / installed_name(name)
        assert (kit / "agents-vm" / name).read_bytes() == source.read_bytes()
        target = installed / installed_name(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(kit / "agents-vm" / name, target)
    assert (kit / "agents-vm-windows.md").read_bytes() == (tree / "docs/runbooks/agents-vm-windows.md").read_bytes()
    # The import closure: the runbook's install of the kit's copy runs with nothing from the
    # repository beside it, and (-S) without the test environment's installed packages.
    runs = subprocess.run([sys.executable, "-I", "-S", str(installed / "agents_vm.py"), "--help"],
                          cwd=ctx["tmp"], capture_output=True, text=True, check=False)
    assert runs.returncode == 0, runs.stderr
    for pin, _, _, directory, _ in HERDR_WINDOWS:
        files = {p.relative_to(kit / directory).as_posix(): p.read_bytes()
                 for p in (kit / directory).rglob("*") if p.is_file()}
        assert files == herdr_files(pin)
    assert not [p for p in kit.rglob("*") if p.suffix in (".zip", ".gz")]
    # The runbook's Windows block reads the core's pinned version from sbom.json.
    tools = json.loads((kit / "sbom.json").read_text())["tools"]
    core = li.read_pin(tree, "herdr-core-windows-pin.txt")
    assert [t["version"] for t in tools if t["pin"] == "scripts/tools/herdr-core-windows-pin.txt"] == [core["version"]]


def _notices_name_every_kit_component(ctx, kit):
    notices = (kit / "THIRD-PARTY-NOTICES.txt").read_text()
    inventory = _inventory(ctx["tree"])
    assert "Owner approval of the kit inventory: current" in notices
    assert f"Kit scope digest: {li.kit_scope_digest(inventory)}" in notices
    # Every wheel the dev image installs (the dev lock, independently read), every RPM
    # NEVRA of the package list, every tool pin and the shared base and project.
    lock = [line.split(" ", 1)[0] for line in (ctx["tree"] / "requirements.dev.lock.txt").read_text().splitlines()
            if line and not line.startswith("#")]
    assert len(lock) == len(inventory["python"]) + len(inventory["devkit"]["python"])
    rpms = [line for line in (ctx["tree"] / "images/devkit-packages.txt").read_text().splitlines()
            if line and not line.startswith("#")]
    wanted = ["image:ubi9-python-314-minimal", "project:mainframe-rag", "### project:mainframe-rag: LICENSE",
              "### image:ubi9-python-314-minimal: licenses/ubi9-python-314-minimal.rpms.txt"]
    wanted += [f"\n{pinned}  " for pinned in lock] + [f"nevra: {nevra}  RPM License tag: " for nevra in rpms]
    wanted += [f"pin: {li.kit_pin_path(pin)} " for _, pin in li.KIT_TOOL_PINS]
    for tool, name in (("herdr-core", "LICENSE"), ("opencode", "LICENSE"), ("rg", "LICENSE"), ("rg", "UNLICENSE"),
                       ("fd", "LICENSE"), ("fd", "LICENSE-APACHE"), ("ast-grep", "LICENSE"), ("uv", "LICENSE"), ("uv", "LICENSE-APACHE")):
        path = f"images/devkit/agents/{tool}-{name}"
        wanted.append(f"### kit-tool:{tool}: {path}\n{(REPO / path).read_text().rstrip()}")
    for tool, member, text in (("oras-windows", "oras-LICENSE", ORAS_LICENSE), ("task", "task-LICENSE", TASK_LICENSE),
                               ("herdr-core-windows", "herdr-core-windows/LICENSE", HERDR_LICENSE),
                               ("herdr-app-windows", "herdr-app-windows/LICENSE", HERDR_LICENSE)):
        wanted.append(f"### kit-tool:{tool}: {member} (kit member)\n{text.decode().replace(chr(13), '').rstrip()}")
    assert [text for text in wanted if text not in notices] == []


def _install_pushes_reads_back_and_checks_the_pod(ctx, kit):
    digest = ctx["digest"]
    key = _manifest(kit)["key"]
    done = run_install(ctx, kit, "--verify-pod", "mfr-bastion",
                       STUB_POD_IMAGE_ID=f"quay.example/mf/devkit@{digest}")
    assert done.returncode == 0, done.stderr
    assert "licence rehearsal" not in done.stderr
    readback = f"readback: quay.example/mf/devkit:{key} = {digest}"
    assert readback in done.stdout
    assert f"pod: mfr-bastion runs {digest}" in done.stdout
    calls = [line.split("\x1f")[1:] for line in Path(ctx["env"]["SKOPEO_LOG"]).read_text().splitlines()]
    copy = next(c for c in calls if c[0] == "copy" and c[-1].startswith("docker://quay.example"))
    auth = str(ctx["tmp"] / "session/private/auth.json")
    assert "--preserve-digests" in copy and copy[copy.index("--dest-authfile") + 1] == auth
    assert copy[-2:] == [f"oci:{kit}/image", f"docker://quay.example/mf/devkit:{key}"]
    oc = Path(ctx["env"]["OC_LOG"]).read_text()
    assert f"--kubeconfig {ctx['tmp']}/session/private/kubeconfig get pod mfr-bastion" in oc
    # Repeatable: the next run passes every step again, and only a pod that runs another image refuses it.
    again = run_install(ctx, kit, "--verify-pod", "mfr-bastion",
                        STUB_POD_IMAGE_ID="quay.example/mf/devkit@sha256:" + "e" * 64)
    assert readback in again.stdout and again.returncode != 0
    assert "pod mfr-bastion does not run this kit's image" in again.stderr


def test_kit_agents_vm_scripts_import_only_the_standard_library_and_their_own_package():
    """The VM admin runs the kit's agents VM scripts as root with the VM's own python3 (3.9 or
    newer, nothing installed). Every import, at any depth (including inside a function, which
    --help never reaches), names the standard library or the package itself, and the files
    parse as Python 3.9."""
    found = []
    for source in AGENTS_VM_SOURCES:
        if not source.endswith(".py"):
            continue
        tree = ast.parse((REPO / source).read_text(), filename=source, feature_version=(3, 9))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found += [(source, alias.name.split(".")[0]) for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                found.append((source, (node.module or "").split(".")[0]))
    assert found, "no imports parsed"
    outside = [(source, name) for source, name in found
               if name not in sys.stdlib_module_names and name != "_agents_vm"]
    assert outside == []


def _open_decision(ctx) -> None:
    """An open RPM decision and no kit approval, committed."""
    inventory = _inventory(ctx["tree"])
    libedit = next(e for e in inventory["devkit"]["components"] if e["id"] == "rpm:libedit")
    libedit.update(status="pending-owner-decision", approval_ref=None)
    inventory["devkit"]["approval"] = {"approval_ref": None, "approved_digest": None}
    _commit_inventory(ctx, inventory, approve=False)


def test_pack_refuses_a_kit_component_without_a_licence_record_before_any_pull(pack_tree):
    """Even with a current kit approval. What the licence gate finds: tests/test_license_inventory.py."""
    inventory = _inventory(pack_tree["tree"])
    records = inventory["devkit"]["components"]
    records.remove(next(e for e in records if e["id"] == "rpm:git-core"))
    _commit_inventory(pack_tree, inventory)
    refused(pack_tree, run_pack(pack_tree), "kit package has no license record", "kit_approval=current",
            "the dev kit licence check failed")
    assert not (pack_tree["tmp"] / "skopeo.log").exists()


@pytest.mark.parametrize("args, env, messages", [
    ((), {"CI_REHEARSAL": "1"}, ("devkit: rpm:libedit: NOASSERTION (unknown) awaits owner decision",
                                 "devkit approval: no owner approval is recorded for the kit inventory")),
    (("--license-rehearsal",), {}, ("--license-rehearsal needs CI_REHEARSAL=1",)),
    (("--license-rehearsal",), {"CI_REHEARSAL": "1", "SNEAKERNET_KEY_TRUSTED": "true"},
     ("--license-rehearsal cannot be combined with SNEAKERNET_KEY_TRUSTED=true",)),
])
def test_pack_enforces_open_decisions_unless_an_explicit_ci_rehearsal(pack_tree, args, env, messages):
    _open_decision(pack_tree)
    refused(pack_tree, run_pack(pack_tree, *args, **env), *messages)


def test_licence_rehearsal_kit_records_open_items_and_installs_only_as_a_rehearsal(pack_tree):
    _open_decision(pack_tree)
    done = run_pack(pack_tree, "--license-rehearsal", CI_REHEARSAL="1")
    assert done.returncode == 0, done.stderr
    assert "WARNING: licence rehearsal kit" in done.stderr
    kit = kit_dir(pack_tree)
    fields = _manifest(kit)
    assert fields["license_gate"] == "rehearsal" and fields["signed"] == "ephemeral"
    assert "kit_unresolved=1 kit_approval=absent kit_gate=rehearsal" in fields["license_status"]
    notices = (kit / "THIRD-PARTY-NOTICES.txt").read_text()
    assert "Owner approval of the kit inventory: absent" in notices
    assert "Components awaiting owner decision: 1\n  - rpm:libedit: NOASSERTION (unknown)" in notices
    # The gap installer refuses it before any push; only an explicit CI rehearsal accepts it.
    ordinary = run_install(pack_tree, kit)
    assert ordinary.returncode != 0
    assert "the kit MANIFEST has no license_gate: enforced" in ordinary.stderr
    assert not (pack_tree["tmp"] / "registry").exists()
    accepted = run_install(pack_tree, kit, "--rehearsal")
    assert accepted.returncode == 0, accepted.stderr
    assert "WARNING: licence rehearsal kit accepted for a CI rehearsal" in accepted.stderr


def test_pack_refuses_a_stale_key_before_any_pull(pack_tree):
    """The other refusals of the pin's check: tests/test_devkit_key.py."""
    _set_pin(pack_tree["tree"], pack_tree["digest"], key="0" * 64)
    _git(pack_tree["tree"], "commit", "-q", "-am", "stale")
    refused(pack_tree, run_pack(pack_tree), "is stale: the kit inputs changed")
    assert not (pack_tree["tmp"] / "skopeo.log").exists()


def test_pack_refuses_a_pulled_image_that_is_not_the_pinned_digest(pack_tree):
    other = pack_tree["tmp"] / "other-layout"
    oci_layout(other, b"not the pinned image")
    refused(pack_tree, run_pack(pack_tree, DEVKIT_TEST_LAYOUT=str(other)), "not the pinned")


def test_pack_refuses_an_oras_archive_off_its_pin(pack_tree):
    bad = pack_tree["tmp"] / "bad.zip"
    write_archive(bad, {"oras.exe": b"tampered", "LICENSE": ORAS_LICENSE})
    refused(pack_tree, run_pack(pack_tree, DEVKIT_ORAS_ARCHIVE=str(bad)),
            "does not match scripts/tools/oras-windows-pin.txt")


def test_pack_refuses_a_windows_herdr_archive_off_its_pin(pack_tree):
    pin, ending, prefix, _, variable = HERDR_WINDOWS[1]
    files = herdr_files(pin)
    files[next(iter(files))] = b"tampered"
    bad = pack_tree["tmp"] / f"bad{ending}"
    write_archive(bad, files, prefix)
    refused(pack_tree, run_pack(pack_tree, **{variable: str(bad)}),
            f"does not match scripts/tools/{pin}: download it again from the pinned origin")


def _repin(tree: Path, pin: str, field: str, value: str) -> None:
    path = tree / "scripts/tools" / pin
    path.write_text(re.sub(rf"(?m)^{field}: .*$", f"{field}: {value}", path.read_text()))
    _resolve_kit_inventory(tree)
    _git(tree, "commit", "-q", "-am", "repin")


@pytest.mark.parametrize("pin, ending, prefix, directory, variable", HERDR_WINDOWS)
def test_pack_refuses_a_windows_herdr_archive_with_a_file_its_pin_does_not_list(
        pack_tree, pin, ending, prefix, directory, variable):
    """The archive digest is re-pinned (a pin edited without its member lines): the extra file
    still refuses, so the kit never ships an unlisted file."""
    extra = pack_tree["tmp"] / f"extra{ending}"
    write_archive(extra, {**herdr_files(pin), "extra.dll": b"not pinned"}, prefix)
    _repin(pack_tree["tree"], pin, "sha256", _sha(extra.read_bytes()))
    refused(pack_tree, run_pack(pack_tree, **{variable: str(extra)}),
            f"does not hold exactly the member files scripts/tools/{pin} lists, with their digests",
            "the archive's files are not exactly the pinned member files")


@pytest.mark.parametrize("pin, field, value, message", [
    ("herdr-core-windows-pin.txt", "version", "0.1.23",
     "scripts/tools/herdr-core-windows-pin.txt and images/devkit/agents/herdr-core-pin.txt name different versions"),
    ("herdr-app-windows-pin.txt", "core-min", "0.1.30",
     "scripts/tools/herdr-app-windows-pin.txt core-min is newer than the Windows herdr-core pin"),
])
def test_pack_refuses_windows_herdr_versions_the_image_core_does_not_match(pack_tree, pin, field, value, message):
    _repin(pack_tree["tree"], pin, field, value)
    refused(pack_tree, run_pack(pack_tree), message)


def test_repository_windows_herdr_pins_are_consistent_with_their_origin_and_the_image_core():
    """The real pins: the Windows core is the image's core version, each origin and checksum
    manifest is the release server's path for that version, the binary and licence digests
    are their member lines, every member name is NTFS-safe, and the app's core-min admits
    the core."""
    image_core = li.read_pin(REPO, "images/devkit/agents/herdr-core-pin.txt")
    core = li.read_pin(REPO, "herdr-core-windows-pin.txt")
    app = li.read_pin(REPO, "herdr-app-windows-pin.txt")
    assert core["version"] == image_core["version"]
    for kind, fields, pin in (("core", core, "herdr-core-windows-pin.txt"), ("app", app, "herdr-app-windows-pin.txt")):
        base = f"https://releases.herdr.dev/{kind}/{fields['version']}/"
        assert fields["origin"] == base + fields["asset"]
        assert fields["checksum-manifest"] == base + "manifest.json"
        assert re.fullmatch(r"[0-9a-f]{64}", fields["sha256"])
        members = pin_members((REPO / "scripts/tools" / pin).read_text())
        assert members[fields["binary"]] == fields["binary-sha256"]
        assert members[fields["license-member"]] == fields["license-sha256"]
        assert all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*", n) for n in members)
        assert fields["platforms"] == "windows-amd64 only"
    assert "conpty/conpty.dll" in pin_members((REPO / "scripts/tools/herdr-core-windows-pin.txt").read_text())

    def version(text: str) -> tuple[int, ...]:
        return tuple(int(part) for part in text.split("."))
    assert version(app["core-min"]) <= version(core["version"])


def test_snapshot_only_resign_keeps_the_image_and_records_the_new_snapshot(pack_tree, monkeypatch):
    """--reuse-image takes the image/ of an earlier kit and asks no registry."""
    earlier = Path(pack_tree["env"]["DEVKIT_TEST_LAYOUT"])
    monkeypatch.setattr(_GitHub, "issues", {**ISSUES, 588: {**ISSUES[588], "comments": ["a later note"]}})
    start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    done = run_pack(pack_tree, "--reuse-image", str(earlier), DEVKIT_TEST_LAYOUT=str(pack_tree["tmp"] / "no-registry"))
    assert done.returncode == 0, done.stderr
    kit = kit_dir(pack_tree)
    fields = _manifest(kit)
    assert fields["image_digest"] == pack_tree["digest"] and fields["key"] == devkit_key.key(pack_tree["tree"])
    assert _files(kit / "image") == _files(earlier)
    issues = json.loads((kit / "issues.json").read_text())["issues"]
    assert issues[1]["comments"][0]["body"] == "a later note"
    assert fields["snapshot_time"] >= start
    assert not (pack_tree["tmp"] / "skopeo.log").exists()


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_snapshot_refuses_credential_shaped_text_naming_only_where(pack_tree, monkeypatch):
    planted = "ghp_" + "A" * 36
    monkeypatch.setattr(_GitHub, "issues", {**ISSUES, 1118: {**ISSUES[1118], "comments": ["fine", f"token {planted}"]}})
    done = run_pack(pack_tree)
    refused(pack_tree, done, "issue #1118 comment 1 matches a credential pattern")
    assert planted not in done.stderr + done.stdout


def test_a_cluster_token_in_an_issue_stops_the_snapshot():
    issue = {"number": 7, "title": "Log in with sha256~" + "a" * 43}
    with pytest.raises(issue_snapshot.SnapshotError, match="issue #7 body matches a credential pattern"):
        issue_snapshot.snapshot(SimpleNamespace(get=lambda path: issue, pages=lambda path: []), "o/r", [7], "now")


def test_install_accepts_a_kit_copied_as_plain_bytes_without_modes(signed):
    """A gap key that is another key is no obstacle."""
    ctx, kit = signed
    assert not [p for p in kit.rglob("*") if p.is_file() and p.stat().st_mode & 0o111]
    done = run_install(ctx, kit, SNEAKERNET_GAP_TRUSTED_PUB=str(_other_pub(ctx)))
    assert done.returncode == 0, done.stderr


def _other_pub(ctx) -> Path:
    path = ctx["tmp"] / "other.pub"
    path.write_bytes(_key_pair("other")[1])
    return path


def _extra_file(kit: Path) -> None:
    (kit / "notes.txt").write_text("not signed\n")


def _link(kit: Path) -> None:
    (kit / "link").symlink_to("MANIFEST.txt")


def _edit_manifest(kit: Path) -> None:
    text = (kit / "MANIFEST.txt").read_text()
    (kit / "MANIFEST.txt").write_text(text.replace("signed: ephemeral", "signed: true"))


@pytest.mark.parametrize(("damage", "message"), [
    (_extra_file, "the kit holds files SHA256SUMS does not list"),
    (_link, "the kit holds a link or special file"),
    (_edit_manifest, "a kit member is missing or differs from SHA256SUMS"),
])
def test_install_refuses_a_damaged_kit_before_any_push(signed, damage, message):
    ctx, kit = signed
    damage(kit)
    done = run_install(ctx, kit)
    assert done.returncode != 0
    assert message in done.stderr
    assert not Path(ctx["env"]["STUB_REGISTRY"]).exists()


@pytest.mark.parametrize(("trust", "message"), [
    (lambda ctx, kit: None, "SNEAKERNET_TRUSTED_PUB is unset"),
    (lambda ctx, kit: str(kit / "sneakernet-signing.pub"), "SNEAKERNET_TRUSTED_PUB points inside the kit"),
    (lambda ctx, kit: str(_other_pub(ctx)), "the kit's signing key is not SNEAKERNET_TRUSTED_PUB"),
])
def test_install_requires_an_independent_trusted_key(signed, trust, message):
    ctx, kit = signed
    done = run_install(ctx, kit, SNEAKERNET_TRUSTED_PUB=trust(ctx, kit))
    assert done.returncode != 0
    assert message in done.stderr
    assert not Path(ctx["env"]["STUB_REGISTRY"]).exists()


def test_install_refuses_an_upstream_anchor_that_is_the_gap_key(signed):
    """Kits are signed by the upstream key only: the gap key as SNEAKERNET_TRUSTED_PUB is
    refused before any push, by key identity (here a DER re-encoding)."""
    ctx, kit = signed
    same = ctx["tmp"] / "gap.pub"
    subprocess.run(["openssl", "pkey", "-pubin", "-in", str(ctx["pub"]), "-outform", "DER", "-out", str(same)],
                   check=True, capture_output=True)
    assert same.read_bytes() != ctx["pub"].read_bytes()
    done = run_install(ctx, kit, SNEAKERNET_GAP_TRUSTED_PUB=str(same))
    assert done.returncode != 0
    assert ("SNEAKERNET_TRUSTED_PUB holds the same key as SNEAKERNET_GAP_TRUSTED_PUB: a kit is signed by the "
            "upstream release key only") in done.stderr
    assert not Path(ctx["env"]["STUB_REGISTRY"]).exists()


def test_install_refuses_a_signature_the_trusted_key_does_not_verify(signed):
    ctx, kit = signed
    _sign(kit, "other")
    done = run_install(ctx, kit)
    assert done.returncode != 0
    assert "the SHA256SUMS signature does not verify with SNEAKERNET_TRUSTED_PUB" in done.stderr


@pytest.mark.parametrize(("knob", "message"), [
    ("STUB_CONVERT", "the registry serves different manifest bytes"),
    ("STUB_TAG_MOVED", "points at another digest than this kit's image"),
    ("STUB_COPY_FAIL", "the copy to quay.example/mf/devkit failed"),
])
def test_install_refuses_a_registry_that_does_not_read_back_the_kit_digest(signed, knob, message):
    ctx, kit = signed
    done = run_install(ctx, kit, **{knob: "1"})
    assert done.returncode != 0
    assert message in done.stderr


def test_install_refuses_without_the_session_registry_auth(signed):
    ctx, kit = signed
    root = ctx["tmp"] / "token-only-session"
    (root / "private").mkdir(parents=True)
    (root / "private/kubeconfig").write_text("{}\n")
    done = run_install(ctx, kit, MFR_SESSION_DIR=str(root))
    assert done.returncode != 0
    assert "no session registry auth: run oc get secret" in done.stderr


@pytest.mark.parametrize("repository", ["https://quay.example/mf/devkit", "quay.example/mf/devkit:tag",
                                        "quay.example/mf/devkit@sha256:" + "a" * 64, "quay.example"])
def test_install_refuses_a_registry_reference_with_scheme_tag_or_no_path(signed, repository):
    ctx, kit = signed
    done = run_install(ctx, kit, "--registry", repository)
    assert done.returncode != 0
    assert "--registry must be <registry>/<path> with no scheme, tag or digest" in done.stderr


def test_layout_reader_refuses_links_and_blobs_that_differ(tmp_path):
    sys.path.insert(0, str(REPO / "scripts/airgap"))
    try:
        import image_manifest
    finally:
        sys.path.remove(str(REPO / "scripts/airgap"))
    good = tmp_path / "good"
    digest = oci_layout(good, b"x")
    assert image_manifest.read_layout(good).digest == digest
    linked = tmp_path / "linked"
    shutil.copytree(good, linked)
    (linked / "extra").symlink_to("index.json")
    with pytest.raises(image_manifest.ArchiveError, match="link"):
        image_manifest.read_layout(linked)
    changed = tmp_path / "changed"
    shutil.copytree(good, changed)
    manifest = json.loads((changed / "blobs/sha256" / digest[7:]).read_bytes())
    layer = changed / "blobs/sha256" / manifest["layers"][0]["digest"][7:]
    layer.write_bytes(b"Z" + layer.read_bytes()[1:])
    with pytest.raises(image_manifest.BlobMismatch):
        image_manifest.read_layout(changed)
    assert os.path.isdir(good)


def test_install_refuses_a_kit_path_skopeo_would_read_as_another_layout(signed):
    """skopeo splits `oci:<path>` at ':' and would open a directory other than the verified one."""
    ctx, kit = signed
    moved = ctx["tmp"] / "kits/a:b" / kit.name
    moved.parent.mkdir(parents=True)
    kit.rename(moved)
    done = run_install(ctx, moved)
    assert done.returncode != 0
    assert "the kit path contains ':'" in done.stderr
    assert not Path(ctx["env"]["STUB_REGISTRY"]).exists()


def test_the_runbook_anchor_bootstrap_is_the_adr_text_byte_for_byte():
    """The kit carries a convenience copy; ADR-0009 §8 holds the published one."""
    published = fenced_after("<!-- devkit-anchor-bootstrap -->", REPO / "docs/adr/0009-gap-fork.md")
    in_kit = fenced_after("<!-- devkit-runbook: step 1 -->", REPO / "docs/runbooks/devkit-windows.md")
    assert in_kit.encode("utf-8") == published.encode("utf-8")
    assert published.count("\n") == 3


def test_pack_refuses_a_runbook_whose_bootstrap_drifted_from_the_adr(pack_tree):
    runbook = pack_tree["tree"] / "docs/runbooks/devkit-windows.md"
    runbook.write_text(runbook.read_text().replace("if($e){\"FAIL:", "if($false){\"FAIL:", 1))
    _git(pack_tree["tree"], "commit", "-q", "-am", "drift")
    refused(pack_tree, run_pack(pack_tree), "step 1 differs from the anchor bootstrap in ADR-0009")


def test_pack_runs_no_stdlib_shadow_a_group_only_change_adds(pack_tree, tmp_path_factory):
    """devkit_key.py and license_inventory.py run while the kit signing key is set; a group-only stdlib
    shadow beside them, as source or as bytecode alone, must not run."""
    tree = pack_tree["tree"]
    marker = tmp_path_factory.mktemp("shadow") / "ran.log"
    python = shutil.which("python3", path=str(tree / "bin"))
    planted = plant_stdlib_shadows(tree, {"": ("json",), "scripts": ("argparse", "json"),
                                          "scripts/airgap": ("argparse", "json", "tarfile"),
                                          "scripts/devkit": ("argparse",)}, marker, "py", python)
    planted += plant_stdlib_shadows(tree, {"scripts": ("hashlib",), "scripts/airgap": ("hashlib",),
                                           "scripts/devkit": ("json",)}, marker, "pyc", python)
    _git(tree, "add", "-f", *planted)
    _git(tree, "commit", "-q", "-m", "group-only change")
    done = run_pack(pack_tree)
    assert done.returncode == 0, done.stderr
    assert (kit_dir(pack_tree) / "SHA256SUMS.sig").is_file()
    assert not marker.exists(), marker.read_text()
    # The plant is live: the same script run without -I loads both forms.
    subprocess.run([python, "scripts/devkit_key.py", "--check"], cwd=tree, capture_output=True, check=False)
    ran = marker.read_text()
    assert "argparse from " in ran and "hashlib.pyc" in ran


# ---- scripts/devkit/link-tools.sh: a checkout in the kit image gets its tools ---------
#
# The helper runs from a copy of the repository's scripts against fake pins whose
# binary digests are those of small stand-in executables in a fake image
# /usr/local/bin, so every check is real but nothing needs the actual tools.

FAKE_TASK = b'#!/bin/sh\ncase " $* " in *" --version "*) echo 3.53.1;; *) echo "fake-task $*";; esac\n'
FAKE_HELM = b'#!/bin/sh\necho v4.3.0+gtest\n'
FAKE_TASK_ARCHIVE = b"stand-in for task_linux_amd64.tar.gz\n"


@pytest.fixture
def link_tree(tmp_path):
    tree = tmp_path / "checkout"
    for name in ("scripts/devkit/link-tools.sh", "scripts/tools/task-artifact.sh", "scripts/tools/run-task.sh"):
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / name, tree / name)
    (tree / "scripts/tools/task-pin.txt").write_text(
        "version: v3.53.1\nasset: task_linux_amd64.tar.gz\n"
        f"sha256: {_sha(FAKE_TASK_ARCHIVE)}\nbinary-sha256: {_sha(FAKE_TASK)}\nlicense-sha256: {'a' * 64}\n"
        "origin: https://github.com/go-task/task/releases/download/v3.53.1/task_linux_amd64.tar.gz\n")
    (tree / "scripts/tools/helm-pin.txt").write_text(
        f"version: v4.3.0\nasset: helm-v4.3.0-linux-amd64.tar.gz\nsha256: {'b' * 64}\n"
        f"binary-sha256: {_sha(FAKE_HELM)}\n")
    image = tmp_path / "image-usr-local-bin"
    image.mkdir()
    for name, data in (("task", FAKE_TASK), ("helm", FAKE_HELM)):
        (image / name).write_bytes(data)
        (image / name).chmod(0o755)
    archive = tmp_path / "runner mount" / "task archive.tar.gz"
    archive.parent.mkdir()
    archive.write_bytes(FAKE_TASK_ARCHIVE)
    return tree, image, archive


# GitLab jobs run these scripts with `sh`: bash in POSIX mode in the kit image,
# dash on GitHub's runners. The tests below that take `shell` run them under both
# where dash exists, and always on GitHub (posix_shells).
POSIX_SHELLS = posix_shells()


def _sh(tree: Path, shell: str) -> str:
    """A `sh` that is `shell`."""
    target = shutil.which(shell)
    assert target, f"{shell} is required: link-tools.sh and run-task.sh are proven under bash and dash"
    link = tree.parent / f"sh-{shell}" / "sh"
    if not link.is_symlink():
        link.parent.mkdir(exist_ok=True)
        link.symlink_to(target)
    return str(link)


def _link(tree: Path, image: Path, *args: str, shell: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(tree.parent)}
    env.pop("XDG_CONFIG_HOME", None)
    sh = _sh(tree, shell) if shell else "sh"
    return subprocess.run([sh, str(tree / "scripts/devkit/link-tools.sh"), "--from", str(image), *args],
                          cwd=tree.parent, env=env, capture_output=True, text=True, check=False)


def _state(tree: Path) -> dict[str, tuple[int, int, str]]:
    """(inode, mtime, link target or digest) of everything under .tools/, links not followed."""
    out = {}
    for path in sorted((tree / ".tools").rglob("*")):
        info = path.lstat()
        what = os.readlink(path) if path.is_symlink() else ("dir" if path.is_dir() else _sha(path.read_bytes()))
        out[str(path.relative_to(tree))] = (info.st_ino, info.st_mtime_ns, what)
    return out


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_link_tools_gives_run_task_and_the_doctor_the_verified_image_tools(link_tree, monkeypatch, shell):
    from scripts import agent_doctor

    tree, image, archive = link_tree
    proc = _link(tree, image, "--task-archive", str(archive), shell=shell)
    assert proc.returncode == 0, proc.stderr
    for name in ("task", "helm"):
        assert os.readlink(tree / ".tools/bin" / name) == str(image / name)
    assert (tree / ".tools/cache/task_linux_amd64.tar.gz").read_bytes() == FAKE_TASK_ARCHIVE
    # The consumers accept the result: run-task.sh verifies and runs the linked Task...
    env = {**os.environ, "HOME": str(tree.parent)}
    env.pop("XDG_CONFIG_HOME", None)
    ran = subprocess.run([_sh(tree, shell), "scripts/tools/run-task.sh", "--list"], cwd=tree, env=env,
                         capture_output=True, text=True, check=False)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.startswith("fake-task --offline --dir ") and ran.stdout.rstrip().endswith("--list")
    # ...and the doctor finds the pinned Task, its cached archive and the pinned Helm on PATH.
    assert agent_doctor.inspect_task(tree).status == "ready"
    monkeypatch.setenv("PATH", f"{tree / '.tools/bin'}:{os.environ['PATH']}")
    assert agent_doctor.inspect_helm(tree).status == "ready"


@pytest.mark.parametrize("damage, message", [
    (lambda image, archive: (image / "task").write_bytes(FAKE_TASK + b"#\n"),
     "the image's task does not match the binary-sha256 in scripts/tools/task-pin.txt"),
    (lambda image, archive: (image / "helm").write_bytes(FAKE_HELM + b"#\n"),
     "the image's helm does not match the binary-sha256 in scripts/tools/helm-pin.txt"),
    (lambda image, archive: (image / "helm").unlink(), "the image has no executable helm"),
    (lambda image, archive: ((image / "real-task").write_bytes(FAKE_TASK), (image / "task").unlink(),
                             (image / "task").symlink_to(image / "real-task")), "the image has no executable task"),
    (lambda image, archive: archive.write_bytes(b"another archive\n"),
     "the --task-archive file does not match the sha256 in scripts/tools/task-pin.txt"),
    (lambda image, archive: archive.unlink(), "the --task-archive file is missing"),
], ids=["task-digest", "helm-digest", "helm-absent", "task-symlink", "archive-digest", "archive-absent"])
@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_link_tools_refuses_a_tool_off_its_pin_and_changes_nothing(link_tree, damage, message, shell):
    tree, image, archive = link_tree
    damage(image, archive)
    proc = _link(tree, image, "--task-archive", str(archive), shell=shell)
    assert proc.returncode == 2
    assert proc.stderr.startswith(f"link-tools: {message}")
    # Fixed text: never the paths it was given.
    assert str(image) not in proc.stderr and str(archive.parent) not in proc.stderr
    assert not (tree / ".tools").exists()


@pytest.mark.parametrize("name, data, message", [
    ("task", b"#!/bin/sh\necho 3.52.0\n", "the image's task is not the pinned version"),
    ("helm", b"#!/bin/sh\necho v4.2.0+gold\n", "the image's helm is not the pinned version"),
])
def test_link_tools_refuses_a_binary_that_is_not_the_pinned_version(link_tree, name, data, message):
    # A pin whose digest matches bytes that report another version is refused, not
    # trusted, and before anything is linked: the checkout keeps no new link.
    tree, image, _archive = link_tree
    (image / name).write_bytes(data)
    pin = tree / "scripts/tools" / f"{name}-pin.txt"
    expected = _sha(FAKE_TASK if name == "task" else FAKE_HELM)
    pin.write_text(pin.read_text().replace(f"binary-sha256: {expected}", f"binary-sha256: {_sha(data)}"))
    proc = _link(tree, image)
    assert proc.returncode == 2
    assert proc.stderr.startswith(f"link-tools: {message}")
    assert not (tree / ".tools").exists()


def test_link_tools_refuses_a_directory_in_place_of_a_tool(link_tree):
    tree, image, _archive = link_tree
    (tree / ".tools/bin/helm").mkdir(parents=True)
    proc = _link(tree, image)
    assert proc.returncode == 2
    assert proc.stderr.startswith("link-tools: .tools/bin/helm is a directory")
    assert (tree / ".tools/bin/helm").is_dir() and not (tree / ".tools/bin/helm").is_symlink()
    assert not (tree / ".tools/bin/task").exists()


@pytest.mark.parametrize("linked", [".tools", ".tools/bin", ".tools/cache"])
def test_link_tools_never_writes_through_a_shared_tools_link(link_tree, tmp_path, linked):
    # A worktree whose .tools (or a part of it) links another checkout's pinned tools:
    # writing through the link would replace that checkout's binaries.
    tree, image, archive = link_tree
    shared = tmp_path / "shared-tools"
    for name in ("bin", "cache"):
        (shared / name).mkdir(parents=True)
    (shared / "bin/task").write_bytes(b"#!/bin/sh\necho shared\n")
    before = {p.relative_to(shared): p.read_bytes() for p in shared.rglob("*") if p.is_file()}
    target = shared if linked == ".tools" else shared / linked.split("/")[1]
    if linked != ".tools":
        (tree / ".tools").mkdir()
    (tree / linked).symlink_to(target)
    proc = _link(tree, image, "--task-archive", str(archive))
    assert proc.returncode == 2
    assert proc.stderr.startswith(f"link-tools: {linked} is a symlink; link-tools writes only a checkout-owned")
    assert {p.relative_to(shared): p.read_bytes() for p in shared.rglob("*") if p.is_file()} == before
    assert sorted(p.name for p in (shared / "bin").iterdir()) == ["task"]


@pytest.mark.parametrize("shell", POSIX_SHELLS)
def test_link_tools_rerun_is_a_no_op_and_a_stale_copy_converges(link_tree, shell):
    tree, image, archive = link_tree
    assert _link(tree, image, "--task-archive", str(archive), shell=shell).returncode == 0
    first = _state(tree)
    again = _link(tree, image, "--task-archive", str(archive), shell=shell)
    assert again.returncode == 0, again.stderr
    assert _state(tree) == first
    assert "already links the verified image task" in again.stdout
    assert "already holds the verified archive" in again.stdout
    # A copy left by an older install (other bytes) is replaced by the verified link.
    (tree / ".tools/bin/task").unlink()
    (tree / ".tools/bin/task").write_bytes(b"#!/bin/sh\necho stale\n")
    assert _link(tree, image, shell=shell).returncode == 0
    assert os.readlink(tree / ".tools/bin/task") == str(image / "task")
    assert {k: v for k, v in _state(tree).items() if k != ".tools/bin/task" and k != ".tools/bin"} == \
        {k: v for k, v in first.items() if k != ".tools/bin/task" and k != ".tools/bin"}


# --- the gap scripts' commands are in the kit image ---------------------------------
# GitLab CI and the bastion run the gap scripts in the kit image. The map
# (tests/helpers_devkit_commands.py) is checked here against the recipe and base rpmdb;
# tests/devkit_image_contracts.py checks it against a built image.


def _base_rpm_names():
    lines = (REPO / "licenses/ubi9-python-314-minimal.rpms.txt").read_text(encoding="utf-8").splitlines()
    return {line.split("\t")[0] for line in lines if line and not line.startswith("#")}


def _kit_rpm_names():
    return {li.rpm_name(nevra)[0] for nevra in li.kit_rpm_lines(REPO) or []}


def test_every_command_the_gap_scripts_call_has_a_recorded_kit_provider():
    """The map names exactly the commands the scripts call: a new command needs a
    provider, and a command no script calls any more leaves the map."""
    calls = kitcmd.gap_commands()
    missing = {c: sorted(s) for c, s in calls.items() if c not in kitcmd.KIT_COMMANDS}
    assert missing == {}, "add each to KIT_COMMANDS with the kit input that provides it"
    assert sorted(set(kitcmd.KIT_COMMANDS) - set(calls)) == []
    scanned = {p.relative_to(REPO).as_posix() for p in kitcmd.script_paths()}
    assert {"scripts/tools/task-artifact.sh", "scripts/airgap/common.sh", "scripts/gap/import_release.sh",
            "scripts/devkit/install.sh", "images/devkit/bin/mfr-opencode"} <= scanned
    # Commands the gap scripts are known to call, named independently of the scan.
    assert {"cmp", "sha256sum", "python3", "git", "tar", "skopeo", "openssl", "oc", "awk"} <= set(calls)


def test_command_scan_ignores_directories_among_the_kit_helpers(tmp_path):
    """A directory beside the image's helpers (a ``__pycache__`` an earlier test left by
    importing one) is not a script: the scan must not depend on test order."""
    bin_dir = tmp_path / "images/devkit/bin"
    (bin_dir / "__pycache__").mkdir(parents=True)
    (bin_dir / "mfr-helper").write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
    calls = kitcmd.gap_commands(tmp_path)
    assert calls == {"env": {"images/devkit/bin/mfr-helper"}, "python3": {"images/devkit/bin/mfr-helper"}}


def test_each_kit_command_provider_is_installed_by_the_image_recipe():
    """Each provider is in the image: an RPM the recipe installs or the pinned base
    holds, a pinned tool the recipe stages into /usr/local/bin, or the base's Python."""
    recipe = (REPO / "images/Containerfile.devkit").read_text(encoding="utf-8")
    rpms = _kit_rpm_names() | _base_rpm_names()
    absent = []
    for name, provider in sorted(kitcmd.KIT_COMMANDS.items()):
        kind, _, detail = provider.partition(":")
        if kind == "rpm":
            ok = detail in rpms
        elif kind == "tool":
            ok = (f'"$pins/{detail}-pin.txt"' in recipe or f"{detail}-pin.txt" in recipe) and (
                (REPO / f"scripts/tools/{detail}-pin.txt").is_file()
                or (REPO / f"images/devkit/agents/{detail}-pin.txt").is_file())
        elif kind == "kit-bin":
            ok = (REPO / "images/devkit/bin" / name).is_file()
        elif kind == "app-root":
            # The recipe's base, followed through the pinned RPM image when it starts FROM it.
            ok = re.fullmatch(r"registry\.access\.redhat\.com/ubi9/python-314-minimal@sha256:[0-9a-f]{64}",
                              devkit_key.kit_base(REPO)) is not None
        else:
            ok = False
        if not ok:
            absent.append(f"{name}: {provider}")
    assert absent == [], "the kit image does not provide these gap-script commands"
    # The agents' tools: each from a pin the agent-tools stage installs, none also a gap-script command.
    installer = INSTALLER.read_text(encoding="utf-8")
    for name, provider in sorted(kitcmd.AGENT_COMMANDS.items()):
        kind, _, pin = provider.partition(":")
        fields = li.read_pin(REPO, f"images/devkit/agents/{pin}-pin.txt")
        installs = {pin, *(item.split("=")[0] for item in fields.get("binaries-also", "").split())}
        assert kind == "tool" and f'"{pin}-pin.txt", "{pin}"' in installer and name in installs, name
    assert set(kitcmd.AGENT_COMMANDS).isdisjoint(kitcmd.KIT_COMMANDS)
    assert "sg" not in kitcmd.AGENT_COMMANDS and '"sg"' not in installer.split("\nPINS = ", 1)[1].split("\n\n")[0]
    # cmp and diff come from diffutils, which the recipe installs by exact NEVRA.
    assert "diffutils-0:3.7-12.el9.x86_64" in (li.kit_rpm_lines(REPO) or [])


def test_command_scan_reads_command_positions_and_skips_data(tmp_path):
    """The scan's own contract on a script with every construct the gap scripts use."""
    script = tmp_path / "s.sh"
    script.write_text(
        "#!/bin/sh\n"
        "# a comment naming `notacmd1` and $(notacmd2)\n"
        "set -eu\n"
        "helper() { alpha \"$1\"; }\n"
        "X=$(beta -x | gamma) Y=\"${Z:-not acmd3}\" delta --flag\n"
        "N=$((N + 1))\n"
        "if epsilon; then zeta; elif ! eta; then :; else theta; fi\n"
        "case \"$1\" in\n"
        "    patone|pattwo) iota ;;\n"
        "    *) kappa\n"
        "        ;;\n"
        "esac\n"
        "case \"$2\" in patthree) echo '==> quoted, no redirection' ;;\n"
        "    patfour|patfive) omega ;; esac\n"
        "for t in lambda mu; do command -v \"$t\" >/dev/null || exit 1; done\n"
        "command -v nu >/dev/null\n"
        "env -u GIT_DIR xi --arg\n"
        "omicron 2>/dev/null </dev/null && pi || rho\n"
        "printf '%s' \"$(sigma \"$(tau)\")\" `upsilon`\n"
        "cat <<'EOF' | phi\n"
        "heredocword --not-a-command\n"
        "EOF\n"
        "find . -print0 | xargs -0 chi\n"
        "exec psi \"$@\"\n"
        "helper x\n",
        encoding="utf-8")
    assert kitcmd.scan(script) - kitcmd.defined_functions([script]) == {
        "alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "kappa", "lambda", "mu",
        "nu", "env", "xi", "omicron", "pi", "rho", "sigma", "tau", "upsilon", "cat", "phi", "find", "xargs",
        "chi", "psi", "omega"}
    assert kitcmd.interpreter(script) == {"sh"}
