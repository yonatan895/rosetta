"""The access labels file (docs/ingest.md#access-labels): what it refuses, and the store questions
against the pinned client's own filter semantics. Publication is in test_ingest_publish.py."""

from __future__ import annotations

from pathlib import Path

import pytest
from qdrant_client import QdrantClient, models

from rosetta.ingest import access_labels
from rosetta.ingest.access_labels import AccessLabels, AccessLabelsError


def _corpus(root: Path) -> list[tuple[str, str]]:
    (root / "First" / "inner").mkdir(parents=True)
    (root / "empty" / "below").mkdir(parents=True)
    (root / "Second").mkdir()
    (root / "linked").symlink_to(root / "First", target_is_directory=True)
    return [(str(root / "First" / "a.pdf"), "a" * 64), (str(root / "First" / "inner" / "b.pdf"), "b" * 64),
            (str(root / "c.pdf"), "a" * 64), (str(root / "Second" / "a.pdf"), "a" * 64)]


@pytest.mark.parametrize(("text", "reason"), [
    (b"[one]\nmissing\n", "line 2: no such folder"),
    (b"[one]\nfirst\n", "line 2: no such folder"),
    (b"[one]\nlinked\n", "line 2: no such folder"),
    (b"[one]\n/First\n", "line 2: a folder is written relative"),
    (b"[one]\nFirst/../First\n", "line 2: a folder is written relative"),
    (b"[One]\nFirst\n", "line 1: a label is"),
    (b"First\n[one]\n", "line 1: a folder stands before"),
    (b"[one]\nFirst\n[one]\nFirst/inner\n", "line 3: label one is written twice"),
    (b"[one]\nFirst\n[two]\nFirst/\n", "line 4: folder First/ is written twice"),
    (b"[one]\nFirst/inner\nempty\n",
     "line 3: folder empty holds no document: remove the line or correct the folder"),
    (b"[one]\nF\xefrst\n", "cannot be read as UTF-8"),
    (b"[one]\nFirst\n", "identical files under two labels: First/a.pdf and c.pdf"),
    (b"[one]\nSecond\n", "identical files under two labels: First/a.pdf and Second/a.pdf"),
], ids=["unknown", "other-case", "link", "absolute", "parent", "label-form", "no-label", "label-twice",
        "folder-twice", "no-document", "encoding", "copies", "copies-the-first-without-a-line"])
def test_a_labels_file_that_could_mislabel_is_refused(tmp_path, text, reason):
    entries = _corpus(tmp_path)
    (tmp_path / access_labels.FILE_NAME).write_bytes(text)
    with pytest.raises(AccessLabelsError, match="access_labels_refused") as refused:
        access_labels.read(tmp_path, entries)
    assert reason in str(refused.value)


def test_a_labels_file_that_is_a_link_is_refused(tmp_path):
    """Dangling, it would otherwise read as absent."""
    (tmp_path / access_labels.FILE_NAME).symlink_to(tmp_path / "elsewhere")
    with pytest.raises(AccessLabelsError, match="must be a plain file"):
        access_labels.read(tmp_path, [])


def test_an_unreadable_document_still_fills_its_folder(tmp_path):
    """A dry run reports the unreadable file itself; the folder's line is right."""
    path, _ = _corpus(tmp_path)[0]
    (tmp_path / access_labels.FILE_NAME).write_text("[one]\nFirst\n")
    assert access_labels.read(tmp_path, [], unread=[path]).by_sha == {}


def test_the_store_questions_hold_on_the_clients_own_filters(monkeypatch):
    """A chunk without the field differs from every label and is set like any other; a
    generation written before the field holds no labels, so a missing file is accepted over it."""
    client = QdrantClient(":memory:")
    client.create_collection("c", vectors_config=models.VectorParams(size=1, distance=models.Distance.COSINE))
    client.upsert("c", points=[
        models.PointStruct(id=n, vector=[1.0], payload={"sha256": sha * 64, "text": f"t{n}"})
        for n, sha in enumerate("aab")])
    absent = AccessLabels()
    access_labels.require_file(client, "c", absent)
    labels = AccessLabels(True, {"a" * 64: "one", "b" * 64: "everyone"})
    assert access_labels.differ(client, "c", labels)
    assert access_labels.apply(client, "c", labels) == 2
    assert not access_labels.differ(client, "c", labels)
    assert [p.payload for p in client.retrieve("c", [0, 1, 2])] == [
        {"sha256": "a" * 64, "text": "t0", "access_label": "one"},
        {"sha256": "a" * 64, "text": "t1", "access_label": "one"},
        {"sha256": "b" * 64, "text": "t2", "access_label": "everyone"}]
    with pytest.raises(AccessLabelsError, match="is missing"):
        access_labels.require_file(client, "c", absent)
    monkeypatch.setattr(client, "set_payload", lambda *_a, **_k: None)
    with pytest.raises(RuntimeError, match="did not read back"):
        access_labels.apply(client, "c", AccessLabels(True, {"a" * 64: "two"}))
