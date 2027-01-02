"""One access label per document, read from `access-labels.conf` in the corpus root and stored on
every chunk (docs/ingest.md#access-labels). A label protects nothing until the site's file says who
may read which (docs/deploy.md#manual-access).

Not a rule module: `payload.point_payload` stores the default, and `apply` is the only writer of
any other label, on a build that is not sealed yet.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from qdrant_client import models

from rosetta.ingest.payload import DEFAULT_ACCESS_LABEL
from rosetta.ports import QdrantPoints, QdrantReader

log = logging.getLogger("ingest")

FILE_NAME = "access-labels.conf"
FIELD = "access_label"
_LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,31}", re.ASCII)


class AccessLabelsError(RuntimeError):
    """The labels file or its use is refused; nothing was written."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"access_labels_refused: {FILE_NAME}: {reason}")


@dataclass(frozen=True)
class AccessLabels:
    """The label of every walked document, by the SHA-256 of its bytes. `present` is whether the
    corpus root has the file: an empty file is present and labels nothing."""

    present: bool = False
    by_sha: dict[str, str] = field(default_factory=dict)

    def groups(self) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for sha, label in sorted(self.by_sha.items()):
            found.setdefault(label, []).append(sha)
        return dict(sorted(found.items()))


def _listed_folder(src: Path, line: str, number: int) -> PurePosixPath:
    folder = PurePosixPath(line)
    if folder.is_absolute() or not folder.parts or ".." in folder.parts:
        raise AccessLabelsError(f"line {number}: a folder is written relative to the corpus root")
    here = src
    for part in folder.parts:
        # The names as the directory lists them: a file system that ignores case would accept a
        # spelling the walk never produces. A link is no folder of the corpus: the walk skips it.
        with os.scandir(here) as entries:
            if not any(e.name == part and e.is_dir(follow_symlinks=False) for e in entries):
                raise AccessLabelsError(f"line {number}: no such folder in the corpus: {line}")
        here = here / part
    return folder


@dataclass(frozen=True)
class _File:
    """The file's labels, its folders with their label, and each folder's line number."""

    names: set[str]
    folders: dict[PurePosixPath, str]
    lines: dict[PurePosixPath, int]


def _read_file(src: Path) -> _File | None:
    """The checked labels file, or None without one."""
    path = src / FILE_NAME
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise AccessLabelsError("must be a plain file")
    if not path.exists():
        return None
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise AccessLabelsError("cannot be read as UTF-8 text") from exc
    folders: dict[PurePosixPath, str] = {}
    at: dict[PurePosixPath, int] = {}
    names: set[str] = set()
    label: str | None = None
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            label = line[1:-1]
            if not line.endswith("]") or not _LABEL.fullmatch(label):
                raise AccessLabelsError(
                    f"line {number}: a label is [name], 1 to 32 of a-z, 0-9 and -, not starting with -")
            if label in names:
                raise AccessLabelsError(f"line {number}: label {label} is written twice")
            names.add(label)
            continue
        if label is None:
            raise AccessLabelsError(f"line {number}: a folder stands before the first [label]")
        folder = _listed_folder(src, line, number)
        if folder in folders:
            raise AccessLabelsError(f"line {number}: folder {line} is written twice")
        folders[folder] = label
        at[folder] = number
    return _File(names, folders, at)


