#!/usr/bin/env python3
"""The committed charts as one oci-archive, which Argo CD reads from the site registry (ADR-0016 P3).

  git archive --format=tar <commit> charts | python3 -I charts_image.py > charts-image.tar

One layer: charts/rosetta, the Qdrant values files, and the vendored Qdrant chart unpacked from its
archive to charts/qdrant. The bytes depend on the commit's files alone (no clock, no owner, no
compression library), so whoever holds the commit can build the same digest again. Standard library only."""
from __future__ import annotations

import hashlib
import io
import json
import struct
import sys
import tarfile
import zlib
from pathlib import PurePosixPath

MEMBER = "charts-image.tar"
MANIFEST_TYPE = "application/vnd.oci.image.manifest.v1+json"
CONFIG_TYPE = "application/vnd.oci.image.config.v1+json"
LAYER_TYPE = "application/vnd.oci.image.layer.v1.tar+gzip"


class ChartsError(ValueError):
    """The input is not the committed charts tree."""


def _files(raw: bytes) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        for item in archive:
            path = PurePosixPath(item.name)
            if item.isdir():
                continue
            if not item.isfile() or path.is_absolute() or ".." in path.parts or str(path) in out:
                raise ChartsError(f"not a plain file once in the tree: {item.name}")
            out[str(path)] = archive.extractfile(item).read()  # type: ignore[union-attr]
    return out


def _tar(files: dict[str, bytes], directories: tuple[str, ...] = ()) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name in directories:
            item = tarfile.TarInfo(name)
            item.type, item.mode = tarfile.DIRTYPE, 0o755
            archive.addfile(item)
        for name in sorted(files):
            item = tarfile.TarInfo(name)
            item.size, item.mode = len(files[name]), 0o644
            archive.addfile(item, io.BytesIO(files[name]))
    return raw.getvalue()


def _gzip_stored(raw: bytes) -> bytes:
    """gzip without compression, written here: a compressor's output can change with its version,
    and a registry client may only keep a digest when the layer is already gzip."""
    out = bytearray(b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff")
    for at in range(0, len(raw), 65535):
        block = raw[at:at + 65535]
        out += struct.pack("<BHH", at + 65535 >= len(raw), len(block), len(block) ^ 0xFFFF) + block
    return bytes(out) + struct.pack("<II", zlib.crc32(raw), len(raw))


def _descriptor(media_type: str, blob: bytes) -> dict[str, object]:
    return {"mediaType": media_type, "digest": "sha256:" + hashlib.sha256(blob).hexdigest(), "size": len(blob)}


def build(charts_tar: bytes) -> bytes:
    """The oci-archive of the charts in `git archive <commit> charts`."""
    files = _files(charts_tar)
    vendored = [name for name in files if name.startswith("charts/qdrant-") and name.endswith(".tgz")]
    if len(vendored) != 1:
        raise ChartsError("the tree must hold exactly one charts/qdrant-*.tgz")
    layer_files = {name: data for name, data in files.items()
                   if name.startswith("charts/rosetta/") or name.endswith(".values.yaml")}
    layer_files |= {f"charts/{name}": data for name, data in _files(files[vendored[0]]).items()}
    if not {"charts/qdrant", "charts/rosetta"} <= {name.removesuffix("/Chart.yaml") for name in layer_files}:
        raise ChartsError("the tree must hold the chart rosetta, and its vendored archive the chart qdrant")
    layer_tar = _tar(layer_files)
    layer = _gzip_stored(layer_tar)

    def dump(value: object) -> bytes:
        return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()

    config = dump({"architecture": "amd64", "os": "linux", "config": {}, "rootfs": {
        "type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer_tar).hexdigest()]}})
    manifest = dump({"schemaVersion": 2, "mediaType": MANIFEST_TYPE, "config": _descriptor(CONFIG_TYPE, config),
                     "layers": [_descriptor(LAYER_TYPE, layer)]})
    blobs = {"blobs/sha256/" + hashlib.sha256(blob).hexdigest(): blob for blob in (config, layer, manifest)}
    # skopeo gives a directory the archive does not name to root, which fails for any other user.
    return _tar({"oci-layout": dump({"imageLayoutVersion": "1.0.0"}), **blobs,
                 "index.json": dump({"schemaVersion": 2, "manifests": [_descriptor(MANIFEST_TYPE, manifest)]})},
                directories=("blobs", "blobs/sha256"))


def main() -> int:
    try:
        archive = build(sys.stdin.buffer.read())
    except (ChartsError, tarfile.TarError, OSError) as exc:
        print(f"FAIL: cannot build the charts artifact: {exc}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(archive)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
