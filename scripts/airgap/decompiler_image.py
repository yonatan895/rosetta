#!/usr/bin/env python3
"""The tag of the decompiler's image: it names the sources that the image is built from.

  decompiler_image.py            print the tag, src- and 16 digits

The image changes seldom and is large. With a tag of its own sources, and not of the commit, a release that did not touch
them finds the image where it is: it is built once, and a transfer may leave it out when the site's registry holds it.
The workflow that builds it and the scripts that load, deploy and prove it read the tag here. Standard library only."""

from __future__ import annotations

import functools
import hashlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
# All that images/decompiler/Containerfile copies, and that file itself, which pins its base image.
SOURCES = ("images/decompiler", "src/rosetta/decompiler")


@functools.lru_cache(maxsize=4)
def tag(repo: Path = REPO) -> str:
    digest = hashlib.sha256()
    for file in sorted(file for source in SOURCES for file in (repo / source).rglob("*")):
        if file.is_file() and "__pycache__" not in file.parts and file.suffix != ".pyc":
            digest.update(f"{file.relative_to(repo).as_posix()}\0{hashlib.sha256(file.read_bytes()).hexdigest()}\n".encode())
    return f"src-{digest.hexdigest()[:16]}"


if __name__ == "__main__":
    print(tag())