def read(
    src: Path, entries: Iterable[tuple[str, str]], *, unread: Iterable[str] = (), partial: bool = False
) -> AccessLabels:
    """The label of each walked (path, sha256): the deepest listed folder above it decides, else
    the default. Byte-identical copies are one document, so they must agree. A listed folder with
    no document below it, whoever's line takes that document, is refused: its documents moved away
    and would become the default in silence. `unread` are walked documents without a digest;
    `partial` says the walk was cut short, so an empty folder proves nothing."""
    listed = _read_file(src)
    folders = listed.folders if listed is not None else {}

    def relative(path_str: str) -> PurePosixPath:
        return PurePosixPath(Path(path_str).relative_to(src).as_posix())

    by_sha: dict[str, str] = {}
    first: dict[str, PurePosixPath] = {}
    held = {up for path_str in unread for up in relative(path_str).parents}
    for path_str, sha in entries:
        rel = relative(path_str)
        held.update(rel.parents)
        label = next((folders[up] for up in rel.parents if up in folders), DEFAULT_ACCESS_LABEL)
        if by_sha.setdefault(sha, label) != label:
            raise AccessLabelsError(
                f"identical files under two labels: {first[sha]} and {rel}; keep one, or give both one label")
        first.setdefault(sha, rel)
    if listed is not None and not partial:
        for folder, number in listed.lines.items():
            if folder not in held:
                raise AccessLabelsError(
                    f"line {number}: folder {folder} holds no document: remove the line or correct the folder")
    labels = AccessLabels(listed is not None, by_sha)
    # Every label of the file, also one no document has.
    counts = {**dict.fromkeys(listed.names if listed is not None else (), 0), **Counter(by_sha.values())}
    log.info(json.dumps({"action": "access_labels", "file": "present" if labels.present else "absent",
                         "documents": dict(sorted(counts.items()))}))
    return labels


def _condition(key: str, values: list[str]) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchAny(any=values))


def _differs(client: QdrantReader, collection: str, label: str, shas: list[str]) -> list[models.Record]:
    """A chunk of one of these documents without `label`, with the label it has; empty when none is."""
    points, _ = client.scroll(
        collection,
        scroll_filter=models.Filter(must=[_condition("sha256", shas)], must_not=[_condition(FIELD, [label])]),
        limit=1,
        with_payload=[FIELD],
    )
    return points


def differ(client: QdrantReader, collection: str, labels: AccessLabels) -> bool:
    """Whether a walked document has a chunk in `collection` without the label it has now."""
    return any(_differs(client, collection, label, shas) for label, shas in labels.groups().items())


def replaced(client: QdrantReader, live: str, labels: AccessLabels) -> dict[str, dict[str, str | None]]:
    """The label's field as `live` holds it for each walked document that has another label now, by
    the document's SHA-256; None for chunks written before the field."""
    held: dict[str, dict[str, str | None]] = {}
    for label, shas in labels.groups().items():
        if _differs(client, live, label, shas):
            for sha in shas:
                for point in _differs(client, live, label, [sha]):
                    held[sha] = {FIELD: (point.payload or {}).get(FIELD)}
    return held


def require_file(client: QdrantReader, live: str, labels: AccessLabels) -> None:
    """Refuse a corpus that lost its file while `live` holds labels: every document would become
    readable by everyone in silence. A generation written before the field holds none."""
    if labels.present:
        return
    points, _ = client.scroll(
        live, scroll_filter=models.Filter(must_not=[_condition(FIELD, [DEFAULT_ACCESS_LABEL])]),
        limit=1, with_payload=[FIELD],
    )
    if points and (points[0].payload or {}).get(FIELD) is not None:
        raise AccessLabelsError(
            "is missing from the corpus root, and the serving generation holds labelled documents. Put it "
            f"back; an empty file gives every document the label {DEFAULT_ACCESS_LABEL}")


def apply(client: QdrantPoints, collection: str, labels: AccessLabels) -> int:
    """Set the label of every walked document that has a chunk without it, one document per
    request; returns how many. It returns only when the store shows no difference."""
    changed = 0
    for label, shas in labels.groups().items():
        if not _differs(client, collection, label, shas):
            continue
        for sha in shas:
            if _differs(client, collection, label, [sha]):
                client.set_payload(
                    collection, payload={FIELD: label},
                    points=models.Filter(must=[_condition("sha256", [sha])]), wait=True,
                )
                changed += 1
        if _differs(client, collection, label, shas):
            raise RuntimeError(f"an access label did not read back from {collection!r}; run again")
    return changed
