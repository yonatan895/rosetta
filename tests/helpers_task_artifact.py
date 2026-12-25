"""Actual pinned host tool fixture: provisioned explicitly, never downloaded by tests."""

import io
import os
import shutil
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

import pytest

from tests.helpers_airgap import REPO, sha256_bytes

TASK_ASSET = "task_linux_amd64.tar.gz"
TASK_SHA256 = "a54a408f6861ff921f6e87774180db31bacd8c1e7c944ca696db9fea49a82fc7"
TASK_BINARY_SHA256 = "48fc3727244d39e0fe04f99c512d0a6eaabf12be376828d96ad1545054523aeb"
TASK_LICENSE_SHA256 = "ae22882adc54d4c2cec2bb1ce5e0b252c7f3344efd55c72144738e8fcc89509b"


# Where the archive is not provisioned (a coding worker's container) its tests skip with this fixed
# reason; TASK_CONTRACTS_REQUIRE_RUNNER=1 (the CI unit lanes and qa:local) keeps that a failure.
NOT_PROVISIONED = "the pinned Task archive is not provisioned here (sh scripts/tools/install-task.sh)"


def task_archive() -> Path:
    archive = Path(os.environ.get("AIRGAP_TASK_ARCHIVE", REPO / ".tools/cache" / TASK_ASSET))
    if not archive.is_file() and os.environ.get("TASK_CONTRACTS_REQUIRE_RUNNER") != "1":
        pytest.skip(NOT_PROVISIONED)
    assert archive.is_file(), "Provision actual Task archive with sh scripts/tools/install-task.sh before this required artifact lane"
    assert sha256_bytes(archive.read_bytes()) == TASK_SHA256
    return archive


def copy_task_tools(repo: Path) -> None:
    (repo / "scripts/tools").mkdir(parents=True, exist_ok=True)
    for name in ("task-pin.txt", "task-artifact.sh", "install-task.sh"):
        shutil.copy(REPO / "scripts/tools" / name, repo / "scripts/tools" / name)


def task_members() -> dict[str, bytes]:
    archive = task_archive()
    with tarfile.open(archive) as tf:
        license_file = tf.extractfile("LICENSE")
        assert license_file is not None
        license_bytes = license_file.read()
    return {
        TASK_ASSET: archive.read_bytes(),
        "task-pin.txt": (REPO / "scripts/tools/task-pin.txt").read_bytes(),
        "task-LICENSE": license_bytes,
    }


def task_manifest() -> str:
    return (
        "task_version: v3.53.1\ntask_platform: linux-amd64\n"
        f"task_asset: {TASK_ASSET}\ntask_sha256: {TASK_SHA256}\n"
        f"task_binary_sha256: {TASK_BINARY_SHA256}\n"
        f"task_license_sha256: {TASK_LICENSE_SHA256}\n"
    )


@contextmanager
def small_task(harness: ModuleType) -> Iterator[None]:
    """For tests of something else: the bundles and repositories that `harness` (a test module)
    makes carry a script of a few bytes under a pin of its own instead of the Task archive.
    Unpacking and hashing the real one is a third of a release import."""
    script, licence, packed = b"#!/bin/sh\necho 3.53.1\n", b"licence\n", io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as archive:
        for name, data in (("task", script), ("LICENSE", licence)):
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(data), 0o755
            archive.addfile(member, io.BytesIO(data))

    def own_pin(text: str) -> str:
        for real, data in ((TASK_SHA256, packed.getvalue()), (TASK_BINARY_SHA256, script), (TASK_LICENSE_SHA256, licence)):
            text = text.replace(real, sha256_bytes(data))
        return text

    pin = own_pin((REPO / "scripts/tools/task-pin.txt").read_text())

    def copy_tools(repo: Path) -> None:
        copy_task_tools(repo)
        (repo / "scripts/tools/task-pin.txt").write_text(pin)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(harness, "copy_task_tools", copy_tools)
        patch.setattr(harness, "task_manifest", lambda: own_pin(task_manifest()))
        patch.setattr(harness, "_task_members", lambda: {
            TASK_ASSET: packed.getvalue(), "task-pin.txt": pin.encode(), "task-LICENSE": licence})
        yield
