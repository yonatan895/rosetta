"""Alias-publication regressions.

Ingest swaps the alias to a versioned staging generation only after every
document verifies; PublishFake models alias + snapshot semantics.
"""

from __future__ import annotations

import json
import os
import pickle
import re
import shutil
import threading
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from qdrant_client import models

from rosetta.config import Settings
from rosetta.ingest.publish import (
    corpus_fingerprint,
    generation_fingerprint,
    staging_name_for,
    verify_all_complete,
    verify_staging_distribution,
    verify_staging_placement,
)
from tests.helpers_ingest_local import PointStore, build_attempt, parsed_doc
from tests.helpers_ingest_local import settings as _settings

ALIAS = "mainframe_manuals"


@pytest.fixture(autouse=True)
def _parse_in_threads(monkeypatch):
    """Parse in threads: a spawned pool costs ~0.9 s per `run_ingest.main`;
    tests/test_run_ingest.py and tests/test_ingest_robustness.py cover it."""
    from concurrent.futures import ThreadPoolExecutor

    from rosetta.ingest import run_ingest

    monkeypatch.setattr(
        run_ingest, "ProcessPoolExecutor",
        lambda max_workers, mp_context, **_: ThreadPoolExecutor(max_workers=max_workers),
    )


class PublishFake(PointStore):

    def __init__(self, dim: int = 256):
        super().__init__(dim, exists=False)
        self.snapshots: dict[str, dict[str, list]] = {}
        self.fail_swap: str | None = None  # "raise" | "reject"
        self.fail_snapshot = False
        self.fail_recover = False
        self.drop_recovered = 0
        self._snap_counter = 0
        self.alias_calls: list[list] = []

    # -- aliases ------------------------------------------------------
    def update_collection_aliases(self, ops):
        self.alias_calls.append(list(ops))
        if self.fail_swap == "raise":
            raise RuntimeError("injected swap failure")
        if self.fail_swap == "reject":
            return False
        staged: list[tuple] = []
        for op in ops:
            delete = getattr(op, "delete_alias", None)
            create = getattr(op, "create_alias", None)
            if delete is not None:
                if delete.alias_name not in self.aliases:
                    raise RuntimeError(f"alias {delete.alias_name!r} missing")
                staged.append(("delete", delete.alias_name))
            elif create is not None:
                staged.append(("create", create.alias_name, create.collection_name))
            else:
                raise AssertionError(f"unexpected alias op: {op!r}")
        for item in staged:  # atomic: validated first, applied after
            if item[0] == "delete":
                del self.aliases[item[1]]
            else:
                self.aliases[item[1]] = item[2]
        return True

    # -- snapshots -----------------------------------------------------
    def create_snapshot(self, collection, *, wait=True):
        if self.fail_snapshot:
            raise RuntimeError("injected snapshot failure")
        self._snap_counter += 1
        name = f"{collection}-snap{self._snap_counter}.snapshot"
        self.snapshots.setdefault(collection, {})[name] = list(self.collections[collection])
        return SimpleNamespace(name=name)

    def recover_snapshot(self, collection, location, *, priority=None, wait=True):
        if self.fail_recover:
            raise RuntimeError("injected recover failure")
        parts = location.split("/")
        src, snap = parts[-2], parts[-1]
        points = list(self.snapshots[src][snap])
        if self.drop_recovered:
            points = points[self.drop_recovered :]
        self.collections[collection] = points
        return True

    def list_snapshots(self, collection):
        return [SimpleNamespace(name=name, size=100, creation_time=None, checksum=None)
                for name in self.snapshots.get(collection, {})]

    def delete_snapshot(self, collection, name, *, wait=True):
        return self.snapshots[collection].pop(name, None) is not None

    def get_collections(self):
        return SimpleNamespace(collections=[SimpleNamespace(name=name) for name in self.collections])

    def alias_target_points(self, alias):
        return list(self.collections.get(self.aliases.get(alias, ""), []))


def as_peer(fake):
    """`fake` as the only node of a server, as the generations commands ask it."""
    from rosetta.ports import QdrantGenerationAdmin

    peer = SimpleNamespace(**{name: getattr(fake, name, pytest.fail) for name in QdrantGenerationAdmin.__protocol_attrs__})
    peer.cluster_status = lambda: SimpleNamespace(status="disabled")
    return peer


def _publish_env(monkeypatch):
    monkeypatch.delenv("DENSE_QUANTIZATION", raising=False)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.delenv("DENSE_DIM", raising=False)


@cache
def _manual(doc_id: str, title: str) -> bytes:
    """Three pages with an outline, each its own passage; the bytes are made once per process, and are the same in
    each: the ids of the points follow from them, and with them the shard that a test expects a point in."""
    with pymupdf.open() as doc:
        for text in (f"{title}\nz/OS V9R9\n{doc_id}\n\nThis fixture was generated for tests.",
                     "Chapter 1 System parameters\n\nThe synthetic LFAREA parameter sizes the lookaside facility.",
                     "Chapter 2 Operator commands\n\nThe synthetic IOSCMDS command lists the invented devices."):
            doc.new_page().insert_textbox(pymupdf.Rect(72, 72, 523, 752), text, fontsize=11)
        doc.set_toc([[1, "Chapter 1 System parameters", 2], [1, "Chapter 2 Operator commands", 3]])
        doc.set_metadata({"title": title})
        return doc.tobytes(no_new_id=True)


def _make_manual(path: Path, doc_id: str = "SA22-0000-00", title: str = "Synthetic Reference") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_manual(doc_id, title))
    return path


def _build_doc(directory: Path, stem: str) -> Path:
    return _make_manual(directory / f"{stem}.pdf", title=f"Synthetic Reference {stem}")


def _run_main(monkeypatch, corpus: Path, progress: Path, *extra: str) -> int:
    from rosetta.ingest import run_ingest

    return run_ingest.main(
        ["--src", str(corpus), "--progress", str(progress), "--workers", "1", *extra]
    )


def _fresh_publish(tmp_path, monkeypatch, store=None):
    """Publication harness: hash env, storage double, empty corpus, inventory
    path. Returns (fake, corpus, progress); a test may pre-seed the store."""
    from rosetta.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = store if store is not None else PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir(parents=True)
    return fake, corpus, tmp_path / "inv.jsonl"


def _gen_collections(fake: PublishFake) -> list[str]:
    return sorted(n for n in fake.collections if "__gen" in n and not n.endswith("__completions"))


def _first_run(tmp_path, monkeypatch, documents, store, rules, work):
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=store)
    progress = tmp_path / work / progress.name
    progress.parent.mkdir(exist_ok=True)
    for stem, doc_id in documents:
        _build_doc_with_id(corpus, stem, doc_id)
    with monkeypatch.context() as patched:
        if rules is not None:
            _rules(patched, rules)
        assert _run_main(monkeypatch, corpus, progress) == 0
    return fake, corpus, progress


@pytest.fixture
def tmp_path(tmp_path_factory):
    """One place for all tests of this file, empty at the start of each: the paths of a corpus are part
    of its fingerprint, so only there is the copy of a first run what the next run left behind."""
    place = tmp_path_factory.getbasetemp() / "publication"
    shutil.rmtree(place, ignore_errors=True)
    place.mkdir()
    return place


_FIRST_RUNS: dict = {}


def _published(tmp_path, monkeypatch, *documents, store=PublishFake, rules=None, work="."):
    """What one ordinary run publishes from `documents` (stem, id): the store double, the corpus and
    the work files. That run is made once per process, place and environment, then copied; a test that
    patched or wrote something before, or brings a store of its own, gets a run of its own."""
    from rosetta.ingest import run_ingest

    _publish_env(monkeypatch)
    patched = {name for _, name, _ in monkeypatch._setattr} - {"ProcessPoolExecutor", "AsyncQdrantClient"}
    if patched or not isinstance(store, type) or (tmp_path.exists() and any(tmp_path.iterdir())):
        return _first_run(tmp_path, monkeypatch, documents, store() if isinstance(store, type) else store, rules, work)
    environ = frozenset(pair for pair in os.environ.items() if pair[0] != "PYTEST_CURRENT_TEST")
    key = tmp_path, documents, store, rules, work, environ
    if key not in _FIRST_RUNS:
        with monkeypatch.context() as own:
            fake, _, _ = _first_run(tmp_path, own, documents, store(), rules, work)
        _FIRST_RUNS[key] = pickle.dumps(fake), {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    stored, files = _FIRST_RUNS[key]
    for path, data in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    fake = pickle.loads(stored)
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    return fake, tmp_path / "corpus", tmp_path / work / "inv.jsonl"


def _published_one(tmp_path, monkeypatch, store=PublishFake):
    return _published(tmp_path, monkeypatch, ("doc_a", DOC_A), store=store)


def _published_pair(tmp_path, monkeypatch, store=PublishFake, rules=None):
    return _published(tmp_path, monkeypatch, ("doc_a", DOC_A), ("doc_b", DOC_B), store=store, rules=rules)


def test_publish_lock_for_a_renamed_alias_also_takes_the_legacy_lock_and_refuses_legacy_state(tmp_path):
    """An older release locks `publish-<sanitized>.lock` and records
    `publish-<sanitized>.json`; the old writer is excluded by that lock. A charset
    alias keeps one lock file with its unchanged name."""
    import fcntl

    from rosetta.ingest.completion import acquire_publish_lock, release_run_lock

    progress = tmp_path / "inv.jsonl"
    legacy_lock = tmp_path / "publish-a_b.lock"
    with open(legacy_lock, "w") as old_holder:
        fcntl.flock(old_holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="another publish"):
            acquire_publish_lock(progress, "a b")
    handle = acquire_publish_lock(progress, "a b")
    with open(legacy_lock, "w") as other, pytest.raises(OSError):
        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    release_run_lock(handle)
    with open(legacy_lock, "w") as other:
        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    (tmp_path / "publish-a_b.json").write_text("{}")
    with pytest.raises(RuntimeError, match="legacy publish state"):
        acquire_publish_lock(progress, "a b")

    plain = tmp_path / "plain"
    plain_progress = plain / "inv.jsonl"
    release_run_lock(acquire_publish_lock(plain_progress, ALIAS))
    assert sorted(p.name for p in plain.glob("publish-*")) == [f"publish-{ALIAS}.lock"]


def test_aliases_that_sanitize_to_one_lock_name_do_not_share_publish_state(tmp_path):
    """`a b` and `a_b` sanitize to one lock stem yet get their own lock and sidecar; a
    plain alias keeps its existing file names."""
    from rosetta.ingest.completion import publish_lock_path
    from rosetta.ingest.publish import (
        publish_state_path,
        read_publish_state,
        write_publish_state,
    )

    progress = tmp_path / "inv.jsonl"
    assert publish_lock_path(progress, ALIAS) == tmp_path / f"publish-{ALIAS}.lock"
    assert publish_state_path(progress, ALIAS) == tmp_path / f"publish-{ALIAS}.json"
    assert publish_lock_path(progress, "a b") != publish_lock_path(progress, "a_b")
    assert publish_state_path(progress, "a b") != publish_state_path(progress, "a_b")
    write_publish_state(progress, build_attempt("a b", "staging-1", "g" * 16, "c" * 12))
    assert read_publish_state(progress, "a_b") is None
    assert read_publish_state(progress, "a b").staging == "staging-1"


# ---------------------------------------------------------------- naming
def test_publication_identity_addresses_distinct_generations():
    from rosetta.ingest.rules_version import extraction_rules_version

    name = staging_name_for(ALIAS, "a" * 16, "b" * 12)
    assert re.fullmatch(r"mainframe_manuals__gen[0-9a-f]{28}", name)
    assert staging_name_for(ALIAS, "a" * 16, "b" * 12) == name
    assert staging_name_for(ALIAS, "c" * 16, "b" * 12) != name

    entries = [("b.pdf", "1" * 64), ("a.pdf", "2" * 64)]
    assert corpus_fingerprint(entries) == corpus_fingerprint(list(reversed(entries)))
    assert corpus_fingerprint(entries) != corpus_fingerprint([("a.pdf", "2" * 64)])
    assert re.fullmatch(r"[0-9a-f]{12}", corpus_fingerprint(entries))

    settings = _settings()
    rules_v = extraction_rules_version()
    base = generation_fingerprint(settings, rules_v, "||")
    assert generation_fingerprint(settings, rules_v, "||") == base
    assert generation_fingerprint(settings, rules_v, "|Solaris|") != base
    assert generation_fingerprint(settings, "0" * 16, "||") != base
    # The operator revision addresses a distinct staging
    # generation, so a revision-only change can never reconverge live.
    assert generation_fingerprint(_settings(embed_model_revision="rev-2"), rules_v, "||") != base
    assert generation_fingerprint(_settings(dense_query_prefix="OTHER:"), rules_v, "||") == base


# ---------------------------------------------------------------- publish
def test_first_publish_creates_alias_and_clean_rerun_is_noop(tmp_path, monkeypatch):

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc(corpus, "SA22-0000-00_first")
    assert _run_main(monkeypatch, corpus, progress) == 0

    gens = _gen_collections(fake)
    assert len(gens) == 1, f"one staging generation expected, got {gens}"
    assert fake.aliases.get(ALIAS) == gens[0]
    assert gens[0] != ALIAS
    points = fake.alias_target_points(ALIAS)
    assert points, "alias must serve the published generation"
    assert {p.payload["doc_id"] for p in points} == {"SA22-0000-00"}
    assert f"{gens[0]}__completions" in fake.collections

    n_collections = len(fake.collections)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gens[0], "steady state must not flip the alias"
    assert len(fake.collections) == n_collections, "no new staging on a clean rerun"

    # A named staging generation is cloned from live, not rebuilt: live's
    # contract is re-keyed into the clone.
    from rosetta.ingest.publish import ensure_staging
    from rosetta.ingest.representation import read_manifest

    candidate = "mainframe_manuals__gen00112233445566778899"
    assert ensure_staging(fake, _settings(), _staging_settings(candidate), gens[0]) == "cloned"
    assert read_manifest(fake, f"{candidate}__completions") is not None


def test_refresh_publishes_new_generation_keeps_old_and_rolls_back(tmp_path, monkeypatch):
    from rosetta.ingest.qdrant_io import swap_alias_to
    from rosetta.ingest.representation import read_manifest

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc(corpus, "SA22-0000-00_first")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]

    _build_doc(corpus, "SA22-0000-01_second")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1, "changed corpus must address a new generation"
    live_docs = {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)}
    assert live_docs == {"SA22-0000-00", "SA22-0000-01"}
    assert gen1 in fake.collections
    assert {p.payload["doc_id"] for p in fake.collections[gen1]} == {"SA22-0000-00"}
    assert f"{gen1}__completions" in fake.collections
    # The new staging inherited live's contract through the clone + re-key:
    # the fake honors the real retrieve projection default,
    # so this passes only because rekey_manifest requests vectors explicitly.
    assert read_manifest(fake, f"{gen2}__completions") is not None

    # Operator rollback: re-point the alias at the kept previous generation.
    swap_alias_to(fake, _settings(), gen1, gen2)
    assert fake.aliases[ALIAS] == gen1
    assert {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)} == {"SA22-0000-00"}


def _staging_settings(collection: str) -> Settings:
    return _settings(qdrant_collection=collection)


def test_incomplete_staging_metadata_is_repaired_or_refused_never_published(tmp_path, monkeypatch):
    """A crash after the data clone or before the re-key is repaired by re-transferring
    live's contract; a source without its manifest vector fails loudly."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import ensure_staging
    from rosetta.ingest.representation import read_manifest

    class _NoVectorStore(PublishFake):
        omit_vectors = False

        def retrieve(self, collection, ids, *, with_payload=True, with_vectors=False):
            if not self.omit_vectors:
                return super().retrieve(collection, ids, with_payload=with_payload, with_vectors=with_vectors)
            wanted = {str(i) for i in ids}
            return [
                SimpleNamespace(id=p.id, payload=p.payload, vector=None)
                for p in self.collections.get(self._physical(collection), [])
                if str(p.id) in wanted
            ]

    _publish_env(monkeypatch)
    fake = _NoVectorStore()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc(corpus, "SA22-0000-00_first")
    assert _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl") == 0
    live = fake.aliases[ALIAS]
    live_points = list(fake.collections[live])
    live_completions = list(fake.collections[f"{live}__completions"])
    contract = read_manifest(fake, f"{live}__completions")
    assert contract is not None

    def assert_live_untouched():
        assert fake.aliases[ALIAS] == live, "preparation never moves the alias"
        assert fake.collections[live] == live_points, "live data untouched"
        assert fake.collections[f"{live}__completions"] == live_completions, "live metadata untouched"

    # Crash after the data clone but before the completions clone.
    staging = "mainframe_manuals__genDEADBEEF0123456789ab"
    fake.collections[staging] = list(live_points)
    assert ensure_staging(fake, _settings(), _staging_settings(staging), live) == "repaired"
    assert read_manifest(fake, f"{staging}__completions") == contract
    assert_live_untouched()

    # Metadata cloned but the re-key never ran: the copied manifest point still
    # carries the live id, so staging reads no manifest until it is re-keyed.
    staging = "mainframe_manuals__genFEDCBA9876543210abcd"
    fake.collections[staging] = list(live_points)
    fake.collections[f"{staging}__completions"] = list(live_completions)
    assert ensure_staging(fake, _settings(), _staging_settings(staging), live) == "repaired"
    assert read_manifest(fake, f"{staging}__completions") == contract
    assert_live_untouched()

    # A source that cannot yield its manifest vector fails preparation.
    fake.omit_vectors = True
    with pytest.raises(RuntimeError, match="staging metadata transfer failed"):
        ensure_staging(
            fake, _settings(), _staging_settings("mainframe_manuals__gen00112233445566778899"), live
        )
    assert_live_untouched()


def test_swap_rejection_raises_without_applying(monkeypatch):
    from rosetta.ingest import run_ingest
    from rosetta.ingest.qdrant_io import swap_alias_to

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    fake.collections["g1"] = []
    fake.aliases[ALIAS] = "g1"
    fake.fail_swap = "reject"
    with pytest.raises(RuntimeError, match="rejected"):
        swap_alias_to(fake, _settings(), "g2", "g1")
    assert fake.aliases[ALIAS] == "g1"


def test_swap_refuses_when_the_alias_left_its_predecessor(monkeypatch):
    """The alias is re-read right before the atomic call; no alias operation is sent."""
    from rosetta.ingest.qdrant_io import swap_alias_to

    fake = PublishFake()
    for name in ("g1", "g2", "g3"):
        fake.collections[name] = []
    fake.aliases[ALIAS] = "g3"
    with pytest.raises(RuntimeError, match="moved during publication"):
        swap_alias_to(fake, _settings(), "g2", "g1")
    with pytest.raises(RuntimeError, match="moved during publication"):
        swap_alias_to(fake, _settings(), "g2", None)
    assert fake.aliases[ALIAS] == "g3"
    assert fake.alias_calls == []




class _CreateRejectingFake(PublishFake):
    """Rejects, atomically per call like the server, any alias call that links
    `reject_target`; delete-only calls apply, so a split delete-then-create strands
    the alias."""

    reject_target = "g2"

    def update_collection_aliases(self, ops):
        for op in ops:
            create = getattr(op, "create_alias", None)
            if create is not None and create.collection_name == self.reject_target:
                self.alias_calls.append(list(ops))
                raise RuntimeError("injected create-half rejection")
        return super().update_collection_aliases(ops)


def test_alias_swap_is_one_atomic_call_old_alias_serves_when_create_is_rejected(monkeypatch):
    """Delete+create ride one alias call; refusing the create half
    leaves the previous generation serving, never a missing alias."""
    from rosetta.ingest.qdrant_io import swap_alias_to

    fake = _CreateRejectingFake()
    fake.collections["g1"] = []
    fake.collections["g2"] = []
    fake.aliases[ALIAS] = "g1"
    with pytest.raises(RuntimeError, match="create-half rejection"):
        swap_alias_to(fake, _settings(), "g2", "g1")
    assert fake.aliases.get(ALIAS) == "g1", "alias must still serve the old generation"
    assert len(fake.alias_calls) == 1
    kinds = sorted(
        "delete" if getattr(op, "delete_alias", None) is not None else "create"
        for op in fake.alias_calls[0]
    )
    assert kinds == ["create", "delete"], "delete and create travel in the same call"


def test_failed_safety_snapshot_refuses_cutover_and_keeps_old_alias(monkeypatch):
    """No alias operation is sent."""
    from rosetta.ingest.qdrant_io import swap_alias_to

    fake = PublishFake()
    fake.collections["g1"] = []
    fake.collections["g2"] = []
    fake.aliases[ALIAS] = "g1"
    fake.fail_snapshot = True
    with pytest.raises(RuntimeError, match="snapshot failure"):
        swap_alias_to(fake, _settings(), "g2", "g1")
    assert fake.aliases[ALIAS] == "g1"
    assert fake.alias_calls == [], "no alias operation after a failed snapshot"

    fake.fail_snapshot = False
    summary = swap_alias_to(fake, _settings(), "g2", "g1")
    assert fake.aliases[ALIAS] == "g2" and summary["safety_snapshot"]


@pytest.mark.parametrize("which", [0, 1])
def test_existing_immutable_build_alias_is_never_rebound(which):
    """Data and completions build aliases alike are refused before any write."""
    import uuid

    from rosetta.ingest.build import build_aliases
    from rosetta.ingest.qdrant_io import swap_alias_to

    build_id = str(uuid.uuid4())
    fake = PublishFake()
    for name in ("g1", "g2", "elsewhere"):
        fake.collections[name] = []
    fake.aliases[ALIAS] = "g1"
    victim = build_aliases(ALIAS, build_id)[which]
    fake.aliases[victim] = "elsewhere"
    with pytest.raises(RuntimeError, match="immutable build alias already exists"):
        swap_alias_to(fake, _settings(), "g2", "g1", build_id=build_id)
    assert fake.aliases[victim] == "elsewhere"
    assert fake.aliases[ALIAS] == "g1"
    assert fake.alias_calls == []
    assert fake.snapshots == {}, "refusal precedes the safety snapshot"


@pytest.mark.parametrize("case", ["limit", "empty-corpus", "revision-collision"])
def test_publish_refusals_precede_any_allocation(tmp_path, monkeypatch, case):
    fake, corpus, _progress = _fresh_publish(tmp_path, monkeypatch)
    extra: tuple[str, ...] = ()
    if case == "limit":
        _build_doc(corpus, "SA22-0000-00_first")
        extra, match = ("--limit", "1"), "refuses --limit"
    elif case == "empty-corpus":
        match = "empty corpus"
    else:
        # Two distinct byte-streams sharing one printed doc_id.
        for sub, title in (("a", "Edition one"), ("b", "Edition two")):
            (corpus / sub).mkdir()
            _make_manual(corpus / sub / "dup.pdf", doc_id="SA22-0000-00", title=title)
        match = "revision collision"
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl", *extra)
    assert fake.aliases == {}
    assert not any("__gen" in c for c in fake.collections)


def test_verify_failure_blocks_swap(tmp_path, monkeypatch):
    from rosetta.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    monkeypatch.setattr(run_ingest, "verify_all_complete", lambda *a, **k: ["ghost.pdf"])
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc(corpus, "SA22-0000-00_first")
    with pytest.raises(RuntimeError, match="alias untouched"):
        _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl")
    assert fake.aliases == {}, "unverified staging never swaps"


def test_verify_all_complete_matrix(monkeypatch):
    from rosetta.ingest import run_ingest
    from rosetta.ingest.identity import source_rev_key
    from rosetta.ingest.inventory import InventoryRecord
    from rosetta.ingest.representation import STATE_COMMITTED, write_manifest
    from rosetta.ingest.rules_version import extraction_rules_version
    from rosetta.ingest.run_ingest import _DocLocks, _upsert_one
    from tests.test_ingest_completion import _chunks, _vectors

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda s: fake)

    rules_v = extraction_rules_version()
    staging = _settings(qdrant_collection="stg", batch_size=16)
    write_manifest(fake, "stg__completions", staging, rules_v, state=STATE_COMMITTED)
    fake.collections["stg"] = []
    chunks = _chunks(doc_id="D1", n=3)
    _upsert_one(
        parsed_doc("D1", "a" * 64),
        chunks,
        _vectors(3),
        staging,
        locks := _DocLocks(),
        None,
        False,
        src_labels="||",
    )
    assert next(iter(locks._locks)).endswith("a" * 64)  # one lock for the same bytes, whatever their name

    inv: dict[str, InventoryRecord] = {
        "ok.pdf": InventoryRecord(
            path="ok.pdf",
            sha256="a" * 64,
            doc_id="D1",
            status="upserted",
            rules_version=rules_v,
            source_rev=source_rev_key("v", "p", "1", "a" * 64),
        ),
        "missing.pdf": InventoryRecord(
            path="missing.pdf",
            sha256="b" * 64,
            doc_id="D2",
            status="upserted",
            rules_version=rules_v,
        ),
        "stale.pdf": InventoryRecord(
            path="stale.pdf",
            sha256="c" * 64,
            doc_id="D1",
            status="upserted",
            rules_version="0" * 16,
        ),
        "err.pdf": InventoryRecord(
            path="err.pdf", sha256="d" * 64, doc_id="D3", status="error", rules_version=rules_v
        ),
        # Legacy record: matching content and generation, but no revision
        # stamp — publication cannot prove which revision, so it blocks.
        "legacy.pdf": InventoryRecord(
            path="legacy.pdf",
            sha256="a" * 64,
            doc_id="D1",
            status="upserted",
            rules_version=rules_v,
        ),
    }
    inv["unstored.pdf"] = InventoryRecord(
        path="unstored.pdf",
        sha256="f" * 64,
        doc_id="D4",
        status="upserted",
        rules_version=rules_v,
        source_rev=source_rev_key("v", "p", "1", "f" * 64),
    )
    problems = verify_all_complete(
        fake,
        staging,
        [
            ("unstored.pdf", "f" * 64),
            ("ok.pdf", "a" * 64),
            ("missing.pdf", "b" * 64),
            ("stale.pdf", "c" * 64),
            ("err.pdf", "d" * 64),
            ("ghost.pdf", "e" * 64),
            ("legacy.pdf", "a" * 64),
        ],
        inv,
        rules_v,
        "||",
    )
    assert sorted(problems) == [
        "err.pdf", "ghost.pdf", "legacy.pdf", "missing.pdf", "stale.pdf", "unstored.pdf",
    ]


def _seed_manifest_point(fake, staging, **payload):
    from rosetta.ingest.representation import manifest_point_id

    completions = f"{staging.qdrant_collection}__completions"
    fake.collections[completions] = [
        SimpleNamespace(id=manifest_point_id(completions), payload=payload)
    ]


@pytest.mark.parametrize(
    "case",
    ["missing", "wrong-record-type", "manifest-not-dict", "manifest-bad-schema", "state-not-string"],
)
def test_verify_all_complete_refuses_unreadable_manifest_on_populated_staging(case):
    from rosetta.ingest.representation import STATE_COMMITTED, build_manifest
    from rosetta.ingest.rules_version import extraction_rules_version

    fake = PublishFake()
    staging = _settings(qdrant_collection="stg-unreadable")
    rules_v = extraction_rules_version()
    good = build_manifest(staging, rules_v).model_dump(mode="json")
    record = {"record_type": "representation-manifest", "manifest": good, "state": STATE_COMMITTED}
    if case == "wrong-record-type":
        _seed_manifest_point(fake, staging, **{**record, "record_type": "completion-marker"})
    elif case == "manifest-not-dict":
        _seed_manifest_point(fake, staging, **{**record, "manifest": "not a dict"})
    elif case == "manifest-bad-schema":
        _seed_manifest_point(fake, staging, **{**record, "manifest": {"bad": "schema"}})
    elif case == "state-not-string":
        _seed_manifest_point(fake, staging, **{**record, "state": 123})
    problems = verify_all_complete(fake, staging, [("doc.pdf", "a" * 64)], {}, rules_v, "||")
    assert "stg-unreadable: missing or unreadable metadata manifest" in problems
    if case == "missing":
        # Empty bootstrap (no walked documents) is the one permitted absence.
        assert verify_all_complete(fake, staging, [], {}, rules_v, "||") == []


@pytest.mark.parametrize("state", ["pending", "COMMITTED"])
def test_verify_all_complete_refuses_a_non_committed_contract(state):
    """Publication certifies a committed generation, never an unfinished
    re-embed; the comparison is exact (no case folding), and
    the block holds even with nothing walked."""
    from rosetta.ingest.representation import write_manifest
    from rosetta.ingest.rules_version import extraction_rules_version

    rules_v = extraction_rules_version()
    fake = PublishFake()
    staging = _settings(qdrant_collection="stg-states")
    write_manifest(fake, "stg-states__completions", staging, rules_v, state=state)
    problems = verify_all_complete(fake, staging, [("doc.pdf", "a" * 64)], {}, rules_v, "||")
    assert f"stg-states: contract {state!r}" in problems
    assert verify_all_complete(fake, staging, [], {}, rules_v, "||") == [f"stg-states: contract {state!r}"]


@pytest.mark.parametrize(
    ("settings_kw", "manifest_kw", "fields"),
    [
        ({}, {"rules": "old_rules_v_1234"}, "extraction_rules"),
        (
            {"bm25_model": "bm25_v1", "bm25_weights_revision": "rev1"},
            {"bm25_model": "bm25_v2", "bm25_weights_revision": "rev2"},
            "sparse_model, sparse_weights_revision",
        ),
        (
            {"embed_mode": "vllm", "embed_model": "model-a", "embed_model_revision": "rev1", "dense_dim": 512},
            {"embed_model": "model-b", "dense_dim": 768, "rules": "other_rules_v"},
            "extraction_rules, embed_model, dense_dim",
        ),
    ],
)
def test_verify_all_complete_refuses_representation_drift(settings_kw, manifest_kw, fields):
    """The refusal names each drifted re-embed coordinate."""
    from rosetta.ingest.representation import write_manifest
    from rosetta.ingest.rules_version import extraction_rules_version

    rules_v = extraction_rules_version()
    fake = PublishFake()
    staging = _settings(qdrant_collection="stg-drift", **settings_kw)
    manifest_kw = dict(manifest_kw)
    rules = manifest_kw.pop("rules", rules_v)
    write_manifest(
        fake, "stg-drift__completions", staging.model_copy(update=manifest_kw), rules, state="committed"
    )
    problems = verify_all_complete(fake, staging, [("doc.pdf", "a" * 64)], {}, rules_v, "||")
    assert any(f"stg-drift: representation drift on {fields}" in p for p in problems)


def test_verify_all_complete_ignores_record_only_prefix_drift():
    from rosetta.ingest.representation import write_manifest
    from rosetta.ingest.rules_version import extraction_rules_version

    rules_v = extraction_rules_version()
    fake = PublishFake()
    staging = _settings(qdrant_collection="stg-record-only", dense_query_prefix="PREFIX_A: ")
    write_manifest(
        fake, "stg-record-only__completions",
        staging.model_copy(update={"dense_query_prefix": "PREFIX_B: "}), rules_v, state="committed",
    )
    assert verify_all_complete(fake, staging, [], {}, rules_v, "||") == []


def test_dangling_alias_publishes_fresh(tmp_path, monkeypatch):
    from rosetta.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    fake.aliases[ALIAS] = "ghost-collection"
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc(corpus, "SA22-0000-00_first")
    assert _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl") == 0
    gen = fake.aliases[ALIAS]
    assert gen != "ghost-collection" and gen in fake.collections
    assert {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)} == {"SA22-0000-00"}


def _live_manifest_revision(fake, live):
    from rosetta.ingest.representation import read_manifest

    return read_manifest(fake, f"{live}__completions")


def test_publish_force_same_contract_repairs_distinct_generation(tmp_path, monkeypatch):
    """A forced same-contract rebuild never mutates the serving generation: `--reingest` builds a
    distinct resumable repair generation and swaps; the old physical keeps its points and manifest
    for rollback, with no self-swap snapshot."""
    from rosetta.ingest.completion import completion_collection_for
    from rosetta.ingest.representation import read_manifest_record

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[live]]
    manifest_before = read_manifest_record(fake, completion_collection_for(live))

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    repaired = fake.aliases[ALIAS]
    assert repaired != live, "a forced repair must publish a distinct generation"
    assert repaired.endswith("_1"), f"expected a resumable repair build, got {repaired}"
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[live]] == points_before, (
        "the serving generation must be byte-identical after a repair"
    )
    assert read_manifest_record(fake, completion_collection_for(live)) == manifest_before, (
        "the old generation keeps its own contract for rollback"
    )
    assert fake.snapshots.get(live), "superseded generation keeps a safety snapshot"
    assert {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)} == {DOC_A}


def test_forced_repair_never_touches_live_during_build(tmp_path, monkeypatch):
    """While the repair builds, the alias, live points and serving gate stay on the
    original generation; only the post-verify swap moves the alias."""
    import asyncio

    from rosetta.ingest import run_ingest
    from rosetta.ingest.representation import resolve_serving_generation
    from rosetta.ingest.rules_version import extraction_rules_version
    from rosetta.ports import AsyncReaderAdapter

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    live_points = [p.id for p in fake.collections[live]]

    observed: dict = {}
    real_inner = run_ingest._run_impl

    def observing_inner(*args, **kwargs):
        if kwargs.get("staging") is None:
            return real_inner(*args, **kwargs)
        observed["alias_target"] = fake.aliases[ALIAS]
        observed["live_points"] = [p.id for p in fake.collections[live]]
        observed["reader"] = asyncio.run(
            resolve_serving_generation(
                AsyncReaderAdapter(fake), _settings(qdrant_collection=ALIAS),
                extraction_rules_version(),
            )
        )
        return real_inner(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_run_impl", observing_inner)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert observed["alias_target"] == live, "the alias never moves before the verified swap"
    assert observed["live_points"] == live_points, "the live physical is not mutated mid-build"
    physical, outcome, _ = observed["reader"]
    assert (physical, outcome) == (live, "compatible"), (
        "an active reader keeps a validated compatible generation during the repair"
    )
    assert fake.aliases[ALIAS] != live, "the repair swapped only after verification"


def test_interrupted_same_contract_repair_resumes_recorded_build(tmp_path, monkeypatch):
    """A crash mid-repair resumes the recorded repair generation (distinct
    from live) instead of allocating another suffix; live stays unchanged
    throughout."""
    import json

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[live]]

    real_inner = run_ingest._run_impl

    def dying_inner(*args, **kwargs):
        if kwargs.get("staging") is None:
            return real_inner(*args, **kwargs)
        raise RuntimeError("injected mid-repair crash")

    monkeypatch.setattr(run_ingest, "_run_impl", dying_inner)
    with pytest.raises(RuntimeError, match="injected mid-repair crash"):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert fake.aliases[ALIAS] == live
    state_path = publish_state_path(progress, ALIAS)
    staging = json.loads(state_path.read_text())["staging"]
    assert staging.endswith("_1") and staging in fake.collections
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[live]] == points_before

    monkeypatch.setattr(run_ingest, "_run_impl", real_inner)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] == staging
    assert not state_path.exists()
    assert _gen_collections(fake) == sorted([live, staging])


def _live_form_store(live_form: str):
    """The store double of the upgrade-path tests: one whose live form reads unknown (no
    quantization in the reported config) or one that reports INT8 as the server does; with the
    dense quantization key unset both take the same path."""
    return PublishFake if live_form == "unknown" else _QuantizationFake


@pytest.mark.parametrize("live_form", ["unknown", "scalar_int8"])
def test_a_held_build_stops_before_the_switch_and_the_run_without_the_hold_switches(tmp_path, monkeypatch, live_form):
    """INGEST_HOLD_BEFORE_SWITCH: the build is sealed and stays recorded, and nothing that
    serves moves (alias, live points, no safety snapshot); a second held run builds nothing;
    the same run without the hold builds nothing either, snapshots live and switches to
    exactly the held content."""
    import json

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _published_one(tmp_path, monkeypatch, store=_live_form_store(live_form))
    live = fake.aliases[ALIAS]
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[live]]
    builds: list[str] = []
    real_inner = run_ingest._run_impl

    def counting_inner(*args, **kwargs):
        if kwargs.get("staging") is not None:
            builds.append(kwargs["staging"].staging)
        return real_inner(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_run_impl", counting_inner)
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    state_path = publish_state_path(progress, ALIAS)
    staging = json.loads(state_path.read_text())["staging"]
    assert builds == [staging] and staging != live
    assert fake.aliases[ALIAS] == live and fake.snapshots == {}
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[live]] == points_before
    held = [(p.id, dict(p.payload or {}), p.vector) for p in fake.collections[staging]]
    assert held

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert builds == [staging], "a second held run resumes the sealed build without building"
    assert fake.aliases[ALIAS] == live and fake.snapshots == {}

    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert builds == [staging], "the switch builds nothing"
    assert fake.aliases[ALIAS] == staging
    assert list(fake.snapshots) == [live]
    assert [(p.id, dict(p.payload or {}), p.vector) for p in fake.collections[staging]] == held
    assert not state_path.exists()
    # The next ordinary run: steady state, nothing built, nothing allocated.
    names = sorted(fake.collections)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert builds == [staging] and fake.aliases[ALIAS] == staging
    assert sorted(fake.collections) == names


@pytest.mark.parametrize("answers", [True, False])
def test_a_run_that_drops_old_snapshots_takes_none_and_cleans_after_its_result(tmp_path, monkeypatch, capsys, answers):
    """INGEST_DROP_OLD_SNAPSHOTS: a server that no longer answers when the old index's snapshots should go costs
    a line, not the run; the next run, which finds nothing to change, deletes them."""
    from rosetta.ingest import generations
    from rosetta.ingest.completion import acquire_publish_lock

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    old = fake.aliases[ALIAS]
    fake.create_snapshot(old)  # by hand

    def client(*_):
        with pytest.raises(RuntimeError):
            acquire_publish_lock(progress, ALIAS)
        return as_peer(fake) if answers else 1 / 0

    monkeypatch.setattr(generations, "_client", client)
    monkeypatch.setenv("INGEST_DROP_OLD_SNAPSHOTS", "true")
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    said = [json.loads(line)["action"] for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    assert fake.aliases[ALIAS] != old and old in fake.collections
    assert said.index("publish") < said.index("old_snapshots") and bool(fake.snapshots[old]) != answers
    answers = True
    fake.create_snapshot(old)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert not fake.snapshots[old] and fake._snap_counter == 2, "only the two made by hand"


def _counting_builds(monkeypatch) -> list[str]:
    from rosetta.ingest import run_ingest

    builds: list[str] = []
    real_inner = run_ingest._run_impl

    def counting_inner(*args, **kwargs):
        if kwargs.get("staging") is not None:
            builds.append(kwargs["staging"].staging)
        return real_inner(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_run_impl", counting_inner)
    return builds


def _upserted(progress: Path) -> list[str]:
    import json

    return [json.loads(line)["doc_id"] for line in progress.read_text().splitlines()
            if line.strip() and json.loads(line).get("status") == "upserted"]


@pytest.mark.parametrize("live_form", ["unknown", "scalar_int8"])
@pytest.mark.parametrize("killed", [None, "before_the_record", "before_the_sidecar_cleanup"])
def test_a_forced_rerun_after_its_build_published_builds_nothing_until_an_ordinary_run(
        tmp_path, monkeypatch, killed, live_form):
    """INGEST_REINGEST left set after the re-embed published (the same command rerun after a
    kill between the switch and the deploy, at either window after the switch): the rerun
    re-certifies what serves and builds, embeds and allocates nothing, however often it runs.
    The first ordinary run ends that; a --reingest after it is a deliberate re-embed again."""
    from rosetta.ingest import publish as publish_mod
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _published_one(tmp_path, monkeypatch, store=_live_form_store(live_form))
    builds = _counting_builds(monkeypatch)
    if killed is not None:
        target = "write_forced_record" if killed == "before_the_record" else "clear_publish_state"
        real = getattr(run_ingest, target, None)

        def killed_once(*args, **kwargs):
            monkeypatch.setattr(run_ingest, target, real)
            raise RuntimeError("injected kill after the switch")

        monkeypatch.setattr(run_ingest, target, killed_once, raising=False)
        with pytest.raises(RuntimeError, match="injected kill"):
            _run_main(monkeypatch, corpus, progress, "--reingest")
    else:
        assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    forced = fake.aliases[ALIAS]
    assert builds == [forced]
    names = sorted(fake.collections)
    points = [(p.id, dict(p.payload or {}), p.vector) for p in fake.collections[forced]]
    embedded = len(_upserted(progress))
    for _ in range(2):
        assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
        assert builds == [forced], "a rerun re-embedded what this re-embed already published"
        assert fake.aliases[ALIAS] == forced and sorted(fake.collections) == names
        assert [(p.id, dict(p.payload or {}), p.vector) for p in fake.collections[forced]] == points
        assert len(_upserted(progress)) == embedded
    assert not publish_mod.publish_state_path(progress, ALIAS).exists()
    # The next ordinary run: nothing built.
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert builds == [forced] and fake.aliases[ALIAS] == forced
    # After it, --reingest is a deliberate re-embed again.
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert len(builds) == 2 and fake.aliases[ALIAS] != forced


def test_a_forced_rerun_with_a_changed_corpus_after_its_build_published_refuses(tmp_path, monkeypatch):
    """INGEST_REINGEST still set and a document added after the re-embed published: refused
    before any write; the ordinary run then embeds the added document only."""
    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    forced = fake.aliases[ALIAS]
    names = sorted(fake.collections)
    embedded = _upserted(progress)
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    with pytest.raises(RuntimeError, match=(
            f"INGEST_REINGEST .--reingest. is still set, and the re-embed it asked for is published "
            f"as {forced!r}")):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert fake.aliases[ALIAS] == forced and sorted(fake.collections) == names
    assert _upserted(progress) == embedded
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _upserted(progress)[len(embedded):] == [DOC_B]


def test_a_held_build_refuses_a_changed_corpus_with_nothing_published(tmp_path, monkeypatch):
    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    names = sorted(fake.collections)
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    with pytest.raises(RuntimeError, match="for different inputs"):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert fake.aliases[ALIAS] == live and fake.snapshots == {}
    assert sorted(fake.collections) == names


def test_subsequent_ordinary_run_recognizes_repair_steady_state(tmp_path, monkeypatch):
    """After a forced repair, an ordinary rerun of the same inputs matches live by
    gen_fp and corpus_fp, re-verifies read-only and allocates no staging."""

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)

    assert _run_main(monkeypatch, corpus, progress) == 0
    initial = fake.aliases[ALIAS]

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    repaired = fake.aliases[ALIAS]
    assert repaired != initial
    assert repaired.endswith("_1")
    gens_after_repair = _gen_collections(fake)
    points_after_repair = [(p.id, dict(p.payload or {})) for p in fake.collections[repaired]]

    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == repaired
    assert _gen_collections(fake) == gens_after_repair, (
        "steady-state run must not allocate new generation"
    )
    assert [
        (p.id, dict(p.payload or {})) for p in fake.collections[repaired]
    ] == points_after_repair

    # Second subsequent ordinary run: must also perform zero allocations, no writes
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == repaired
    assert _gen_collections(fake) == gens_after_repair, (
        "second ordinary run must not allocate new generation"
    )
    assert [
        (p.id, dict(p.payload or {})) for p in fake.collections[repaired]
    ] == points_after_repair

    # A new-format build cannot lose its binding and silently become legacy.
    from rosetta.ingest.publish import completion_collection_for, delete_publication_metadata

    repaired_completions = completion_collection_for(repaired)
    from copy import deepcopy

    saved_controls = deepcopy(fake.collections[repaired_completions])
    delete_publication_metadata(fake, repaired_completions)
    damaged = deepcopy(fake.collections)
    with pytest.raises(RuntimeError, match="live build controls"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == repaired
    assert fake.collections == damaged
    fake.collections[repaired_completions] = saved_controls
    assert _run_main(monkeypatch, corpus, progress) == 0

    # A changed corpus derives a new generation.
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    assert _run_main(monkeypatch, corpus, progress) == 0
    new_corpus_gen = fake.aliases[ALIAS]
    assert new_corpus_gen != repaired
    assert new_corpus_gen in _gen_collections(fake)

    # A model-revision change changes gen_fp, so live is
    # not recognized as steady state and a new generation is derived.
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-new")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] != new_corpus_gen


def test_publication_receipt_not_accumulated_across_clones():
    """_transfer_staging_metadata removes any inherited receipt from staging
    while preserving completions and the re-keyed manifest."""
    from rosetta.ingest.publish import (
        _PUBLICATION_METADATA_PREFIX,
        _transfer_staging_metadata,
        completion_collection_for,
        completion_collection_name,
        publication_metadata_point_id,
        read_publication_metadata,
    )
    from rosetta.ingest.representation import commit_manifest, read_manifest_record

    fake = PublishFake()
    settings = Settings(qdrant_url="http://localhost:6333", qdrant_collection="col1")
    live = "col1__gen1"
    live_completions = completion_collection_for(live)
    fake.collections[live] = []
    fake.collections[live_completions] = []
    commit_manifest(fake, live_completions, settings, "rules-1")
    live_manifest = read_manifest_record(fake, live_completions)
    fake.collections[live_completions].append(SimpleNamespace(
        id="doc-marker-1",
        payload={"doc_id": "DOC1", "rules_version": "rules-1",
                 "target_collection": live_completions},
    ))

    def receipts(name):
        return [
            p for p in fake.collections.get(name, [])
            if (p.payload or {}).get("record_type") == _PUBLICATION_METADATA_PREFIX
        ]

    def place_receipt(completions, physical, gen_fp, corpus_fp, build_id):
        # A bound (schema-1) receipt, placed directly: this test is about
        # transfer, not about sealing real content.
        fake.collections.setdefault(completions, []).append(SimpleNamespace(
            id=publication_metadata_point_id(completions),
            payload={"record_type": _PUBLICATION_METADATA_PREFIX,
                     "target_collection": completions, "build_schema": 1,
                     "build_id": build_id, "logical_alias": "col1",
                     "data_collection": physical, "gen_fp": gen_fp,
                     "corpus_fp": corpus_fp},
        ))

    def transfer(target, source):
        target_settings = settings.model_copy(update={"qdrant_collection": target})
        _transfer_staging_metadata(fake, settings, target_settings, source)
        return completion_collection_name(target_settings)

    place_receipt(live_completions, live, "gen1", "corp1", "11111111-1111-4111-8111-111111111111")
    assert read_publication_metadata(fake, live_completions) == ("gen1", "corp1")

    # Preparation preserves completions and the re-keyed manifest, never the
    # ancestral receipt; publication places exactly its own receipt.
    staging1 = transfer("col1__gen2", live)
    assert read_manifest_record(fake, staging1) == live_manifest
    assert any(p.payload.get("doc_id") == "DOC1" for p in fake.collections[staging1])
    assert receipts(staging1) == []
    place_receipt(staging1, "col1__gen2", "gen2", "corp2", "22222222-2222-4222-8222-222222222222")
    [own] = receipts(staging1)
    assert str(own.id) == publication_metadata_point_id(staging1)

    # Repeated cloning accumulates neither predecessor's receipt.
    staging2 = transfer("col1__gen3", "col1__gen2")
    assert receipts(staging2) == []
    assert read_manifest_record(fake, staging2) is not None
    assert any(p.payload.get("doc_id") == "DOC1" for p in fake.collections[staging2])
    place_receipt(staging2, "col1__gen3", "gen3", "corp3", "33333333-3333-4333-8333-333333333333")
    [own] = receipts(staging2)
    assert str(own.id) == publication_metadata_point_id(staging2)


def test_revision_only_change_fails_unforced_and_migrates_when_forced(tmp_path, monkeypatch):
    """A revision-only change derives a distinct staging: unforced it fails in preflight
    leaving live untouched; forced it re-embeds and swaps, keeping the old generation
    and manifest."""
    from rosetta.ingest.representation import STATE_COMMITTED, read_manifest_record

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc(corpus, "SA22-0000-00_first")
    assert _run_main(monkeypatch, corpus, progress) == 0
    old = fake.aliases[ALIAS]
    points_before = list(fake.collections[old])
    assert _live_manifest_revision(fake, old).embed_model_revision == ""

    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-2")
    with pytest.raises(RuntimeError, match="representation drift on embed_model_revision"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == old, "failed run moves no alias"
    assert fake.collections[old] == points_before, "failed run touches no live point"
    assert _live_manifest_revision(fake, old).embed_model_revision == "", "failed run commits no manifest"

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    new = fake.aliases[ALIAS]
    assert new != old, "a representation change must publish a distinct generation"
    assert old in fake.collections, "old physical retained for rollback"
    assert _live_manifest_revision(fake, old).embed_model_revision == "", (
        "old generation keeps its own contract"
    )
    assert fake.collections[old] == points_before, "old generation keeps its points"
    assert _live_manifest_revision(fake, new).embed_model_revision == "rev-2"
    record = read_manifest_record(fake, f"{new}__completions")
    assert record is not None and record.state == STATE_COMMITTED
    assert {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)} == {"SA22-0000-00"}


@pytest.mark.parametrize("mode", ["dropped", "pending"])
def test_publish_unusable_manifest_prevents_alias_cutover(tmp_path, monkeypatch, mode):
    """The staging manifest is dropped or left pending at the publication gate."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.representation import STATE_PENDING, manifest_point_id, write_manifest

    fake, corpus, _progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc(corpus, "SA22-0000-00_first")
    orig_commit = run_ingest.commit_manifest

    def _unusable_commit(client, completions_collection, settings, rules_v):
        if mode == "pending":
            return write_manifest(client, completions_collection, settings, rules_v, state=STATE_PENDING)
        orig_commit(client, completions_collection, settings, rules_v)
        mp_id = manifest_point_id(completions_collection)
        fake.collections[completions_collection] = [
            p for p in fake.collections.get(completions_collection, []) if str(p.id) != mp_id
        ]
        return ""

    monkeypatch.setattr(run_ingest, "commit_manifest", _unusable_commit)
    match = {"dropped": "missing or unreadable metadata manifest", "pending": "contract 'pending'"}[mode]
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl")
    assert fake.aliases == {}, "alias cutover must be refused"


@pytest.mark.parametrize("damage", ["dropped", "pending"])
def test_steady_state_reverification_refuses_unusable_live_manifest(tmp_path, monkeypatch, damage):
    """A gone or pending live manifest fails the read-only rerun closed; a contract-less
    live is unversioned data that --reingest refuses too."""
    from copy import deepcopy

    from rosetta.ingest.representation import (
        STATE_PENDING,
        manifest_point_id,
        write_manifest,
    )
    from rosetta.ingest.rules_version import extraction_rules_version

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    live_points = [p.id for p in fake.collections[live]]
    completions = f"{live}__completions"
    if damage == "dropped":
        mp_id = manifest_point_id(completions)
        fake.collections[completions] = [p for p in fake.collections[completions] if str(p.id) != mp_id]
        match = "predates the representation manifest"
    else:
        write_manifest(
            fake, completions, _settings(qdrant_collection=live), extraction_rules_version(),
            state=STATE_PENDING,
        )
        match = "unfinished representation migration"
    before = deepcopy(fake.collections), dict(fake.aliases)
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, progress)
    assert (fake.collections, fake.aliases) == before, "the refusal mutates nothing"

    if damage == "dropped":
        # A contract-less live is unversioned data: --reingest refuses too and
        # never migrates it into a new generation.
        with pytest.raises(RuntimeError, match=match):
            _run_main(monkeypatch, corpus, progress, "--reingest")
        assert fake.aliases[ALIAS] == live
        assert [p.id for p in fake.collections[live]] == live_points


# ------------------------------------------------- intended set


def _build_doc_with_id(directory: Path, stem: str, doc_id: str) -> Path:
    return _make_manual(directory / f"{stem}.pdf", doc_id)


DOC_A = "SA22-0000-00"
DOC_B = "SA22-0000-01"


def _two_doc_corpus(directory: Path):
    a = _build_doc_with_id(directory, "doc_a", DOC_A)
    b = _build_doc_with_id(directory, "doc_b", DOC_B)
    return a, b


def _live_doc_ids(fake: PublishFake):
    return {p.payload["doc_id"] for p in fake.alias_target_points(ALIAS)}


def _early_refusal(monkeypatch, capsys, corpus, progress, *extra) -> list[dict]:
    """A run refused before it embeds: the lines that name each reason, as (field, value)."""
    from rosetta.ingest import run_ingest

    def never(*args, **kwargs):
        raise AssertionError("a refused run starts no parse worker and builds no embedder")

    capsys.readouterr()
    with monkeypatch.context() as patched:
        patched.setattr(run_ingest, "ProcessPoolExecutor", never)
        patched.setattr(run_ingest, "build_embedder", never)
        with pytest.raises(RuntimeError, match="^refused_before_embedding: ") as refused:
            _run_main(monkeypatch, corpus, progress, *extra)
    last = str(refused.value)
    assert "\n" not in last, "the ingest command shows the last line of the Job log"
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    lines = [{k: v for k, v in line.items() if k not in ("action", "ts", "level", "logger")}
             for line in lines if line["action"] == "refused_before_embedding"]
    mount = "first check that the document folder is mounted and complete; "
    assert (f"nothing was embedded or written: {mount}" in last) == any(line["do"].startswith(mount) for line in lines)
    assert "retire" not in last
    return lines


def _end_checks_only(patched) -> None:
    """An earlier release: nothing is refused before the build, the checks at its end are."""
    from rosetta.ingest import run_ingest

    patched.setattr(run_ingest, "_refuse_before_embedding", lambda *args, **kwargs: None)


def test_partial_walk_refuses_and_preserves_unretired_doc(tmp_path, monkeypatch, capsys):
    """Without an approved removal, a partial walk is refused before anything is embedded or
    written, for an ordinary run and a forced repair alike, also with dense reuse, whose sample
    is an embedding request, and a hold; the check at the end still refuses the same run. Live is untouched."""

    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    b_path = corpus / "doc_b.pdf"
    live_before = fake.aliases[ALIAS]
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[live_before]]
    assert _live_doc_ids(fake) == {DOC_A, DOC_B}

    held = tmp_path / "doc_b.pdf.held"
    b_path.rename(held)
    rev_b = load_inventory(progress)[str(b_path)].source_rev
    store, volume = _store_state(fake), _work_volume(progress)
    for extra, reuse, hold in (((), "fresh", "false"), (("--reingest",), "fresh", "false"), (("--reingest",), "reuse", "true")):
        monkeypatch.setenv("INGEST_DENSE_REUSE", reuse)
        monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", hold)
        assert _early_refusal(monkeypatch, capsys, corpus, progress, *extra) == [{
            "reason": "not_in_folder", "doc_id": DOC_B, "source_rev": rev_b, "stored_from": str(b_path),
            "do": "put the stored file back, or retire the stored one in this run: "
                  f"INGEST_RETIRE_DOCS='{DOC_B}@{rev_b}'"}]
        assert _store_state(fake) == store and _work_volume(progress) == volume
    monkeypatch.delenv("INGEST_DENSE_REUSE")
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    with monkeypatch.context() as patched:
        _end_checks_only(patched)
        for extra in ((), ("--reingest",)):
            with pytest.raises(RuntimeError, match="unmarked residue"):
                _run_main(patched, corpus, progress, *extra)
            assert fake.aliases[ALIAS] == live_before
            assert [(p.id, dict(p.payload or {})) for p in fake.collections[live_before]] == points_before
            assert _live_doc_ids(fake) == {DOC_A, DOC_B}
    [line] = _early_refusal(monkeypatch, capsys, corpus, progress)
    assert line["do"].endswith("An unfinished build is recorded: abandon it first "
                               "(docs/install_and_ops.md#refused-before-embedding)")


@pytest.mark.parametrize("case", ["unknown-doc", "walked-revision", "replaced-revision"])
def test_retire_refusals_mutate_nothing(tmp_path, monkeypatch, case):
    """A typo (no approved history) and a retirement
    contradicting the walked corpus (a named revision still present, or any
    revision of the document still walked) fail before any mutation."""
    from rosetta.ingest.inventory import load_inventory
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    a_path = corpus / "doc_a.pdf"
    rev_a = load_inventory(progress)[str(a_path)].source_rev
    assert rev_a is not None
    if case == "unknown-doc":
        flag, match = "SA99-9999-99", "no approved history"
    elif case == "walked-revision":
        flag, match = f"{DOC_A}@{rev_a}", "still present in the walked corpus"
    else:
        _make_manual(a_path, doc_id=DOC_A, title="Synthetic Doc A Rev 2")
        flag, match = DOC_A, "still present in the walked corpus"
    sidecar = publish_state_path(progress, ALIAS)
    before = _resolution_snapshot(fake, progress, sidecar)
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", flag)
    assert _resolution_snapshot(fake, progress, sidecar) == before


@pytest.mark.parametrize("named", [False, True], ids=["document", "revision"])
def test_retiring_the_number_a_walked_file_was_stored_under_is_refused_before_any_work(tmp_path, monkeypatch, named):
    """Other extraction rules read another number from the same bytes: the retired number no
    longer matches the walked file's, its revision does. Let through, the rebuild embeds every
    document, removes this one and is refused only then."""
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    old = "SA22-9999-01"
    for record in [*fake.collections[gen_a], *fake.collections[f"{gen_a}__completions"]]:
        if (record.payload or {}).get("doc_id") == DOC_B:
            record.payload["doc_id"] = old
    progress.write_text(progress.read_text().replace(DOC_B, old))
    [rev] = {p.payload["source_rev"] for p in fake.collections[gen_a] if p.payload["doc_id"] == old}
    before = _resolution_snapshot(fake, progress, publish_state_path(progress, ALIAS))
    flag = f"{old}@{rev}" if named else old
    with pytest.raises(RuntimeError, match=f"{old}.* still present in the walked corpus"):
        _run_main(monkeypatch, corpus, progress, "--reingest", "--retire-doc", flag)
    assert _resolution_snapshot(fake, progress, publish_state_path(progress, ALIAS)) == before


def test_unmarked_legacy_residue_blocks_cutover_without_deletion(tmp_path, monkeypatch):
    from rosetta.ingest.completion import source_labels
    from rosetta.ingest.inventory import load_inventory
    from rosetta.ingest.publish import verify_all_complete
    from rosetta.ingest.rules_version import extraction_rules_version

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    a_path = corpus / "doc_a.pdf"
    live = fake.aliases[ALIAS]

    from types import SimpleNamespace

    fake.collections[live].append(
        SimpleNamespace(id="legacy-stray", payload={"doc_id": "SA99-0000-00", "text": "old"})
    )
    staging_settings = _settings(qdrant_collection=live)
    inventory = load_inventory(progress)
    problems = verify_all_complete(
        fake,
        staging_settings,
        [(str(a_path), inventory[str(a_path)].sha256)],
        inventory,
        extraction_rules_version(),
        source_labels(None, None, None),
    )
    assert any("unmarked residue" in p for p in problems)
    assert any(getattr(p, "id", None) == "legacy-stray" for p in fake.collections[live])


# ------------------------------------------------- writer lifecycle


def test_concurrent_publish_same_alias_serializes(tmp_path, monkeypatch):
    """The second publisher fails closed on the target lock while the first holds it."""
    import threading

    from rosetta.ingest import run_ingest

    _fake, corpus, progress = _published_one(tmp_path, monkeypatch)

    # Changed corpus so the contended runs take the distinct-staging path
    # (identical inputs would steady-state re-verify without building).
    _build_doc_with_id(corpus, "doc_b", DOC_B)

    entered = threading.Event()
    release = threading.Event()
    real_inner = run_ingest._run_impl

    def slow_inner(*args, **kwargs):
        if kwargs.get("staging") is None:
            return real_inner(*args, **kwargs)
        entered.set()
        assert release.wait(timeout=60)
        return real_inner(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_run_impl", slow_inner)
    outcomes: list = []

    def run_publisher():
        try:
            outcomes.append(_run_main(monkeypatch, corpus, progress))
        except Exception as exc:  # noqa: BLE001 — recorded, asserted below
            outcomes.append(exc)

    thread_a = threading.Thread(target=run_publisher)
    thread_a.start()
    assert entered.wait(timeout=60)
    thread_b = threading.Thread(target=run_publisher)
    thread_b.start()
    thread_b.join(timeout=60)
    release.set()
    thread_a.join(timeout=60)

    assert len(outcomes) == 2
    codes = sorted(0 if o == 0 else 1 for o in outcomes)
    assert codes == [0, 1]
    failure = next(o for o in outcomes if o != 0)
    assert "another publish" in str(failure)


def test_overtaken_publisher_refuses_stale_cutover(tmp_path, monkeypatch):
    """A publisher overtaken after verification (lock-bypass
    writer, e.g. another host) refuses instead of switching the alias back
    to its older candidate."""
    import threading

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import verify_all_complete as real_verify
    from rosetta.ingest.qdrant_io import swap_alias_to

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live_before = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_b", DOC_B)

    paused = threading.Event()
    release = threading.Event()

    def pausing_verify(*args, **kwargs):
        problems = real_verify(*args, **kwargs)
        paused.set()
        assert release.wait(timeout=60)
        return problems

    monkeypatch.setattr(run_ingest, "verify_all_complete", pausing_verify)
    errors: list = []

    def run_publisher():
        try:
            _run_main(monkeypatch, corpus, progress)
        except Exception as exc:  # noqa: BLE001 — asserted below
            errors.append(exc)

    thread_a = threading.Thread(target=run_publisher)
    thread_a.start()
    assert paused.wait(timeout=60)
    # Lock-bypass writer cuts over a newer generation mid-flight.
    fake.create_collection("G2manual")
    swap_alias_to(fake, _settings(qdrant_collection=ALIAS), "G2manual", live_before)
    release.set()
    thread_a.join(timeout=60)

    assert len(errors) == 1
    assert "moved during publication" in str(errors[0])
    assert fake.aliases[ALIAS] == "G2manual"


def test_stale_publisher_cannot_revert_a_newer_publication(tmp_path, monkeypatch):
    """Publisher A (lock-bypass setup) passes its pre-swap recheck, then B publishes a
    newer generation; A must refuse at the swap and B keeps serving."""
    import threading

    from rosetta.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus_a = tmp_path / "corpus_a"
    corpus_a.mkdir()
    _build_doc_with_id(corpus_a, "doc_a", DOC_A)
    progress_a = tmp_path / "a" / "inv.jsonl"
    progress_a.parent.mkdir()
    assert _run_main(monkeypatch, corpus_a, progress_a) == 0
    live_before = fake.aliases[ALIAS]
    _build_doc_with_id(corpus_a, "doc_b", DOC_B)
    corpus_b = tmp_path / "corpus_b"
    corpus_b.mkdir()
    for name in ("doc_a.pdf", "doc_b.pdf"):  # B walks the same bytes plus one more
        shutil.copyfile(corpus_a / name, corpus_b / name)
    _build_doc_with_id(corpus_b, "doc_c", "SA22-0000-02")
    progress_b = tmp_path / "b" / "inv.jsonl"
    progress_b.parent.mkdir()

    paused = threading.Event()
    release = threading.Event()
    real_catalog = run_ingest.build_source_catalog
    calls: list = []

    def pausing_catalog(*args, **kwargs):
        calls.append(threading.current_thread().name)
        if len(calls) == 1:  # publisher A only: after its recheck, before the swap
            paused.set()
            assert release.wait(timeout=60)
        return real_catalog(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "build_source_catalog", pausing_catalog)
    errors: list = []

    def run_publisher_a():
        try:
            errors.append(_run_main(monkeypatch, corpus_a, progress_a))
        except Exception as exc:  # noqa: BLE001 — asserted below
            errors.append(exc)

    thread_a = threading.Thread(target=run_publisher_a, name="publisher-a")
    thread_a.start()
    try:
        assert paused.wait(timeout=60)
        assert fake.aliases[ALIAS] == live_before, "A has passed its recheck, not swapped"
        assert _run_main(monkeypatch, corpus_b, progress_b) == 0
        newer = fake.aliases[ALIAS]
        assert newer != live_before
        assert _live_doc_ids(fake) == {DOC_A, DOC_B, "SA22-0000-02"}
    finally:
        release.set()
        thread_a.join(timeout=60)

    assert len(errors) == 1 and isinstance(errors[0], RuntimeError), errors
    assert "moved during publication" in str(errors[0])
    assert fake.aliases[ALIAS] == newer, "the newer publication keeps serving"
    assert _live_doc_ids(fake) == {DOC_A, DOC_B, "SA22-0000-02"}


def test_revisit_retained_generation_never_mutated(tmp_path, monkeypatch):
    """Republishing an older input set allocates a new
    staging generation; the retained published generation (points and
    manifest) is never mutated, even as workspace."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.completion import completion_collection_for
    from rosetta.ingest.representation import read_manifest_record

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    dir_a = tmp_path / "corpus_a"
    dir_a.mkdir()
    _build_doc_with_id(dir_a, "doc_a", DOC_A)
    dir_b = tmp_path / "corpus_b"
    dir_b.mkdir()
    _build_doc_with_id(dir_b, "doc_b", DOC_B)
    progress = tmp_path / "inv.jsonl"

    assert _run_main(monkeypatch, dir_a, progress) == 0
    gen_a = fake.aliases[ALIAS]
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[gen_a]]
    manifest_before = read_manifest_record(fake, completion_collection_for(gen_a))

    assert _run_main(monkeypatch, dir_b, progress, "--retire-doc", DOC_A) == 0
    gen_b = fake.aliases[ALIAS]
    assert gen_b != gen_a
    assert _live_doc_ids(fake) == {DOC_B}

    assert _run_main(monkeypatch, dir_a, progress, "--retire-doc", DOC_B) == 0
    gen_a2 = fake.aliases[ALIAS]
    assert gen_a2 != gen_a
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[gen_a]] == points_before
    assert read_manifest_record(fake, completion_collection_for(gen_a)) == manifest_before
    assert _live_doc_ids(fake) == {DOC_A}


@pytest.mark.parametrize("requested", [{None}, {"rev1"}], ids=["whole", "named"])
def test_plan_retire_deletes_refuses_revision_less_approved_history(requested):
    """Approved history without a source revision is unsupported pre-revision
    data: both whole-document and named retirement refuse before any delete,
    while ordinary named history still plans exactly."""
    from rosetta.ingest.completion import plan_retire_deletes

    with pytest.raises(RuntimeError, match="pre-revision data is unsupported"):
        plan_retire_deletes({"DOC": {"rev1", None}}, {"DOC": requested})
    assert plan_retire_deletes({"DOC": {"rev1"}}, {"DOC": {None}}) == {
        "DOC": {"revs": {"rev1"}, "whole": True}
    }








def test_audit_names_gap_for_unexpected_remnants(monkeypatch):
    """The retired-doc audit names the operator path for each remnant
    shape — unexpected revisions (re-plan) vs revision-less residue
    (unsupported pre-revision data)."""
    from rosetta.ingest.inventory import InventoryRecord
    from rosetta.ingest.publish import audit_unmarked_residue

    _publish_env(monkeypatch)
    fake = PublishFake()
    staging = _settings(qdrant_collection="stg")
    fake.collections["stg"] = [
        SimpleNamespace(id="r2", payload={"doc_id": "D-NAMED", "source_rev": "rev2"}),
        SimpleNamespace(id="leg", payload={"doc_id": "D-LEGACY"}),
    ]
    inv: dict[str, InventoryRecord] = {}
    named = audit_unmarked_residue(
        fake,
        staging,
        [],
        inv,
        "r" * 16,
        retired=frozenset({"D-NAMED"}),
        retire_plan={"D-NAMED": {"revs": {"rev1"}, "whole": False}},
    )
    assert len(named) == 1 and "rev2" in named[0] and "re-plan" in named[0]

    fake.collections["stg"] = [
        SimpleNamespace(id="leg", payload={"doc_id": "D-LEGACY"}),
    ]
    manual = audit_unmarked_residue(
        fake,
        staging,
        [],
        inv,
        "r" * 16,
        retired=frozenset({"D-LEGACY"}),
        retire_plan={"D-LEGACY": {"revs": {"rev1"}, "whole": True}},
    )
    assert len(manual) == 1 and "pre-revision data is unsupported" in manual[0]


def test_retire_plan_validated_under_target_lock(tmp_path, monkeypatch):
    """Retirement planning reads the freshest inventory under the
    target lock — an approval revoked before lock acquisition fails closed
    instead of publishing from a stale plan."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    a_path = corpus / "doc_a.pdf"
    live_before = fake.aliases[ALIAS]
    gens_before = _gen_collections(fake)
    a_path.unlink()

    real_acquire = run_ingest.acquire_publish_lock

    def revoking_acquire(progress_path, alias):
        lines = [line for line in progress.read_text().splitlines() if DOC_A not in line]
        progress.write_text("\n".join(lines) + ("\n" if lines else ""))
        assert DOC_A not in {rec.doc_id for rec in load_inventory(progress).values()}
        return real_acquire(progress_path, alias)

    monkeypatch.setattr(run_ingest, "acquire_publish_lock", revoking_acquire)
    with pytest.raises(RuntimeError, match="no approved history"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A)
    assert fake.aliases[ALIAS] == live_before
    assert _gen_collections(fake) == gens_before, "stale plan builds nothing"


def _revision_less_case(tmp_path, monkeypatch):

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    return fake, corpus, progress, live

def test_walked_doc_revision_less_point_refuses_without_deletion(tmp_path, monkeypatch):
    """Sharing a walked doc_id is
    not attributed coverage. A point without a source revision refuses the
    steady-state re-verify, is preserved, and the alias does not move."""
    fake, corpus, progress, live = _revision_less_case(tmp_path, monkeypatch)
    stray = SimpleNamespace(id="stray-a", payload={"doc_id": DOC_A, "text": "pre-361B"})
    fake.collections[live].append(stray)
    with pytest.raises(RuntimeError, match="unmarked residue"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == live, "refusal moves no alias"
    assert any(getattr(q, "id", None) == "stray-a" for q in fake.collections[live]), (
        "unknown residue is preserved, never deleted"
    )

def test_pre_publication_layout_refuses_without_mutation(tmp_path, monkeypatch):
    """A physical collection carrying the configured name with no alias (the
    pre-publication layout) is unsupported: the run refuses before any
    write, the flat collection is untouched and no staging appears."""
    from rosetta.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    flat = [SimpleNamespace(id="flat-a", payload={"doc_id": DOC_A, "text": "pre-publication"})]
    fake.collections[ALIAS] = list(flat)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    with pytest.raises(RuntimeError, match="pre-publication layout is no longer supported"):
        _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl")
    assert fake.collections == {ALIAS: flat}, "refusal writes nothing"
    assert fake.aliases == {}


def test_unbound_live_generation_refuses_without_mutation(tmp_path, monkeypatch):
    """A live generation with no control record or build aliases is unsupported: the run
    refuses instead of backfilling a receipt."""
    from rosetta.ingest.publish import publication_metadata_point_id

    fake, corpus, progress, live = _revision_less_case(tmp_path, monkeypatch)
    control = live + "__completions"
    receipt = publication_metadata_point_id(control)
    fake.collections[control] = [q for q in fake.collections[control] if str(q.id) != receipt]
    fake.aliases = {ALIAS: live}
    before = {name: [q.id for q in points] for name, points in fake.collections.items()}
    with pytest.raises(RuntimeError, match="has no build binding"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases == {ALIAS: live}, "refusal moves no alias"
    assert {name: [q.id for q in points] for name, points in fake.collections.items()} == before


def test_pre_build_publication_record_is_refused():
    from rosetta.ingest.publish import decode_publication_record

    control = "corpus__gen0__completions"
    with pytest.raises(RuntimeError, match="pre-build publication record: unsupported"):
        decode_publication_record(
            {"record_type": "publication-metadata", "target_collection": control}, control
        )


def test_publish_migration_with_explicit_retire_single_run(tmp_path, monkeypatch):
    """A representation migration plus an approved removal commits and swaps in one run;
    the removal precedes the gating verification."""
    from rosetta.ingest.representation import STATE_COMMITTED, read_manifest_record

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    a_path = corpus / "doc_a.pdf"
    live = fake.aliases[ALIAS]

    a_path.unlink()
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-B")
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A, "--reingest") == 0
    new = fake.aliases[ALIAS]
    assert new != live
    assert _live_doc_ids(fake) == {DOC_B}
    assert {p.payload["doc_id"] for p in fake.collections[live]} == {DOC_A, DOC_B}
    record = read_manifest_record(fake, f"{new}__completions")
    assert record is not None and record.state == STATE_COMMITTED
    assert record.manifest.embed_model_revision == "rev-B"


def test_publish_migration_retire_unapproved_stray_refuses(tmp_path, monkeypatch):
    """The commit-time excusal of an approved removal is bounded: a stray
    revision under the retired doc survives the approved named-revision
    removal, and the post-removal audit refuses the swap (re-plan path)."""

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    a_path = corpus / "doc_a.pdf"
    live = fake.aliases[ALIAS]
    fake.collections[live].append(
        SimpleNamespace(
            id="stray-a", vector=fake.collections[live][0].vector,
            payload={"doc_id": DOC_A, "sha256": "f" * 64, "source_rev": "rev-old"},
        )
    )

    a_path.unlink()
    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-B")
    with pytest.raises(RuntimeError, match="still present"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A, "--reingest")
    assert fake.aliases[ALIAS] == live, "refusal moves no alias"
    assert any(getattr(p, "id", None) == "stray-a" for p in fake.collections[live])


def test_zero_point_marker_does_not_block_migration(tmp_path, monkeypatch):
    """A completion marker whose revision has no stored points certifies no vector; a
    migration still commits without control-collection edits."""
    import uuid as uuid_mod

    from rosetta.ingest.representation import STATE_COMMITTED, read_manifest_record

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    controls = fake.collections[f"{live}__completions"]
    marker = next(p for p in controls if (p.payload or {}).get("doc_id") == DOC_A)
    orphan_rev = "ibm|zos|2.5|" + "e" * 64
    controls.append(models.PointStruct(
        id=str(uuid_mod.uuid4()), vector=marker.vector,
        payload={**marker.payload, "source_rev": orphan_rev, "sha256": "e" * 64},
    ))
    assert orphan_rev not in _revisions_in(fake, live), "the marker certifies no point"

    monkeypatch.setenv("EMBED_MODEL_REVISION", "rev-2")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    new = fake.aliases[ALIAS]
    assert new != live
    record = read_manifest_record(fake, f"{new}__completions")
    assert record is not None and record.state == STATE_COMMITTED
    assert record.manifest.embed_model_revision == "rev-2"
    assert _live_doc_ids(fake) == {DOC_A, DOC_B}










def test_retire_revision_a_while_retaining_and_walking_revision_b_succeeds(tmp_path, monkeypatch):
    """Explicit retirement of revision A (DOC@REV_A)
    removes REV_A while preserving sibling revision B (DOC@REV_B) across
    planning, walked-document checks, deletion, completion invalidation, and cutover."""
    from rosetta.ingest.completion import completion_collection_for
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)

    a_path = corpus / "doc_a.pdf"
    _make_manual(a_path, doc_id=DOC_A, title="Synthetic Doc A Rev 1")
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    inv_1 = load_inventory(progress)
    rev_a = inv_1[str(a_path)].source_rev
    assert rev_a is not None

    _make_manual(a_path, doc_id=DOC_A, title="Synthetic Doc A Rev 2 (Updated)")
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", f"{DOC_A}@{rev_a}") == 0
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    inv_2 = load_inventory(progress)
    rev_b = inv_2[str(a_path)].source_rev
    assert rev_b is not None and rev_b != rev_a

    live_points = fake.collections[live_2]
    revs_in_live = {
        (p.payload.get("doc_id"), p.payload.get("source_rev"))
        for p in live_points
        if p.payload.get("doc_id") == DOC_A
    }
    assert (DOC_A, rev_b) in revs_in_live
    assert (DOC_A, rev_a) not in revs_in_live

    comp_coll = completion_collection_for(live_2)
    comp_points = fake.collections.get(comp_coll, [])
    comp_revs = {
        (p.payload.get("doc_id"), p.payload.get("source_rev"))
        for p in comp_points
        if (p.payload or {}).get("doc_id") == DOC_A
    }
    assert (DOC_A, rev_b) in comp_revs
    assert (DOC_A, rev_a) not in comp_revs

    assert any(
        (p.payload or {}).get("doc_id") == DOC_A and (p.payload or {}).get("source_rev") == rev_a
        for p in fake.collections[live_1]
    )

    # The next ordinary run verifies rev_b in steady state without re-embedding
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_2


def _resolution_snapshot(fake: PublishFake, progress: Path, sidecar: Path):
    """Everything a publication refusal must leave byte-identical: points
    and payloads per collection, aliases and alias operations, snapshots,
    the inventory and the publish sidecar."""
    return (
        {
            name: [(getattr(p, "id", None), dict(getattr(p, "payload", None) or {})) for p in points]
            for name, points in fake.collections.items()
        },
        dict(fake.aliases),
        len(fake.alias_calls),
        sorted(fake.snapshots),
        progress.read_bytes() if progress.exists() else None,
        sidecar.read_bytes() if sidecar.exists() else None,
    )


@pytest.mark.parametrize(
    "case",
    ["foreign_sidecar", "old_format_sidecar", "retirement_mismatch", "rebound_live"],
)
def test_publication_resolution_refusal_writes_nothing(tmp_path, monkeypatch, case):
    """Refusals while resolving predecessor, build identity, retirement plan and staging
    target leave storage, aliases, inventory and sidecar unchanged."""
    import json

    from rosetta.ingest.publish import (
        publish_state_path,
        read_publication_metadata,
        write_publish_state,
    )

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    fingerprints = read_publication_metadata(fake, live + "__completions")
    assert fingerprints is not None
    gen_fp, corp_fp = fingerprints
    sidecar = publish_state_path(progress, ALIAS)
    extra: tuple[str, ...] = ()
    if case == "foreign_sidecar":
        write_publish_state(progress, build_attempt(ALIAS, "foreign-candidate", "f" * 16, "c" * 12, previous=live))
        match = "different inputs"
    elif case == "old_format_sidecar":
        sidecar.write_text(json.dumps({
            "version": 1, "alias": ALIAS, "staging": "old-candidate",
            "gen_fp": gen_fp, "corpus_fp": corp_fp,
        }))
        match = "old-format"
    elif case == "retirement_mismatch":
        write_publish_state(
            progress,
            build_attempt(ALIAS, "recorded-candidate", gen_fp, corp_fp, retire_docs=(DOC_B,), previous=live),
        )
        match = "different retirements.*rerun with the recorded retirements to finish it, or remove the state file"
    else:
        # A sidecar naming the live generation under another build identity.
        write_publish_state(progress, build_attempt(ALIAS, live, gen_fp, corp_fp, previous=None))
        match = "does not match its recorded identity"
    before = _resolution_snapshot(fake, progress, sidecar)
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, progress, *extra)
    assert _resolution_snapshot(fake, progress, sidecar) == before, f"{case}: refusal wrote state"




def test_retire_retry_recovers_its_plan_and_refuses_a_changed_request(tmp_path, monkeypatch):
    """After an interrupted run, a changed retirement fails closed; the identical
    command recovers the plan from the publish_state sidecar."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)

    a_path = corpus / "doc_a.pdf"
    _make_manual(a_path, doc_id=DOC_A, title="Synthetic Doc A Rev 1")
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    inv_1 = load_inventory(progress)
    rev_a = inv_1[str(a_path)].source_rev

    _make_manual(a_path, doc_id=DOC_A, title="Synthetic Doc A Rev 2")

    # Simulate interruption after document upsert/inventory append, before cutover
    real_apply = run_ingest.apply_approved_removals
    failed_once = False

    def fail_after_append(*args, **kwargs):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise RuntimeError("simulated crash after inventory append before swap")
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "apply_approved_removals", fail_after_append)
    with pytest.raises(RuntimeError, match="simulated crash"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", f"{DOC_A}@{rev_a}")

    inv_interrupted = load_inventory(progress)
    assert inv_interrupted[str(a_path)].source_rev != rev_a

    assert fake.aliases[ALIAS] == live_1
    assert any((p.payload or {}).get("source_rev") == rev_a for p in fake.collections[live_1])

    # A different retirement request is refused.
    with pytest.raises(RuntimeError, match="refusing a build the current inputs cannot explain"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_B)
    assert fake.aliases[ALIAS] == live_1

    # Retry the IDENTICAL command: recovers retire_plan from publish_state sidecar
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", f"{DOC_A}@{rev_a}") == 0
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    assert not any((p.payload or {}).get("source_rev") == rev_a for p in fake.collections[live_2])


DOC_C = "SA22-0000-02"


def _crash_at_cutover(monkeypatch, run_ingest, *, after: bool):
    """Interrupt the first cutover just before (`after=False`) or just after
    the alias swap; later swaps run normally."""
    original_swap = run_ingest.swap_alias_to
    state = {"armed": True}

    def interrupted(*args, **kwargs):
        if state["armed"]:
            state["armed"] = False
            if after:
                original_swap(*args, **kwargs)
            raise RuntimeError("interrupted cutover")
        return original_swap(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "swap_alias_to", interrupted)


def test_post_cutover_retry_refuses_a_changed_retirement_request(tmp_path, monkeypatch):
    """After the alias swapped, a retry that adds, replaces or
    drops a retirement is refused exactly like the pre-swap request, mutating
    nothing, and so is one after a document moved; the identical request then completes."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    before = fake.aliases[ALIAS]
    a, b = corpus / "doc_a.pdf", corpus / "doc_b.pdf"
    a.unlink()
    _crash_at_cutover(monkeypatch, run_ingest, after=True)
    with pytest.raises(RuntimeError, match="interrupted cutover"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A)
    current = fake.aliases[ALIAS]
    sidecar = publish_state_path(progress, ALIAS)
    saved = (sidecar.read_bytes(), progress.read_bytes())
    for changed in (
        ("--retire-doc", DOC_A, "--retire-doc", DOC_B),  # adds a walked doc
        ("--retire-doc", DOC_B),  # replaces
        (),  # drops
    ):
        with pytest.raises(RuntimeError, match="different retirements"):
            _run_main(monkeypatch, corpus, progress, *changed)
        assert (sidecar.read_bytes(), progress.read_bytes()) == saved
        assert fake.aliases[ALIAS] == current
    fake.aliases[ALIAS] = before  # switched back by hand: a build is published once
    with pytest.raises(RuntimeError, match="aliases are inconsistent"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A)
    fake.aliases[ALIAS] = current
    moved = b.rename(corpus / "moved.pdf")
    with pytest.raises(RuntimeError, match="recorded identity.*put them back as they were and run it again"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A)
    assert (sidecar.read_bytes(), progress.read_bytes(), fake.aliases[ALIAS]) == (*saved, current)
    moved.rename(b)
    assert DOC_B in _live_doc_ids(fake)
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A) == 0
    assert not sidecar.exists()
    assert _live_doc_ids(fake) == {DOC_B}


@pytest.mark.parametrize("after_swap", [False, True], ids=["pre-swap", "post-swap"])
def test_retry_with_reordered_or_repeated_retire_flags_resumes(tmp_path, monkeypatch, after_swap):
    """Retirement scope is a set. The same documents in another
    argument order, or repeated, resume the recorded build instead of being
    refused as different retirements. The finished switch (pre-swap) and the resume
    past it (post-swap) each leave both retired files' latest inventory record
    `retired`, which is what refuses a later retirement of them."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    a, b = _two_doc_corpus(corpus)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    a.unlink()
    b.unlink()
    _crash_at_cutover(monkeypatch, run_ingest, after=after_swap)
    with pytest.raises(RuntimeError, match="interrupted cutover"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A, "--retire-doc", DOC_B)
    assert '"retired"' not in progress.read_text()
    assert _run_main(
        monkeypatch, corpus, progress,
        "--retire-doc", DOC_B, "--retire-doc", DOC_A, "--retire-doc", DOC_B,
    ) == 0
    assert _live_doc_ids(fake) == {DOC_C}
    latest = {}
    for line in progress.read_text().splitlines():
        if line.strip():
            record = json.loads(line)
            latest[record["path"]] = record["status"]
    assert {path: latest.get(path) for path in (str(a), str(b))} == {str(a): "retired", str(b): "retired"}


def test_refused_doc_id_file_does_not_abort_a_retirement_publication(tmp_path, monkeypatch, capsys):
    """The retire-conflict walk skips a walked file whose doc_id is refused (no key exists to
    retire) and leaves the refusal to the check that names the file."""
    from scripts.make_synthetic_pdf import build_plain


    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    _a = corpus / "doc_a.pdf"
    b = corpus / "doc_b.pdf"
    b.unlink()
    build_plain(corpus / "hid\u202eden.pdf")
    [line] = _early_refusal(monkeypatch, capsys, corpus, progress, "--retire-doc", DOC_B)
    assert (line["reason"], line["error_type"]) == ("file_refused", "DocIdRefused")
    assert _live_doc_ids(fake) == {DOC_A, DOC_B}


def test_conflict_preflight_same_bytes_changed_label_replaces_old_revision(tmp_path, monkeypatch):
    """Same bytes + changed explicit label can replace/retire the old revision;
    conflict preflight derives intended revision from current parsed labels rather than
    historical inventory record."""
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)

    a_path = corpus / "doc_a.pdf"
    _make_manual(a_path, doc_id=DOC_A, title="Doc A Initial Content")
    _build_doc_with_id(corpus, "doc_b", DOC_B)

    assert (
        _run_main(
            monkeypatch, corpus, progress, "--vendor", "ibm", "--product", "zos", "--version", "3.1"
        )
        == 0
    )
    live_1 = fake.aliases[ALIAS]
    inv_1 = load_inventory(progress)
    rev_3_1 = inv_1[str(a_path)].source_rev
    assert rev_3_1 and "3.1" in rev_3_1

    # Same bytes, new version 3.2, retiring 3.1.
    assert (
        _run_main(
            monkeypatch,
            corpus,
            progress,
            "--vendor",
            "ibm",
            "--product",
            "zos",
            "--version",
            "3.2",
            "--retire-doc",
            f"{DOC_A}@{rev_3_1}",
        )
        == 0
    )
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    inv_2 = load_inventory(progress)
    rev_3_2 = inv_2[str(a_path)].source_rev
    assert rev_3_2 and "3.2" in rev_3_2
    assert not any((p.payload or {}).get("source_rev") == rev_3_1 for p in fake.collections[live_2])


def _revisions_in(fake: PublishFake, physical: str) -> set:
    return {(p.payload or {}).get("source_rev") for p in fake.collections.get(physical, [])}


def _marker_revisions_in(fake: PublishFake, physical: str) -> set:
    return {
        (p.payload or {}).get("source_rev")
        for p in fake.collections.get(f"{physical}__completions", [])
        if (p.payload or {}).get("doc_id")
    }


def test_duplicate_relabel_never_drops_a_committed_sibling_revision(tmp_path, monkeypatch, capsys):
    """A byte-identical copy elsewhere wins the duplicate election; the published revision is
    refused, before the build and as residue at its end, never swept, and only --retire-doc
    removes it: the value the refusal names, in the next run."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.inventory import load_inventory
    from rosetta.ingest.publish import publish_state_path

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    progress = tmp_path / "inv.jsonl"
    old_path = corpus / "ibm" / "zos" / "2.5" / "SA22-0000-00_alpha.pdf"
    _build_doc_with_id(old_path.parent, old_path.stem, DOC_A)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    rev_old = load_inventory(progress)[str(old_path)].source_rev
    assert rev_old and "|2.5|" in rev_old
    points_before = [(p.id, dict(p.payload or {})) for p in fake.collections[live_1]]

    new_path = corpus / "0ibm" / "zos" / "3.0" / "SA22-0000-00_alpha.pdf"
    new_path.parent.mkdir(parents=True)
    shutil.copyfile(old_path, new_path)
    [line] = _early_refusal(monkeypatch, capsys, corpus, progress)
    assert (line["reason"], line["path"], line["source_rev"]) == ("other_labels", str(new_path), rev_old)
    with monkeypatch.context() as patched, pytest.raises(RuntimeError, match="unmarked residue"):
        _end_checks_only(patched)
        _run_main(patched, corpus, progress)
    assert fake.aliases[ALIAS] == live_1, "a refusal moves no alias"
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[live_1]] == points_before
    rev_new = load_inventory(progress)[str(new_path)].source_rev
    assert rev_new and rev_new != rev_old and line["source_rev_now"] == rev_new
    staging = next(g for g in _gen_collections(fake) if g != live_1)
    assert _revisions_in(fake, staging) == {rev_old, rev_new}, "sibling kept, never swept"

    # Documented path through: abandon the refused build, retire explicitly.
    publish_state_path(progress, ALIAS).unlink()
    named = line["do"].partition("INGEST_RETIRE_DOCS=")[2].strip("'")
    assert named == f"{DOC_A}@{rev_old}"
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", named) == 0
    live_2 = fake.aliases[ALIAS]
    assert live_2 not in (live_1, staging)
    assert _revisions_in(fake, live_2) == {rev_new}
    assert _marker_revisions_in(fake, live_2) == {rev_new}, "no orphaned marker"
    assert _revisions_in(fake, live_1) == {rev_old}, "superseded generation retained"
    # The next ordinary run is steady state.
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_2


def test_relabel_after_inventory_loss_recovers_by_republishing_original_labels(tmp_path, monkeypatch, capsys):
    """With the inventory lost, a relabel is refused and names the catalog key; without that key
    recovery is: republish (forced) under the original labels to rebuild the inventory, then
    relabel."""
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    path = _build_doc_with_id(corpus, "doc_a", DOC_A)
    original = ("--vendor", "ibm", "--product", "zos", "--version", "2.5")
    relabel = ("--vendor", "ibm", "--product", "zos", "--version", "3.0")
    assert _run_main(monkeypatch, corpus, progress, *original) == 0
    live_1 = fake.aliases[ALIAS]
    rev_old = load_inventory(progress)[str(path)].source_rev
    progress.unlink()  # the inventory is lost

    [line] = _early_refusal(monkeypatch, capsys, corpus, progress, *relabel)
    assert line["do"].endswith(f"INGEST_RETIRE_DOCS='{DOC_A}@{rev_old}' and INGEST_AUTHORIZE_FROM_CATALOG=true")
    with pytest.raises(RuntimeError, match="no approved history"):
        _run_main(monkeypatch, corpus, progress, *relabel, "--retire-doc", f"{DOC_A}@{rev_old}")
    assert fake.aliases[ALIAS] == live_1, "refusals move no alias"

    assert _run_main(monkeypatch, corpus, progress, *original, "--reingest") == 0
    assert load_inventory(progress)[str(path)].source_rev == rev_old, "inventory rebuilt"
    live_2 = fake.aliases[ALIAS]
    assert _revisions_in(fake, live_2) == {rev_old}
    with pytest.raises(RuntimeError, match="unapproved revision"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", f"{DOC_A}@ibm|zos|9|{'f' * 64}")

    assert _run_main(monkeypatch, corpus, progress, *relabel) == 0
    live_3 = fake.aliases[ALIAS]
    rev_new = load_inventory(progress)[str(path)].source_rev
    assert rev_new != rev_old
    assert _revisions_in(fake, live_3) == {rev_new}
    assert _marker_revisions_in(fake, live_3) == {rev_new}, "no orphaned marker"
    assert _revisions_in(fake, live_1) == {rev_old}, "superseded generation retained"
    assert _run_main(monkeypatch, corpus, progress, *relabel) == 0
    assert fake.aliases[ALIAS] == live_3, "the next ordinary run is steady state"


def _lost_inventory_relabel(tmp_path, monkeypatch, fake):
    """Publish DOC_A under version 2.5, lose the progress file, then relabel to
    3.0, which is refused before a build. Returns (corpus, progress, path,
    relabel args, live, old revision)."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.inventory import load_inventory

    _publish_env(monkeypatch)
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inv.jsonl"
    path = _build_doc_with_id(corpus, "doc_a", DOC_A)
    labels = ("--vendor", "ibm", "--product", "zos")
    assert _run_main(monkeypatch, corpus, progress, *labels, "--version", "2.5") == 0
    live = fake.aliases[ALIAS]
    rev_old = load_inventory(progress)[str(path)].source_rev
    progress.unlink()  # the inventory is lost
    relabel = (*labels, "--version", "3.0")
    with pytest.raises(RuntimeError, match="^refused_before_embedding: "):
        _run_main(monkeypatch, corpus, progress, *relabel)
    return corpus, progress, path, relabel, live, rev_old


def test_authorize_from_catalog_retires_a_published_revision_after_inventory_loss(tmp_path, monkeypatch, capsys):
    """With the inventory lost, `--authorize-from-catalog` lets --retire-doc name a
    revision the live sealed catalog lists and verifies; without it the run refuses."""
    from rosetta.ingest.inventory import load_inventory

    fake = PublishFake()
    corpus, progress, path, relabel, live_1, rev_old = _lost_inventory_relabel(
        tmp_path, monkeypatch, fake
    )
    retire = ("--retire-doc", f"{DOC_A}@{rev_old}")
    with pytest.raises(RuntimeError, match="no approved history"):
        _run_main(monkeypatch, corpus, progress, *relabel, *retire)
    assert fake.aliases[ALIAS] == live_1, "without the flag the inventory is the only authority"

    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, *relabel, *retire, "--authorize-from-catalog") == 0
    lines = [line for line in capsys.readouterr().err.splitlines() if "retire_authorized_from_catalog" in line]
    assert len(lines) == 1 and rev_old in lines[0], "the catalog approval is logged, ids only"
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    rev_new = load_inventory(progress)[str(path)].source_rev
    assert _revisions_in(fake, live_2) == {rev_new}
    assert _marker_revisions_in(fake, live_2) == {rev_new}, "no orphaned marker"
    assert _revisions_in(fake, live_1) == {rev_old}, "superseded generation retained"

    assert _run_main(monkeypatch, corpus, progress, *relabel) == 0
    assert fake.aliases[ALIAS] == live_2, "the next ordinary run is steady state"
    assert rev_old not in _revisions_in(fake, live_2), "the retired revision stays retired"


@pytest.mark.parametrize("case", ["without_retire_doc", "not_in_catalog", "uncommitted"])
def test_authorize_from_catalog_refusals_mutate_nothing(tmp_path, monkeypatch, case):
    """No --retire-doc, an unlisted revision, or a listed one that no longer verifies
    each refuse with a fixed message and stable code, before any build."""
    fake = PublishFake()
    corpus, progress, _, relabel, live, rev_old = _lost_inventory_relabel(
        tmp_path, monkeypatch, fake
    )
    if case == "without_retire_doc":
        extra: tuple[str, ...] = ()
        code = "retire_catalog_requires_retire_doc"
    elif case == "not_in_catalog":
        extra = ("--retire-doc", f"{DOC_A}@ibm|zos|2.5|{'f' * 64}")
        code = "retire_not_in_catalog"
    else:
        extra = ("--retire-doc", f"{DOC_A}@{rev_old}")
        code = "retire_not_committed"
        damaged = next(p for p in fake.collections[live] if p.payload["source_rev"] == rev_old)
        fake.collections[live].remove(damaged)
    gens_before = _gen_collections(fake)
    with pytest.raises(RuntimeError) as excinfo:
        _run_main(monkeypatch, corpus, progress, *relabel, *extra, "--authorize-from-catalog")
    assert getattr(excinfo.value, "code", None) == code
    assert str(excinfo.value).startswith(f"{code}: ")
    assert "/" not in str(excinfo.value).split("(")[0], "fixed text, ids only"
    assert fake.aliases[ALIAS] == live
    assert _gen_collections(fake) == gens_before, "a refusal builds nothing"


def test_authorize_from_catalog_logs_nothing_when_the_inventory_approves(tmp_path, monkeypatch, capsys):
    """`retire_authorized_from_catalog` is logged only when the catalog, not the
    inventory, approved the revision."""

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    b_path = corpus / "doc_b.pdf"
    b_path.unlink()
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_B,
                     "--authorize-from-catalog") == 0
    err = capsys.readouterr().err
    assert '"action":"publish"' in err, "the run's own log lines are captured"
    assert _live_doc_ids(fake) == {DOC_A}
    assert "retire_authorized_from_catalog" not in err


def test_same_path_reissue_with_a_new_form_number_cuts_over_by_lineage(tmp_path, monkeypatch):
    """The path's inventory lineage names the replaced revision even under a new form
    number; no --retire-doc is needed."""
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    manual = corpus / "manual.pdf"
    _make_manual(manual, doc_id="GX28-1234-00", title="Original Issue")
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    old = load_inventory(progress)[str(manual)]
    assert old.doc_id == "GX28-1234-00" and old.source_rev

    _make_manual(manual, doc_id="SC33-5678-00", title="Reissued Manual")
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    new = load_inventory(progress)[str(manual)]
    assert new.doc_id == "SC33-5678-00" and new.source_rev != old.source_rev
    assert _live_doc_ids(fake) == {"SC33-5678-00", DOC_B}
    assert old.source_rev not in _revisions_in(fake, live_2)
    assert old.source_rev not in _marker_revisions_in(fake, live_2), "no orphaned marker"
    assert old.source_rev in _revisions_in(fake, live_1), "superseded generation retained"
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_2, "the next ordinary run is steady state"


# --- Refresh lineage over every complete revision of a path -----------------
#
# A changed document's first attempt can leave a latest record that names the
# new revision or nothing (error, empty, dry, or a republish after a hand
# rollback). The old revision, inherited from live, must still be replaced by
# the NEXT ORDINARY run: lineage covers every revision a complete record of the
# path stamped, plus the latest record's.


def _published_then_edited(tmp_path, monkeypatch):
    """Publish DOC_A at revision A, then change the file's bytes (same doc id).
    Returns (fake, corpus, progress, path, revision A, live generation)."""
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    path = corpus / "doc_a.pdf"
    rev_a = load_inventory(progress)[str(path)].source_rev
    assert rev_a and _revisions_in(fake, fake.aliases[ALIAS]) == {rev_a}
    _make_manual(path, doc_id=DOC_A, title="Revised Reference")
    return fake, corpus, progress, path, rev_a, fake.aliases[ALIAS]


def _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_old, live_old):
    """The next ordinary run publishes the walked revision alone: the old
    revision's points and markers are gone from the new live generation, the
    superseded generation is retained, and one more run is steady state."""
    from rosetta.ingest.inventory import load_inventory

    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]
    assert live != live_old
    rev_new = load_inventory(progress)[str(path)].source_rev
    assert rev_new and rev_new != rev_old
    assert _revisions_in(fake, live) == {rev_new}, "the old revision's points are gone"
    assert _marker_revisions_in(fake, live) == {rev_new}, "no orphaned marker"
    assert rev_old in _revisions_in(fake, live_old), "superseded generation retained"
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live, "the next ordinary run is steady state"
    return live


def test_failed_embed_of_a_changed_document_keeps_its_lineage(tmp_path, monkeypatch):
    """The changed document's embed fails (e.g. a gateway timeout), so
    its latest record is `error` with no source revision. The next ordinary
    run still replaces the published revision and cuts over."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)

    def failing_embed(*args, **kwargs):
        raise RuntimeError("injected embed failure")

    with monkeypatch.context() as m:
        m.setattr(run_ingest, "embed_batch", failing_embed)
        assert _run_main(monkeypatch, corpus, progress) == 1
    failed = load_inventory(progress)[str(path)]
    assert failed.status == "error" and failed.source_rev is None
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_storage_failure_before_the_lineage_delete_keeps_the_lineage(tmp_path, monkeypatch):
    """A storage failure in the refresh, before the lineage
    delete, records `error` stamped with the NEW revision. The next ordinary
    run still replaces the published revision and cuts over."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)

    def failing_delete(*args, **kwargs):
        raise RuntimeError("injected storage failure")

    with monkeypatch.context() as m:
        m.setattr(run_ingest, "delete_revision_completions", failing_delete)
        assert _run_main(monkeypatch, corpus, progress) == 1
    failed = load_inventory(progress)[str(path)]
    assert failed.status == "error" and failed.source_rev not in (None, rev_a)
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_empty_revision_then_a_fixed_file_keeps_the_lineage(tmp_path, monkeypatch):
    """The changed file is empty (no text), so its latest
    record is `empty`. The operator abandons the refused build and fixes the
    file; the next ordinary run replaces the published revision."""
    from rosetta.ingest.inventory import load_inventory
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)
    blank = pymupdf.open()
    blank.new_page()
    blank.save(path)
    blank.close()
    assert _run_main(monkeypatch, corpus, progress) == 1
    empty = load_inventory(progress)[str(path)]
    assert empty.status == "empty" and empty.source_rev not in (None, rev_a)
    assert fake.aliases[ALIAS] == live_1
    publish_state_path(progress, ALIAS).unlink()  # abandon the refused build

    _make_manual(path, doc_id=DOC_A, title="Fixed Reference")
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_dry_run_with_the_same_progress_file_keeps_the_lineage(tmp_path, monkeypatch):
    """A --dry-run sharing the progress file records `dry`
    for the changed document. The next real run replaces the published
    revision and cuts over."""
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--dry-run") == 0
    dry = load_inventory(progress)[str(path)]
    assert dry.status == "dry" and dry.source_rev not in (None, rev_a)
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_republish_after_a_hand_rollback_keeps_the_lineage(tmp_path, monkeypatch):
    """Revision B is published, then the operator swaps the
    alias back to A's generation by hand. The latest record names B, but the
    next build clones A's generation: the ordinary run replaces A again."""
    from rosetta.ingest.inventory import load_inventory
    from rosetta.ingest.qdrant_io import swap_alias_to

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_2 = fake.aliases[ALIAS]
    rev_b = load_inventory(progress)[str(path)].source_rev
    assert live_2 != live_1 and _revisions_in(fake, live_2) == {rev_b}
    swap_alias_to(fake, _settings(qdrant_collection=ALIAS), live_1, live_2)
    assert fake.aliases[ALIAS] == live_1
    live_3 = _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)
    assert live_3 != live_2, "a fresh generation, never the rolled-back one rebound"


def test_unreadable_changed_file_keeps_the_lineage(tmp_path, monkeypatch):
    """The changed file cannot be read on the first attempt: the run stops and
    writes nothing, so its latest record stays the published revision. Once
    readable, the next ordinary run replaces the published revision and cuts over."""
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)
    path.chmod(0)
    try:
        assert _run_main(monkeypatch, corpus, progress) == 1
    finally:
        path.chmod(0o644)
    kept = load_inventory(progress)[str(path)]
    assert kept.status == "upserted" and kept.source_rev == rev_a
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_failed_lineage_delete_keeps_the_lineage(tmp_path, monkeypatch):
    """Deleting the old revision's points raises before anything is deleted,
    so the record is `error` stamped with the new revision. The next ordinary
    run replaces the published revision and cuts over."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)

    def failing_delete(*args, **kwargs):
        raise RuntimeError("injected storage failure")

    with monkeypatch.context() as m:
        m.setattr(run_ingest, "delete_by_revision", failing_delete)
        assert _run_main(monkeypatch, corpus, progress) == 1
    failed = load_inventory(progress)[str(path)]
    assert failed.status == "error" and failed.source_rev not in (None, rev_a)
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_double_fault_across_an_abandoned_build_keeps_the_lineage(tmp_path, monkeypatch):
    """B's upsert writes part of its points and fails; the file then changes
    again, the operator abandons the refused build, and C's embed fails too.
    The next ordinary run still replaces the published revision A with C."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.inventory import load_inventory
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)
    real_upsert = run_ingest.upsert_chunks

    def partial_upsert(client, settings, parsed, chunks, vectors, *args, **kwargs):
        real_upsert(client, settings, parsed, chunks[:2], vectors[:2], *args, **kwargs)
        raise RuntimeError("injected partial upsert")

    def failing_embed(*args, **kwargs):
        raise RuntimeError("injected embed failure")

    with monkeypatch.context() as m:
        m.setattr(run_ingest, "upsert_chunks", partial_upsert)
        assert _run_main(monkeypatch, corpus, progress) == 1
    _make_manual(path, doc_id=DOC_A, title="Third Reference")
    with pytest.raises(RuntimeError, match="for different inputs"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == live_1
    publish_state_path(progress, ALIAS).unlink()  # abandon the refused build
    with monkeypatch.context() as m:
        m.setattr(run_ingest, "embed_batch", failing_embed)
        assert _run_main(monkeypatch, corpus, progress) == 1
    failed = load_inventory(progress)[str(path)]
    assert failed.status == "error" and failed.source_rev is None
    assert fake.aliases[ALIAS] == live_1
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_a_build_refused_under_latest_only_lineage_recovers_by_abandoning_it(tmp_path, monkeypatch):
    """A build refused under the older latest-record-only lineage still refuses on a
    plain rerun; removing the publish sidecar is the recovery."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, path, rev_a, live_1 = _published_then_edited(tmp_path, monkeypatch)

    def failing_embed(*args, **kwargs):
        raise RuntimeError("injected embed failure")

    with monkeypatch.context() as m:
        m.setattr(run_ingest, "complete_revision_history", lambda progress: {})  # latest record only
        with monkeypatch.context() as m2:
            m2.setattr(run_ingest, "embed_batch", failing_embed)
            assert _run_main(monkeypatch, corpus, progress) == 1
        _end_checks_only(m)  # as that release was
        with pytest.raises(RuntimeError, match="unmarked residue"):
            _run_main(monkeypatch, corpus, progress)
    with pytest.raises(RuntimeError, match="unmarked residue"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == live_1
    publish_state_path(progress, ALIAS).unlink()
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_a, live_1)


def test_lineage_never_takes_a_revision_another_path_serves(tmp_path, monkeypatch):
    """Path q serves path p's old bytes (revision A); when p changes again, p's history
    must not delete q's revision A."""
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    path = corpus / "doc_a.pdf"
    rev_a = load_inventory(progress)[str(path)].source_rev
    a_bytes = tmp_path / "a-copy.pdf"
    shutil.copyfile(path, a_bytes)  # the original revision's exact bytes
    _make_manual(path, doc_id=DOC_A, title="Revised Reference")
    assert _run_main(monkeypatch, corpus, progress) == 0  # p publishes B
    rev_b = load_inventory(progress)[str(path)].source_rev
    other = corpus / f"{DOC_B}_copy.pdf"
    shutil.copyfile(a_bytes, other)
    assert _run_main(monkeypatch, corpus, progress) == 0  # q publishes A
    q = load_inventory(progress)[str(other)]
    assert q.source_rev == rev_a and q.doc_id == DOC_B
    live_q = fake.aliases[ALIAS]
    assert _revisions_in(fake, live_q) == {rev_a, rev_b}

    _make_manual(path, doc_id=DOC_A, title="Third Reference")
    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]
    rev_c = load_inventory(progress)[str(path)].source_rev
    assert rev_c not in (rev_a, rev_b)
    assert _revisions_in(fake, live) == {rev_a, rev_c}, "q's revision A is never p's lineage"
    assert _marker_revisions_in(fake, live) == {rev_a, rev_c}
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live


@pytest.mark.parametrize(("ancestor_points", "written", "stale"), [
    (3, {0, 1, 2}, 0),
    (3, {0, 2}, 1),
    (150, set(range(150)), 0),
    (150, set(range(100)), 1),
], ids=["every_id_written", "one_id_after_the_first_missing", "every_id_of_two_pages_written",
        "an_id_of_the_second_page_missing"])
def test_a_marker_of_the_ancestor_counts_while_the_ancestor_holds_a_point_the_staging_lacks(
        ancestor_points, written, stale):
    """A staging started without the ancestor's points: a marker bound to the ancestor under
    other rules, whose revision has no point under its document id here, counts as long as the
    ancestor holds any point of that revision under an id the staging does not hold, wherever
    in the read of the ancestor that point comes."""
    from rosetta.ingest.completion import stale_completion_markers

    fake = PublishFake()
    settings = _settings(qdrant_collection="staging", ingest_scan_page_size=100)
    earlier = {"doc_id": "DOC_EARLIER", "source_rev": "rev1"}
    fake.collections["live"] = [SimpleNamespace(id=f"id-{n}", payload=dict(earlier)) for n in range(ancestor_points)]
    fake.collections["staging"] = [SimpleNamespace(id=f"id-{n}", payload={"doc_id": "DOC_NOW", "source_rev": "rev1"})
                                   for n in sorted(written)]
    fake.collections["staging__completions"] = [SimpleNamespace(id="marker", payload={
        **earlier, "manifest_digest": "old", "target_collection": "live", "rules_v": "earlier"})]
    count, _ = stale_completion_markers(fake, settings, "new_digest", require_stored_points=True,
                                        ancestor="live", rules_v="current")
    assert count == stale


def test_stale_completion_markers_revision_scoped_exclusion():
    """stale_completion_markers excuses only the retired revision,
    not retained sibling revisions of the same document."""
    from rosetta.ingest.completion import stale_completion_markers

    fake = PublishFake()
    settings = _settings(qdrant_collection="coll")
    completions = "coll__completions"
    fake.collections[completions] = [
        SimpleNamespace(
            id="p1",
            payload={"doc_id": "DOC_A", "source_rev": "rev1", "manifest_digest": "old"},
        ),
        SimpleNamespace(
            id="p2",
            payload={"doc_id": "DOC_A", "source_rev": "rev2", "manifest_digest": "old"},
        ),
    ]
    retire_plan = {"DOC_A": {"revs": {"rev1"}, "whole": False}}
    count, labels = stale_completion_markers(
        fake,
        settings,
        "new_digest",
        exclude_doc_ids=frozenset({"DOC_A"}),
        retire_plan=retire_plan,
    )
    assert count == 1
    assert "DOC_A@rev2" in labels

    retire_plan_whole = {"DOC_A": {"revs": {"rev1", "rev2"}, "whole": True}}
    count_whole, labels_whole = stale_completion_markers(
        fake,
        settings,
        "new_digest",
        exclude_doc_ids=frozenset({"DOC_A"}),
        retire_plan=retire_plan_whole,
    )
    assert count_whole == 0
    assert labels_whole == []


@pytest.mark.parametrize(
    ("changed_representation", "damage"),
    [(False, damage) for damage in (None, "text", "point", "marker", "marker_digest")]
    + [(True, None)],
)
def test_forced_build_retry_keeps_verified_document_checkpoint(tmp_path, monkeypatch, changed_representation, damage):
    import json

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    _publish_env(monkeypatch)
    monkeypatch.setenv("INGEST_UPSERT_STREAMS", "1")
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inv.jsonl"
    _two_doc_corpus(corpus)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]
    live_before = [p.model_dump() for p in fake.collections[live]]
    if changed_representation:
        monkeypatch.setenv("EMBED_MODEL_REVISION", "new-synthetic-revision")

    original_parse = run_ingest._parse_one
    parsed = []

    def capture_parse(args):
        parsed.append(Path(args[0]).stem)
        return original_parse(args)

    original_upsert = run_ingest._upsert_one
    upserted = []

    def failing_upsert(doc, *args, **kwargs):
        if doc.doc_id == DOC_B:
            raise RuntimeError("synthetic connection interruption")
        upserted.append(doc.doc_id)
        return original_upsert(doc, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_parse_one", capture_parse)
    monkeypatch.setattr(run_ingest, "_upsert_one", failing_upsert)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 1
    assert sorted(parsed) == ["doc_a", "doc_b"]  # New forced build must redo both.
    assert upserted == [DOC_A]
    assert fake.aliases[ALIAS] == live
    assert [p.model_dump() for p in fake.collections[live]] == live_before
    state_path = publish_state_path(progress, ALIAS)
    staging = json.loads(state_path.read_text())["staging"]
    checkpoint = [p.model_dump() for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A]
    if damage == "text":
        next(p for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A).payload["text"] = "Corrupt stored text"
    elif damage == "point":
        point = next(p for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A)
        fake.collections[staging].remove(point)
    elif damage in ("marker", "marker_digest", "wrong_target"):
        markers = fake.collections[staging + "__completions"]
        marker = next(p for p in markers if p.payload.get("doc_id") == DOC_A and p.payload.get("target_collection") == staging)
        if damage == "marker":
            markers.remove(marker)
        elif damage == "marker_digest":
            marker.payload["manifest_digest"] = "stale-contract"
        else:
            marker.payload["target_collection"] = live
    parsed.clear()

    def capture_upsert(doc, *args, **kwargs):
        upserted.append(doc.doc_id)
        return original_upsert(doc, *args, **kwargs)

    upserted.clear()
    monkeypatch.setattr(run_ingest, "_upsert_one", capture_upsert)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert sorted(parsed) == (["doc_a", "doc_b"] if damage else ["doc_b"])
    assert sorted(upserted) == ([DOC_A, DOC_B] if damage else [DOC_B])
    assert fake.aliases[ALIAS] == staging and not state_path.exists()
    if damage is None:
        assert [p.model_dump() for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A] == checkpoint
    assert [p.model_dump() for p in fake.collections[live]] == live_before
    parsed.clear()
    upserted.clear()
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert parsed == upserted == []  # The next ordinary operation is read-only.
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert sorted(parsed) == ["doc_a", "doc_b"]  # A new deliberate repair still rebuilds all.


def test_interrupted_first_build_resumes_only_under_explicit_reingest(tmp_path, monkeypatch):
    """A plain retry of an interrupted first build refuses before any parse or write;
    --reingest reuses the verified checkpoint and publishes once."""
    import json

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    _publish_env(monkeypatch)
    monkeypatch.setenv("INGEST_UPSERT_STREAMS", "1")
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inv.jsonl"
    _two_doc_corpus(corpus)

    original_parse = run_ingest._parse_one
    original_upsert = run_ingest._upsert_one
    parsed: list[str] = []
    upserted: list[str] = []

    def capture_parse(args):
        parsed.append(Path(args[0]).stem)
        return original_parse(args)

    def failing_upsert(doc, *args, **kwargs):
        if doc.doc_id == DOC_B:
            raise RuntimeError("synthetic connection interruption")
        upserted.append(doc.doc_id)
        return original_upsert(doc, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_parse_one", capture_parse)
    monkeypatch.setattr(run_ingest, "_upsert_one", failing_upsert)
    assert _run_main(monkeypatch, corpus, progress) == 1
    assert ALIAS not in fake.aliases  # No partial corpus is ever published.
    state_path = publish_state_path(progress, ALIAS)
    staging = json.loads(state_path.read_text())["staging"]
    checkpoint = [p.model_dump() for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A]
    assert checkpoint and upserted == [DOC_A]

    def capture_upsert(doc, *args, **kwargs):
        upserted.append(doc.doc_id)
        return original_upsert(doc, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_upsert_one", capture_upsert)
    stored = {name: [p.model_dump() for p in points] for name, points in fake.collections.items()}
    parsed.clear()
    upserted.clear()
    with pytest.raises(RuntimeError, match="unfinished representation migration"):
        _run_main(monkeypatch, corpus, progress)
    assert parsed == upserted == []
    assert {name: [p.model_dump() for p in points] for name, points in fake.collections.items()} == stored
    assert ALIAS not in fake.aliases

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert parsed == ["doc_b"] and upserted == [DOC_B]
    assert fake.aliases[ALIAS] == staging and not state_path.exists()
    assert [p.model_dump() for p in fake.collections[staging] if p.payload.get("doc_id") == DOC_A] == checkpoint
    parsed.clear()
    upserted.clear()
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert parsed == upserted == []


@pytest.mark.parametrize("after_commit", [False, True])
def test_forced_retry_after_all_checkpoints_does_no_embedding(tmp_path, monkeypatch, after_commit):

    from rosetta.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    monkeypatch.setenv("EMBED_MODEL_REVISION", "new-synthetic-revision")
    real_commit = run_ingest._commit_migration_representation

    def interrupted_commit(*args, **kwargs):
        if after_commit:
            real_commit(*args, **kwargs)
        raise RuntimeError("synthetic crash around commit")

    monkeypatch.setattr(run_ingest, "_commit_migration_representation", interrupted_commit)
    with pytest.raises(RuntimeError, match="synthetic crash around commit"):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert fake.aliases[ALIAS] == live
    monkeypatch.setattr(run_ingest, "_commit_migration_representation", real_commit)

    def no_more_embedding(*args, **kwargs):
        raise AssertionError("all documents already have durable verified checkpoints")

    monkeypatch.setattr(run_ingest, "_parse_one", no_more_embedding)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] != live
    assert _run_main(monkeypatch, corpus, progress) == 0


# ------------------------------------------- staging distribution gate
class _DistFake:

    def __init__(self, params_by_collection=None, missing=(), get_error=None):
        self.params_by_collection = dict(params_by_collection or {})
        self.missing = set(missing)
        self.get_error = get_error

    def collection_exists(self, name):
        return name not in self.missing

    def get_collection(self, name):
        if self.get_error is not None:
            raise self.get_error
        if name not in self.params_by_collection:
            raise RuntimeError(f"collection {name} not found")
        params = self.params_by_collection[name]
        return SimpleNamespace(config=SimpleNamespace(params=params))


def _dist_settings(staging="genA", **overrides):
    kw = {
        "embed_mode": "hash",
        "qdrant_collection": staging,
        "qdrant_shard_number": 6,
        "qdrant_replication_factor": 3,
        "qdrant_write_consistency_factor": 2,
        "_env_file": None,
    }
    kw.update(overrides)
    return Settings(**kw)


def _dist_params(shards=6, rf=3, w=2):
    return SimpleNamespace(
        shard_number=shards, replication_factor=rf, write_consistency_factor=w
    )


def test_staging_distribution_gate_passes_only_the_selected_policy():
    staging = "genA"
    # No policy: passthrough, even with nothing stored.
    assert verify_staging_distribution(_DistFake(missing=(staging, f"{staging}__completions")), _settings()) == []
    matching = _DistFake({staging: _dist_params(), f"{staging}__completions": _dist_params()})
    assert verify_staging_distribution(matching, _dist_settings(staging)) == []
    # A partial explicit selection gates only its keys; unselected keys, even
    # wildly different, do not block.
    odd = _DistFake({
        staging: _dist_params(shards=99, rf=3, w=2),
        f"{staging}__completions": _dist_params(shards=99, rf=3, w=2),
    })
    partial = _settings(qdrant_collection=staging, qdrant_replication_factor=3, _env_file=None)
    assert verify_staging_distribution(odd, partial) == []


def _unreadable_dist_fake():
    fake = _DistFake(get_error=RuntimeError("config read failed"))
    fake.collection_exists = lambda _name: True  # type: ignore[method-assign]
    return fake


@pytest.mark.parametrize(
    "case",
    ["false-ha-corpus", "control-only", "unknown-values", "missing-collection", "unreadable-collection", "wrong-shard-layout"],
)
def test_staging_distribution_gate_refuses_mismatched_or_unverifiable_layouts(case):
    """Three peers mean nothing with one copy; the paired control collection
    gates cutover too; unlike the lenient ingest check, publication never
    certifies an unknown topology; refusals name the migration class."""
    staging = "genA"
    controls = f"{staging}__completions"
    one_copy = _dist_settings(staging, qdrant_write_consistency_factor=1)
    unknown = SimpleNamespace(shard_number=None, replication_factor=None, write_consistency_factor=None)
    fake, settings, needles = {
        "false-ha-corpus": (
            _DistFake({staging: _dist_params(6, 1, 1), controls: _dist_params()}),
            one_copy, ["replication_factor=1", "snapshot-gated", staging]),
        "control-only": (
            _DistFake({staging: _dist_params(), controls: _dist_params(6, 1, 1)}),
            one_copy, [controls, "replication_factor=1"]),
        "unknown-values": (
            _DistFake({staging: unknown, controls: _dist_params()}),
            _dist_settings(staging), ["unknown/unreadable"]),
        "missing-collection": (
            _DistFake({controls: _dist_params()}, missing=(staging,)),
            _dist_settings(staging), ["absent"]),
        "unreadable-collection": (
            _unreadable_dist_fake(), _dist_settings(staging), ["unreadable"]),
        "wrong-shard-layout": (
            _DistFake({staging: _dist_params(shards=3), controls: _dist_params(shards=3)}),
            _dist_settings(), ["shard-layout change", "rebuilt generation"]),
    }[case]
    text = "\n".join(verify_staging_distribution(fake, settings))
    assert text
    for needle in needles:
        assert needle in text, needle


class _PlacementFake:
    """Per-endpoint client double for the ACTIVE-copy gate: cluster_status
    plus collection_cluster_info, with failure injection per method."""

    def __init__(
        self,
        *,
        peer_id,
        members=(101, 202, 303),
        consensus="working",
        status_error=None,
        infos=None,
        info_error=None,
    ):
        self._peer_id = peer_id
        self._members = members
        self._consensus = consensus
        self._status_error = status_error
        self._infos = dict(infos or {})
        self._info_error = info_error

    def cluster_status(self):
        if self._status_error is not None:
            raise self._status_error
        return SimpleNamespace(
            status="enabled",
            peer_id=self._peer_id,
            peers={str(p): SimpleNamespace(uri=f"http://peer{p}:6335") for p in self._members},
            consensus_thread_status=SimpleNamespace(
                consensus_thread_status=self._consensus
            ),
        )

    def collection_cluster_info(self, name):
        if self._info_error is not None:
            raise self._info_error
        return self._infos[name]


def _placement_info(peer_id, shard_count, local_states, *, transfers=()):

    return models.CollectionClusterInfo(
        peer_id=peer_id,
        shard_count=shard_count,
        local_shards=[
            models.LocalShardInfo(
                shard_id=shard_id, points_count=10, state=models.ReplicaState[state]
            )
            for shard_id, state in local_states
        ],
        remote_shards=[],
        shard_transfers=[
            models.ShardTransferInfo(shard_id=shard_id, **{"from": src}, to=dst, sync=False)
            for shard_id, src, dst in transfers
        ],
    )


def _healthy_placement_map(staging="genA", peers=(101, 202, 303)):
    from rosetta.ingest.completion import completion_collection_for

    control = completion_collection_for(staging)
    mapping = {}
    for index, peer in enumerate(peers):
        infos = {
            name: _placement_info(
                peer, 6, [(shard, "ACTIVE") for shard in range(6)]
            )
            for name in (staging, control)
        }
        mapping[f"http://peer{index}:6333"] = _PlacementFake(peer_id=peer, infos=infos)
    return mapping


def _placement_settings(staging="genA", **overrides):
    kw = {
        "embed_mode": "hash",
        "qdrant_collection": staging,
        "qdrant_shard_number": 6,
        "qdrant_replication_factor": 3,
        "qdrant_write_consistency_factor": 2,
        "_env_file": None,
    }
    kw.update(overrides)
    return Settings(**kw)


def test_staging_placement_gate_passes_healthy_and_single_node_profiles():
    assert Settings(_env_file=None).qdrant_peer_endpoints() == ()
    parsed = Settings(_env_file=None, qdrant_peer_urls="http://a:6333, http://b:6333 ,,")
    assert parsed.qdrant_peer_endpoints() == ("http://a:6333", "http://b:6333")
    assert verify_staging_placement({}, _settings()) == []
    assert verify_staging_placement(_healthy_placement_map(), _placement_settings()) == []

    class _Standalone:
        def cluster_status(self):
            return SimpleNamespace(status="disabled")

        def collection_cluster_info(self, name):
            return _placement_info(999, 1, [(0, "ACTIVE")])

    # The explicit 1/1/1 profile judges its single ACTIVE copy through its one
    # endpoint — a standalone server reports no cluster peer id.
    single = _settings(
        qdrant_collection="genA", qdrant_shard_number=1, qdrant_replication_factor=1,
        qdrant_write_consistency_factor=1,
    )
    assert verify_staging_placement({"http://127.0.0.1:6333": _Standalone()}, single) == []

    class _Down:
        def cluster_status(self):
            raise ConnectionError("refused")

        def collection_cluster_info(self, name):
            raise ConnectionError("refused")

    problems = verify_staging_placement({"http://127.0.0.1:6333": _Down()}, single)
    assert any("unreachable" in p for p in problems)


@pytest.mark.parametrize(
    "case",
    ["partial-policy", "no-endpoints", "too-few-endpoints", "unreachable-peer", "duplicate-peer",
     "transfer-in-progress", "under-replicated-shard"],
)
def test_staging_placement_gate_refuses_unverifiable_or_degraded_copies(case):
    """Without the full policy tuple, with zero observations, or with a dead peer,
    Service posing as a copy, running transfer or stale replica, cutover waits."""
    healthy = _healthy_placement_map()
    urls = list(healthy)
    infos = dict(healthy[urls[0]]._infos)
    mapping, settings, needles = healthy, _placement_settings("genA"), []
    if case == "partial-policy":
        settings = _settings(qdrant_collection="genA", qdrant_replication_factor=3)
        needles = ["partial policy"]
    elif case == "no-endpoints":
        mapping, needles = {}, ["QDRANT_PEER_URLS", "entry endpoint"]
    elif case == "too-few-endpoints":
        mapping, needles = {urls[0]: healthy[urls[0]]}, ["cannot hold replication_factor=3"]
    elif case == "unreachable-peer":
        mapping[urls[2]] = _PlacementFake(
            peer_id=None, status_error=ConnectionError("refused"), info_error=ConnectionError("refused"))
        needles = ["degraded"]
    elif case == "duplicate-peer":
        mapping[urls[2]] = _PlacementFake(peer_id=101, infos=infos)
        needles = ["distinct peer id"]
    elif case == "transfer-in-progress":
        infos["genA"] = _placement_info(
            101, 6, [(shard, "ACTIVE") for shard in range(6)], transfers=[(0, 101, 202)])
        mapping[urls[0]] = _PlacementFake(peer_id=101, infos=infos)
        needles = ["recovering"]
    else:
        infos["genA"] = _placement_info(101, 6, [(s_, "ACTIVE") for s_ in range(1, 6)] + [(0, "DEAD")])
        mapping[urls[0]] = _PlacementFake(peer_id=101, infos=infos)
        needles = ["genA"]
    text = "\n".join(verify_staging_placement(mapping, settings))
    assert text
    for needle in needles:
        assert needle in text, needle
    if case == "under-replicated-shard":
        assert "degraded" in text or "2/3" in text


@pytest.mark.parametrize(
    ("operation", "gate"),
    [
        ("repair", gate)
        for gate in (
            "check_ingest_compatible", "verify_all_complete", "read_build_binding",
        )
    ]
    + [("retire", "verify_all_complete")],
)
def test_failed_post_cutover_revalidation_preserves_finalization(
    tmp_path, monkeypatch, operation, gate
):
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path
    from tests.helpers_publication_lifecycle import _records

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    removed = corpus / "doc_b.pdf"
    old = fake.aliases[ALIAS]
    retained = (_records(fake, old), _records(fake, old + "__completions"))
    extra = ("--reingest",)
    if operation == "retire":
        removed.unlink()
        extra = ("--retire-doc", DOC_B)

    original_swap = run_ingest.swap_alias_to

    def after_cutover(*args, **kwargs):
        original_swap(*args, **kwargs)
        raise RuntimeError("interrupted finalization")

    with monkeypatch.context() as patch:
        patch.setattr(run_ingest, "swap_alias_to", after_cutover)
        with pytest.raises(RuntimeError, match="interrupted finalization"):
            _run_main(monkeypatch, corpus, progress, *extra)
    current = fake.aliases[ALIAS]
    assert current != old
    state_path = publish_state_path(progress, ALIAS)
    saved_state = state_path.read_bytes()
    saved_progress = progress.read_bytes()
    published = (_records(fake, current), _records(fake, current + "__completions"))

    def unavailable(*args, **kwargs):
        raise RuntimeError("unavailable certification evidence")

    with monkeypatch.context() as patch:
        patch.setattr(run_ingest, gate, unavailable)
        with pytest.raises(RuntimeError, match="unavailable certification evidence"):
            _run_main(monkeypatch, corpus, progress, *extra)
    assert state_path.exists(), "failed revalidation consumed the recovery sidecar"
    assert state_path.read_bytes() == saved_state
    assert progress.read_bytes() == saved_progress, "failed revalidation committed retirement"
    assert fake.aliases[ALIAS] == current
    assert (_records(fake, current), _records(fake, current + "__completions")) == published

    assert _run_main(monkeypatch, corpus, progress, *extra) == 0
    assert not state_path.exists()
    for _ in range(2):
        assert _run_main(monkeypatch, corpus, progress) == 0
        assert fake.aliases[ALIAS] == current
        assert (_records(fake, current), _records(fake, current + "__completions")) == published
        assert (_records(fake, old), _records(fake, old + "__completions")) == retained


@pytest.mark.parametrize("damage", ["version_bool", "plan_list", "revs_string", "old_legacy_field", "missing_whole", "extra_entry_field", "empty_selection", "request_number", "plan_extra_doc", "duplicate_key",
    "request_empty", "entry_scalar", "whole_widened", "partial_widened", "missing_previous"])
def test_corrupt_publish_record_refuses_without_rewriting(tmp_path, damage):
    import json

    from rosetta.ingest.publish import (
        publish_state_path,
        read_publish_state,
        write_publish_state,
    )

    progress = tmp_path / "progress.jsonl"
    write_publish_state(
        progress,
        build_attempt(
            ALIAS, ALIAS + "__genbuild", "build", "corpus",
            retire_plan={"Manual Alpha": {"revs": {"rev-1"}, "whole": False}},
            retire_docs=("Manual Alpha@rev-1",),
        ),
    )
    path = publish_state_path(progress, ALIAS)
    record = json.loads(path.read_text())
    entry = record["retire_plan"]["Manual Alpha"]
    if damage == "version_bool":
        record["version"] = True
    elif damage == "version_float":
        record["version"] = 1.0
    elif damage == "plan_list":
        record["retire_plan"] = []
    elif damage == "entry_scalar":
        record["retire_plan"]["Manual Alpha"] = "discard me"
    elif damage == "revs_string":
        entry["revs"] = "rev-1"
    elif damage == "revs_nested":
        entry["revs"] = [["rev-1"]]
    elif damage == "revs_number":
        entry["revs"] = [1]
    elif damage == "old_legacy_field":
        entry["legacy"] = False  # a sidecar from before revision-less support was removed
    elif damage == "whole_number":
        entry["whole"] = 1
    elif damage == "missing_whole":
        del entry["whole"]
    elif damage == "extra_entry_field":
        entry["all_revisions"] = True
    elif damage == "empty_doc":
        record["retire_plan"][""] = record["retire_plan"].pop("Manual Alpha")
    elif damage == "empty_selection":
        entry["revs"] = []
    elif damage == "requests_string":
        record["retire_docs"] = "Manual Alpha@rev-1"
    elif damage == "request_number":
        record["retire_docs"] = [1]
    elif damage == "request_empty":
        record["retire_docs"] = ["Manual Alpha@"]
    elif damage == "plan_extra_doc":
        record["retire_plan"]["Unrequested"] = dict(entry)
    elif damage == "partial_widened":
        entry["revs"] = ["rev-1", "rev-2"]
    elif damage == "whole_widened":
        entry["whole"] = True
    elif damage == "missing_previous":
        del record["previous"]
    raw = json.dumps(record)
    if damage == "duplicate_key":
        raw = raw.replace('"whole": false', '"whole": false, "whole": true')
    path.write_text(raw)
    with pytest.raises(RuntimeError, match="publish state"):
        read_publish_state(progress, ALIAS)
    assert path.read_text() == raw, damage



@pytest.mark.parametrize("record", ["every_field", "required_fields", "old_format"])
def test_a_publish_record_reads_back_as_the_build_attempt_it_was_written_from(tmp_path, record):
    """Every field of the type has its place in the file under its own name; a field that is
    not set is absent from it. A record of the old format is read, with no build identity, so
    that the generations it names stay protected."""
    from dataclasses import fields, replace

    from rosetta.ingest.publish import (
        BuildAttempt,
        publish_state_path,
        read_publish_state,
        write_publish_state,
    )

    progress = tmp_path / "progress.jsonl"
    path = publish_state_path(progress, ALIAS)
    attempt = build_attempt(ALIAS, ALIAS + "__genbuild", "build", "corpus")
    if record != "required_fields":
        attempt = replace(
            attempt, previous=ALIAS + "__genlive", forced=False, dense_reuse="revoking", server_copy=True,
            retire_docs=(" Manual Alpha ", "Manual Beta@rev-3"), retire_plan={
                "Manual Alpha": {"revs": {"rev-1", "rev-2"}, "whole": True},
                "Manual Beta": {"revs": {"rev-3"}, "whole": False},
            })
    if record == "every_field":
        attempt = replace(attempt, uncopied=True, deferred_optimizers=3, unproven_carry=True)
    write_publish_state(progress, attempt)
    stored = json.loads(path.read_text())
    if record == "every_field":
        assert set(stored) == {field.name for field in fields(BuildAttempt)} | {"version"}
        assert stored["server_copy"] == "started" and stored["uncopied"] is True
    elif record == "required_fields":
        assert set(stored) == {"version", "alias", "staging", "gen_fp", "corpus_fp", "build_id", "previous", "forced"}
    else:
        del stored["build_id"], stored["previous"]
        path.write_text(json.dumps({**stored, "version": 1}))
        attempt = replace(attempt, build_id="", previous=None)
    assert read_publish_state(progress, ALIAS) == attempt


def test_a_record_write_that_is_cut_off_leaves_the_record_before_it(tmp_path, monkeypatch):
    """Cut off halfway through its bytes, or before the new file takes the name: the recorded
    build is the one of the last finished write, and the next write goes through."""
    from dataclasses import replace

    from rosetta.ingest.publish import read_publish_state, write_publish_state

    progress = tmp_path / "progress.jsonl"
    before = build_attempt(ALIAS, ALIAS + "__genbuild", "build", "corpus")
    after = replace(before, uncopied=True, dense_reuse="on")
    write_publish_state(progress, before)
    real_write = Path.write_text

    def half(self, data, **kwargs):
        real_write(self, data[:len(data) // 2], **kwargs)
        raise KeyboardInterrupt

    def unnamed(self, target):
        raise KeyboardInterrupt

    for step, cut_off in (("write_text", half), ("replace", unnamed)):
        with monkeypatch.context() as patched:
            patched.setattr(Path, step, cut_off)
            with pytest.raises(KeyboardInterrupt):
                write_publish_state(progress, after)
        assert read_publish_state(progress, ALIAS) == before, step
    write_publish_state(progress, after)
    assert read_publish_state(progress, ALIAS) == after


def _exercise_corrupt_retirement_retry(tmp_path, monkeypatch, client, alias):
    import json

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path
    from tests.helpers_publication_lifecycle import TEXTS, _records, _write_source

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    for name, text in TEXTS.items():
        _write_source(corpus, name, text)
    progress = tmp_path / "progress.jsonl"
    _publish_env(monkeypatch)
    monkeypatch.setenv("QDRANT_COLLECTION", alias)
    monkeypatch.setenv("DENSE_DIM", "256")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: client)

    def run(*args):
        return _run_main(monkeypatch, corpus, progress, *args)

    def target():
        return next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias)

    assert run() == 0
    live = target()
    (corpus / "beta.pdf").unlink()

    def interrupt(*args, **kwargs):
        raise RuntimeError("interrupted before retirement deletion")

    with monkeypatch.context() as patch:
        patch.setattr(run_ingest, "apply_approved_removals", interrupt)
        with pytest.raises(RuntimeError, match="interrupted before retirement deletion"):
            run("--retire-doc", "beta")
    state_path = publish_state_path(progress, alias)
    valid = state_path.read_bytes()
    state = json.loads(valid)
    staging = state["staging"]
    collections = (live, live + "__completions", staging, staging + "__completions")
    before = {name: _records(client, name) for name in collections}
    progress_before = progress.read_bytes()
    state["retire_plan"]["beta"]["whole"] = "false"
    state_path.write_text(json.dumps(state))
    corrupt = state_path.read_bytes()
    with pytest.raises(RuntimeError, match="invalid retirement authorization in publish state"):
        run("--retire-doc", "beta")
    assert target() == live
    assert state_path.read_bytes() == corrupt
    assert progress.read_bytes() == progress_before
    assert {name: _records(client, name) for name in collections} == before

    # Restoring the original record is an explicit test recovery, never a parser fallback.
    state_path.write_bytes(valid)
    assert run("--retire-doc", "beta") == 0
    assert target() == staging
    assert not state_path.exists()
    published = (_records(client, staging), _records(client, staging + "__completions"))
    assert [(p["doc_id"], p["text"]) for p, _ in published[0].values()] == [("alpha", TEXTS["alpha"])]
    for _ in range(2):
        assert run() == 0
        assert target() == staging
        assert (_records(client, staging), _records(client, staging + "__completions")) == published
        assert _records(client, live) == before[live]
        assert _records(client, live + "__completions") == before[live + "__completions"]


def test_corrupt_retirement_retry_preserves_stored_state(tmp_path, monkeypatch):
    _exercise_corrupt_retirement_retry(tmp_path, monkeypatch, PublishFake(), ALIAS)


def _exercise_build_uuid_recovery(tmp_path, monkeypatch, fake, alias):
    import json
    import uuid

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path
    from tests.helpers_publication_lifecycle import _records

    _publish_env(monkeypatch)
    monkeypatch.setenv("QDRANT_COLLECTION", alias)
    monkeypatch.setenv("DENSE_DIM", "256")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inventory.jsonl"
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    sidecar = publish_state_path(progress, alias)
    create = fake.create_collection
    allocated = []

    def require_allocation(*args, **kwargs):
        state = json.loads(sidecar.read_text())
        # Version 3 exactly while the record holds an optimizer value to restore.
        assert state["version"] == (3 if "deferred_optimizers" in state else 2)
        assert str(uuid.UUID(state["build_id"])) == state["build_id"]
        allocated.append(state["build_id"])
        return create(*args, **kwargs)

    monkeypatch.setattr(fake, "create_collection", require_allocation)
    swap = run_ingest.swap_alias_to
    def fail_swap(*args, **kwargs):
        raise RuntimeError("injected swap failure")
    monkeypatch.setattr(run_ingest, "swap_alias_to", fail_swap)
    with pytest.raises(RuntimeError, match="injected swap failure"):
        _run_main(monkeypatch, corpus, progress)
    state = json.loads(sidecar.read_text())
    build_id = state["build_id"]
    physical = state["staging"]
    assert allocated and set(allocated) == {build_id}
    def aliases():
        return {a.alias_name: a.collection_name for a in fake.get_aliases().aliases}

    assert not any(name == alias or name.startswith(alias + "__build_") for name in aliases())
    frozen = (_records(fake, physical), _records(fake, physical + "__completions"))
    receipts = [p for p, _ in frozen[1].values() if p.get("record_type") == "publication-metadata"]
    assert len(receipts) == 1
    assert receipts[0]["build_id"] == build_id
    assert receipts[0]["build_schema"] == 3
    assert receipts[0]["data_collection"] == physical
    assert receipts[0]["logical_alias"] == alias

    monkeypatch.setattr(run_ingest, "swap_alias_to", swap)
    with monkeypatch.context() as patch:
        def refuse_mutation(*args, **kwargs):
            pytest.fail("sealed retry or ordinary read-only run mutated stored points")
        for method in ("create_collection", "upsert", "delete", "recover_snapshot"):
            patch.setattr(fake, method, refuse_mutation)
        for extra in (("--reingest",), (), ()):
            assert _run_main(monkeypatch, corpus, progress, *extra) == 0
            assert not sidecar.exists()
            assert (_records(fake, physical), _records(fake, physical + "__completions")) == frozen
    assert {name: target for name, target in aliases().items()
            if name == alias or name.startswith(alias + "__build_")} == {
        alias: physical,
        f"{alias}__build_{build_id}": physical,
        f"{alias}__build_{build_id}__completions": physical + "__completions",
    }
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    successor = aliases()[alias]
    assert successor != physical
    assert (_records(fake, physical), _records(fake, physical + "__completions")) == frozen
    successor_receipts = [p for p, _ in _records(fake, successor + "__completions").values()
                          if p.get("record_type") == "publication-metadata"]
    assert len(successor_receipts) == 1
    assert successor_receipts[0]["build_id"] != build_id
    assert aliases()[f"{alias}__build_{build_id}"] == physical


def test_build_uuid_precedes_writes_and_sealed_retry_is_read_only(tmp_path, monkeypatch):
    _exercise_build_uuid_recovery(tmp_path, monkeypatch, PublishFake(), ALIAS)


@pytest.mark.parametrize(
    ("damage", "match"),
    [
        ("version", None),
        ("uuid", None),
        ("predecessor", None),
        ("build-control", None),
        ("partial-alias", None),
        ("missing-control", None),
        ("lost-document", "seal|build control"),
        ("sparse", "seal|build control"),
        ("control", "seal|build control"),
        ("seal-missing", "seal|build control"),
        ("seal-schema", "seal|build control"),
    ],
)
def test_sealed_candidate_damage_refuses_retry_without_mutation(
    tmp_path, monkeypatch, damage, match
):
    """Damage to a sealed unfinished build (sidecar, receipt id, build-alias binding,
    stored points, doc control or content seal) is refused before any mutation."""
    import json
    from copy import deepcopy

    from rosetta.ingest.publish import publication_metadata_point_id, publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _two_doc_corpus(corpus)
    sidecar = publish_state_path(progress, ALIAS)
    fake.fail_swap = "raise"
    with pytest.raises(RuntimeError, match="injected swap failure"):
        _run_main(monkeypatch, corpus, progress)
    state = json.loads(sidecar.read_text())
    physical = state["staging"]
    control = physical + "__completions"
    data_alias = ALIAS + "__build_" + state["build_id"]
    receipt = next(p for p in fake.collections[control]
                   if str(p.id) == publication_metadata_point_id(control))
    if damage == "version":
        state["version"] = 99
    elif damage == "uuid":
        state["build_id"] = "00000000-0000-0000-0000-000000000000"
    elif damage == "predecessor":
        state["previous"] = "unobserved-predecessor"
    elif damage == "build-control":
        receipt.payload["build_id"] = "12345678-1234-4234-8234-123456789abc"
    elif damage == "partial-alias":
        fake.aliases[data_alias] = physical
    elif damage == "missing-control":
        fake.aliases[data_alias] = physical
        fake.collections[control].remove(receipt)
    elif damage == "lost-document":
        for name in (physical, control):
            fake.collections[name] = [
                p for p in fake.collections[name] if p.payload.get("doc_id") != DOC_A
            ]
    elif damage == "sparse":
        fake.collections[physical][0].vector["bm25"].values[0] += 0.5
    elif damage == "control":
        next(p for p in fake.collections[control]
             if p.payload.get("doc_id") == DOC_A).payload["finished_at"] += 1
    elif damage == "seal-missing":
        del receipt.payload["content_seal"]
    else:
        receipt.payload["content_seal"]["schema"] = 999
    sidecar.write_text(json.dumps(state))
    before = deepcopy(fake.collections), dict(fake.aliases), sidecar.read_bytes(), progress.read_bytes()
    fake.fail_swap = None
    with pytest.raises(RuntimeError, match=match):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert (fake.collections, fake.aliases, sidecar.read_bytes(), progress.read_bytes()) == before, damage


@pytest.mark.parametrize("target_kind", ["physical", "retained", "build-alias"])
def test_publication_refuses_a_generation_targeted_by_name(tmp_path, monkeypatch, target_kind):
    """QDRANT_COLLECTION naming a generation's physical collection (or a build alias) is a
    misconfiguration, never a legacy layout: migrating it would delete the collection its alias
    still serves. The refusal mutates nothing; the next ordinary publication still succeeds."""
    from copy import deepcopy


    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    physical = fake.aliases[ALIAS]
    target = physical
    if target_kind == "retained":
        assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
        assert fake.aliases[ALIAS] != physical, "the first build is now retained"
    elif target_kind == "build-alias":
        target = next(name for name, value in fake.aliases.items()
                      if name != ALIAS and value == physical)
    before = deepcopy(fake.collections), dict(fake.aliases), progress.read_bytes()
    monkeypatch.setenv("QDRANT_COLLECTION", target)
    with pytest.raises(
        RuntimeError, match=None if target_kind == "build-alias" else "publish through its logical alias"
    ):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert (fake.collections, fake.aliases, progress.read_bytes()) == before
    monkeypatch.setenv("QDRANT_COLLECTION", ALIAS)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] in fake.collections




def test_new_allocation_never_reuses_orphan_controls():
    from copy import deepcopy

    from rosetta.ingest.publish import _fresh_staging_candidate, resolve_publish_staging

    fake = PublishFake()
    settings = Settings(_env_file=None, qdrant_collection=ALIAS, embed_mode="hash")
    base = staging_name_for(ALIAS, "recipe", "corpus")
    # Controls alone reserve a physical name, even if its data was lost.
    fake.collections[base + "__completions"] = []
    fake.collections[base + "_1__completions"] = []
    before = deepcopy(fake.collections)
    with pytest.raises(RuntimeError, match="unrecorded unfinished build"):
        resolve_publish_staging(fake, settings, gen_fp="recipe", corpus_fp="corpus",
                                live=None, force_reingest=False, state=None)
    assert _fresh_staging_candidate(fake, base, None) == base + "_2"
    assert fake.collections == before




def test_a_retired_control_reserves_its_name_and_is_never_called_unfinished():
    """After data disposal only the control collection and its
    tombstone remain under the name. A build whose derived name collides gets
    a suffix; the 'remove it explicitly' refusal must never point at it."""
    from copy import deepcopy

    from rosetta.ingest.publish import resolve_publish_staging
    from rosetta.ingest.retirement import tombstone_point_id

    fake = PublishFake()
    settings = Settings(_env_file=None, qdrant_collection=ALIAS, embed_mode="hash")
    base = staging_name_for(ALIAS, "recipe", "corpus")
    control = base + "__completions"
    # No readable manifest on purpose: the tombstone alone decides.
    fake.collections[control] = [SimpleNamespace(id=tombstone_point_id(control), payload={"state": "retired"})]
    before = deepcopy(fake.collections)
    assert resolve_publish_staging(fake, settings, gen_fp="recipe", corpus_fp="corpus",
                                   live=None, force_reingest=False, state=None) == (base + "_1", False)
    assert fake.collections == before


@pytest.mark.parametrize("wrong", [ALIAS, "served"], ids=["the-alias", "the-collection-behind-it"])
def test_approved_removals_never_delete_from_the_served_collection(wrong):
    """The real client in local mode: Settings that name the serving alias, or the collection it
    points at, are refused before a point goes; the staging loses the approved revision only."""
    from contextlib import closing

    from qdrant_client import QdrantClient

    from rosetta.ingest.publish import apply_approved_removals

    plan: dict = {"D": {"whole": False, "revs": {"old"}}}
    with closing(QdrantClient(":memory:")) as client:
        for name in ("served", "staging"):
            client.create_collection(name, vectors_config=models.VectorParams(
                size=1, distance=models.Distance.COSINE))
            client.upsert(name, points=[
                models.PointStruct(id=n, vector=[1.0], payload={"doc_id": "D", "source_rev": rev})
                for n, rev in enumerate(["old", "old", "new", "new", "new"])])
        client.update_collection_aliases([models.CreateAliasOperation(
            create_alias=models.CreateAlias(collection_name="served", alias_name=ALIAS))])
        with pytest.raises(RuntimeError, match="nothing was removed"):
            apply_approved_removals(client, _staging_settings(wrong), plan)
        assert client.count("served").count == 5
        assert apply_approved_removals(client, _staging_settings("staging"), plan) == {"D": 1}
        assert (client.count("staging").count, client.count("served").count) == (3, 5)


@pytest.mark.parametrize("record", ["tombstone", "own-receipt"])
def test_staging_preparation_never_removes_a_published_or_retired_control(record):
    """The one delete of a control collection in publication
    refuses a control that holds its own receipt or a retirement tombstone."""
    from copy import deepcopy

    from rosetta.ingest.publish import (
        _transfer_staging_metadata,
        completion_collection_for,
        publication_metadata_point_id,
    )
    from rosetta.ingest.representation import commit_manifest
    from rosetta.ingest.retirement import tombstone_point_id

    fake = PublishFake()
    settings = Settings(qdrant_url="http://localhost:6333", qdrant_collection="col1")
    live, target = "col1__gen1", "col1__gen2"
    fake.collections[live] = []
    fake.collections[completion_collection_for(live)] = []
    commit_manifest(fake, completion_collection_for(live), settings, "rules-1")
    control = completion_collection_for(target)
    point_id = tombstone_point_id(control) if record == "tombstone" else publication_metadata_point_id(control)
    fake.collections[control] = [SimpleNamespace(id=point_id, payload={"record_type": "x"})]
    before = deepcopy(fake.collections)
    with pytest.raises(RuntimeError, match="never removed or rebuilt as staging"):
        _transfer_staging_metadata(fake, settings, settings.model_copy(update={"qdrant_collection": target}), live)
    assert fake.collections == before


def _exercise_retained_content_seal(tmp_path, monkeypatch, client, alias, damage):

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import verify_publication_seal
    from tests.helpers_publication_lifecycle import TEXTS, _records, _write_source

    _publish_env(monkeypatch)
    monkeypatch.setenv("QDRANT_COLLECTION", alias)
    monkeypatch.setenv("DENSE_DIM", "256")
    monkeypatch.setenv("EMBED_MODEL_REVISION", "")
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: client)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inventory.jsonl"
    for name, text in TEXTS.items():
        _write_source(corpus, name, text)
    def target():
        return next(a.collection_name for a in client.get_aliases().aliases if a.alias_name == alias)

    assert _run_main(monkeypatch, corpus, progress) == 0
    retained = target()
    control = retained + "__completions"
    original = _records(client, retained)
    assert sorted((p["doc_id"], p["text"]) for p, _ in original.values()) == sorted(TEXTS.items())
    assert verify_publication_seal(client, control) is True
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    current = target()
    assert current != retained
    assert _records(client, retained) == original
    assert verify_publication_seal(client, control) is True
    current_before = (_records(client, current), _records(client, current + "__completions"))
    receipt_before = {i: value for i, value in _records(client, control).items()
                      if value[0].get("record_type") == "publication-metadata"}
    if damage == "lost-document":
        # Remove a whole intended member AND its completion. Surviving markers
        # cannot establish what is missing; the retained seal can.
        for collection in (retained, control):
            ids = [i for i, (payload, _) in _records(client, collection).items() if payload.get("doc_id") == "beta"]
            assert ids
            client.delete(collection, points_selector=models.PointIdsList(points=ids), wait=True)
        assert [(p["doc_id"], p["text"]) for p, _ in _records(client, retained).values()] == [("alpha", TEXTS["alpha"])]
    else:
        point_id, (payload, vector) = next(iter(original.items()))
        vector = dict(vector)
        if damage == "dense":
            vector["dense"] = [1.0] + [0.0] * 255
        else:
            assert damage == "sparse"
            vector["bm25"] = models.SparseVector(indices=[2147483646], values=[9.0])
        client.upsert(retained, points=[models.PointStruct(id=point_id, payload=payload, vector=vector)], wait=True)
        observed = _records(client, retained)
        assert {i: p for i, (p, _) in observed.items()} == {i: p for i, (p, _) in original.items()}
        assert observed[point_id][1]["dense" if damage == "dense" else "bm25"] != original[point_id][1]["dense" if damage == "dense" else "bm25"]
    damaged = (_records(client, retained), _records(client, control))
    assert {i: value for i, value in damaged[1].items()
            if value[0].get("record_type") == "publication-metadata"} == receipt_before
    with pytest.raises(RuntimeError, match="does not match its seal"):
        verify_publication_seal(client, control)
    assert (_records(client, retained), _records(client, control)) == damaged
    for _ in range(2):
        assert _run_main(monkeypatch, corpus, progress) == 0
        assert target() == current
        assert (_records(client, current), _records(client, current + "__completions")) == current_before
        assert (_records(client, retained), _records(client, control)) == damaged


@pytest.mark.parametrize("damage", ["lost-document", "sparse"])
def test_retained_seal_detects_stored_content_loss(tmp_path, monkeypatch, damage):
    _exercise_retained_content_seal(tmp_path, monkeypatch, PublishFake(), ALIAS, damage)


def test_content_seal_canonical_projection_and_pagination():
    import hashlib
    import json
    import uuid

    from rosetta.ingest.seal import capture_content_seal

    data_id = "12345678-1234-4234-8234-123456789abc"
    point = models.Record(id=data_id, payload={"text": "Alpha\nβ", "n": 2},
                          vector={"dense": [0.25, -0.5], "bm25": models.SparseVector(indices=[3], values=[1.5])})
    fake = PublishFake()
    fake.collections = {"physical": [point], "physical__completions": []}
    args = {"build_id": data_id, "alias": "corpus | x", "physical": "physical", "gen_fp": "g", "corpus_fp": "c", "receipt_id": "receipt"}
    seal = capture_content_seal(fake, **args)
    # Independent literal serialization: catches omission of vectors, payload,
    # identity, whitespace, Unicode or the whole binding from the certificate.
    literal = b'["12345678-1234-4234-8234-123456789abc",{"n":2,"text":"Alpha\\n\\u03b2"},{"bm25":{"indices":[3],"values":[1.5]},"dense":[0.25,-0.5]}]'
    prefix = b'["build-content-seal",1,["12345678-1234-4234-8234-123456789abc","corpus | x","physical","g","c"],"data",1]'
    assert seal["data"] == {"count": 1, "sha256": hashlib.sha256(prefix + hashlib.sha256(literal).digest()).hexdigest()}
    # More than one page; traversal and object-key order do not change the root.
    fake.collections["physical"] = [point.model_copy(update={"id": str(uuid.UUID(int=n+1))}) for n in range(300)]
    many = capture_content_seal(fake, **args)
    assert many["data"]["count"] == 300
    fake.collections["physical"].reverse()
    for p in fake.collections["physical"]:
        p.payload = json.loads('{"n":2,"text":"Alpha\\nβ"}')
    assert capture_content_seal(fake, **args) == many
    assert capture_content_seal(fake, **{**args, "build_id": "another"}) != many


@pytest.mark.parametrize("damage", ["projection", "nonfinite", "duplicate", "offset-loop"])
def test_content_seal_refuses_incomplete_scan(damage):

    from rosetta.ingest.seal import capture_content_seal

    point = SimpleNamespace(id="12345678-1234-4234-8234-123456789abc", payload={"text": "Original"}, vector={"dense": [0.25], "bm25": models.SparseVector(indices=[1], values=[1.0])})
    fake = PublishFake()
    fake.collections = {"physical": [point], "physical__completions": []}
    if damage == "projection":
        point.vector = None
    elif damage == "nonfinite":
        point.vector["dense"][0] = float("nan")
    elif damage == "duplicate":
        fake.collections["physical"].append(point)
    else:
        fake.scroll = lambda *a, **kw: ([point], "never-progresses")
    with pytest.raises(ValueError):
        capture_content_seal(fake, build_id="b", alias="a", physical="physical", gen_fp="g", corpus_fp="c", receipt_id="receipt")


def _one_point_seal(point, schema):
    """The data digest of a collection holding just `point`, in `schema`."""
    from rosetta.ingest.seal import data_seal

    fake = PublishFake()
    fake.collections = {"physical": [point]}
    return data_seal(fake, "physical", build_id="b", alias="a", physical="physical", gen_fp="g",
                     corpus_fp="c", schema=schema)["sha256"]


def _as_served(rng, count, scale=1.0):
    """Doubles as the REST API serves stored float32 values: each the shortest decimal of a
    float32 (numpy's own printer), read back as a double."""
    import numpy as np

    return [float(str(np.float32(rng.gauss(0.0, scale)))) for _ in range(count)]


def test_content_seal_schema_2_frames_vectors_as_32_bit_values():
    """Schema 2 covers the same content with vectors as framed little-endian 32-bit values:
    the leaf and the root are written out by hand here, byte for byte."""
    import hashlib

    from rosetta.ingest.seal import capture_content_seal, decode_content_seal

    data_id = "12345678-1234-4234-8234-123456789abc"
    point = models.Record(id=data_id, payload={"text": "Alpha\nβ", "n": 2},
                          vector={"dense": [0.25, -0.5, 0.1],
                                  "bm25": models.SparseVector(indices=[3, 1], values=[1.5, 0.75])})
    fake = PublishFake()
    fake.collections = {"physical": [point], "physical__completions": []}
    args = {"build_id": data_id, "alias": "corpus | x", "physical": "physical", "gen_fp": "g",
            "corpus_fp": "c", "receipt_id": "receipt"}
    seal = capture_content_seal(fake, **args, schema=2)

    def q(n):
        return n.to_bytes(8, "little")

    head = b'["12345678-1234-4234-8234-123456789abc",{"n":2,"text":"Alpha\\n\\u03b2"}]'
    leaf = (
        b"content-seal-leaf\x00\x02" + q(len(head)) + head + q(2)
        + q(6) + b'"bm25"' + b"S" + q(2) + bytes.fromhex("03000000" "01000000")
        + b"D" + q(2) + bytes.fromhex("0000c03f" "0000403f")
        + q(7) + b'"dense"' + b"D" + q(3) + bytes.fromhex("0000803e" "000000bf" "cdcccc3d")
    )
    prefix = (b'["build-content-seal",2,["12345678-1234-4234-8234-123456789abc","corpus | x",'
              b'"physical","g","c"],"data",1]')
    assert seal["schema"] == 2 and decode_content_seal(seal) is seal
    assert seal["data"] == {"count": 1, "sha256": hashlib.sha256(prefix + hashlib.sha256(leaf).digest()).hexdigest()}
    first = capture_content_seal(fake, **args)
    assert first["schema"] == 1 and first["data"] != seal["data"] and first["control"] != seal["control"]
    with pytest.raises(ValueError, match="^unsupported content seal$"):
        decode_content_seal({**seal, "schema": 3})
    with pytest.raises(ValueError, match="^unsupported content seal$"):
        capture_content_seal(fake, **args, schema=3)


def test_content_seal_schema_2_never_rounds_a_value():
    """A value goes in as 32 bits only when it is exactly what its float32 is served as; a
    double that merely rounds to the same float32 (its widened value, its neighbour) keeps
    schema 1's text under its own tag, so no two stored lists share a digest."""
    import hashlib
    import random

    import numpy as np

    from rosetta.ingest import seal as seal_mod

    served = _as_served(random.Random(11), 4096, 0.02) + [0.0, -0.0, 0.1, 1.5, 12345.678, 1e-9]
    packed = seal_mod._float32_bytes(served)
    assert packed == np.asarray(served, dtype="<f4").tobytes()
    widened = np.asarray(served, dtype="<f4").astype(np.float64).tolist()
    assert widened != served and seal_mod._float32_bytes(widened) is None
    near = [*served]
    near[17] = float(np.nextafter(served[17], 1.0))  # one bit away, the same float32
    assert np.float32(near[17]) == np.float32(served[17]) and seal_mod._float32_bytes(near) is None
    # Outside the magnitudes the reading is computed for, and past float32 itself.
    assert seal_mod._float32_bytes([3e-15]) is None and seal_mod._float32_bytes([1e7]) is None
    assert seal_mod._float32_bytes([1e39]) is None
    assert seal_mod._float32_bytes([1e-50]) is None  # its float32 is zero; the value is not
    # A second short decimal of the float32 that 9.123457 names: the reading comes from the
    # 32 bits, never from the value given.
    assert np.float32(9.1234565) == np.float32(9.123457) and seal_mod._float32_bytes([9.1234565]) is None

    def leaf_of(dense):
        point = SimpleNamespace(id="i", payload={}, vector={"dense": dense})
        return seal_mod._point_digest_bytes(point)

    def q(n):
        return n.to_bytes(8, "little")

    start = b"content-seal-leaf\x00\x02" + q(8) + b'["i",{}]' + q(1) + q(7) + b'"dense"'
    text = b"[0.1,0.3333333333333333]"
    assert leaf_of([0.1, 1 / 3]) == (hashlib.sha256(start + b"T" + q(len(text)) + text).digest(), 1)
    assert leaf_of([0.1, 0.5]) == (
        hashlib.sha256(start + b"D" + q(2) + bytes.fromhex("cdcccc3d" "0000003f")).digest(), 0)
    assert leaf_of([1, 0.5]) == (hashlib.sha256(start + b"T" + q(7) + b"[1,0.5]").digest(), 1)


_SEAL_CHANGES = ("flip", "swap_names", "move_value", "reorder_sparse", "payload", "integer", "widen", "same")


def _seal_point_pair(seed, change):
    """A generated point and the same point after one `change`."""
    import random
    import struct
    from copy import deepcopy

    import numpy as np

    rng = random.Random(seed)
    served = rng.random() < 0.7

    def make(count):
        return _as_served(rng, count) if served else [rng.uniform(-1, 1) for _ in range(count)]

    terms = rng.randint(2, 6)
    point = SimpleNamespace(
        id=f"00000000-0000-4000-8000-{rng.randrange(16 ** 12):012x}",
        payload={"text": "t" * rng.randint(0, 3), "n": rng.randint(0, 9), "k": [1, 2.0]},
        vector={"dense": make(rng.randint(2, 9)), "other": make(rng.randint(2, 9)),
                "bm25": models.SparseVector(indices=rng.sample(range(50000), terms),
                                            values=[abs(v) + 2.0 for v in make(terms)])},
    )
    if change in ("integer", "widen"):
        point.vector["dense"][0] = 2.0 if change == "integer" else 0.1
    changed = deepcopy(point)
    vectors = changed.vector
    if change == "flip":
        values = rng.choice((vectors["dense"], vectors["other"], vectors["bm25"].values))
        at = rng.randrange(len(values))
        (bits,) = struct.unpack("<Q", struct.pack("<d", values[at]))
        (values[at],) = struct.unpack("<d", struct.pack("<Q", bits ^ (1 << rng.randrange(64))))
    elif change == "swap_names":
        vectors["dense"], vectors["other"] = vectors["other"], vectors["dense"]
    elif change == "move_value":
        vectors["other"].insert(0, vectors["dense"].pop())
    elif change == "reorder_sparse":
        vectors["bm25"].indices.reverse()
    elif change == "payload":
        changed.payload["n"] += 1
    elif change == "integer":
        vectors["dense"][0] = 2
    elif change == "widen":
        vectors["dense"][0] = float(np.float32(0.1))
    else:
        changed.payload = dict(reversed(list(changed.payload.items())))
        changed.vector = dict(reversed(list(vectors.items())))
    return point, changed


@settings(max_examples=120, derandomize=True, database=None, deadline=None)  # pure, about 2 ms an example
@given(st.integers(0, 2 ** 32), st.sampled_from(_SEAL_CHANGES))
def test_content_seal_schemas_tell_the_same_points_apart(seed, change):
    """Over generated points and one change at a time (a bit of any dense or sparse value,
    vector names swapped, a value moved across a vector boundary, sparse indices reordered,
    the payload, an integer for a float, a float32's widened value, or only the key order),
    the schema 1 digests differ exactly when the schema 2 digests differ."""
    def digests(point):
        out = []
        for schema in (1, 2):
            try:
                out.append(_one_point_seal(point, schema))
            except ValueError:
                out.append("refused")  # a flipped bit can make a value non-finite
        return out

    before, after = (digests(point) for point in _seal_point_pair(seed, change))
    assert (before[0] != after[0]) == (before[1] != after[1]), (seed, change)
    assert (before[0] != after[0]) == (change != "same"), (seed, change)


@pytest.mark.parametrize("vector", [
    {"dense": [[0.5, 0.25], [0.1, 0.2]]},                       # a multi-vector
    {"bm25": models.SparseVector.model_construct(indices=[2 ** 32], values=[0.5])},
    {"bm25": models.SparseVector.model_construct(indices=[True], values=[0.5])},  # in range; not an int
    {7: [0.5]},
    {"dense": [0.5, float("inf")]},
])
def test_content_seal_schema_2_refuses_what_it_does_not_frame(vector):
    """Shapes schema 2 has no frame for, and non-finite values, refuse the seal."""
    with pytest.raises(ValueError):
        _one_point_seal(SimpleNamespace(id="i", payload={}, vector=vector), 2)


@pytest.mark.parametrize(("bound", "green_at", "reads", "sleeps"), [
    (0, None, 0, []),
    (30, 3, 3, [5.0, 5.0]),
    (12, None, 4, [5.0, 5.0, 2.0]),
])
def test_swap_index_wait_is_bounded_and_never_refuses_the_switch(
    tmp_path, monkeypatch, capsys, bound, green_at, reads, sleeps
):
    """INGEST_SWAP_INDEX_WAIT_S: at 0 the switch reads no collection status and logs no wait;
    with a bound it reads the new data collection's status every 5 s until green or the bound,
    then switches either way and says which. The build's own index wait (deferred optimizers)
    is off here: it would refuse this never-green staging before the switch is reached."""
    import functools

    from rosetta.ingest import publish, run_ingest

    events: list[tuple] = []
    now = [0.0]

    class _Indexing(PublishFake):
        def get_collection(self, name):
            class _Info(SimpleNamespace):
                @property
                def status(self):
                    events.append(("status", name))
                    seen = sum(1 for event in events if event[0] == "status")
                    green = green_at is not None and seen >= green_at
                    return models.CollectionStatus.GREEN if green else models.CollectionStatus.YELLOW

            return _Info(**vars(super().get_collection(name)))

    def sleep(seconds):
        events.append(("sleep", seconds))
        now[0] += seconds

    real_swap = run_ingest.swap_alias_to

    def swap(*args, **kwargs):
        events.append(("swap",))
        return real_swap(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "wait_for_index_green", functools.partial(
        publish.wait_for_index_green, clock=lambda: now[0], sleep=sleep))
    monkeypatch.setattr(run_ingest, "swap_alias_to", swap)
    monkeypatch.setenv("INGEST_DEFER_OPTIMIZERS", "false")
    monkeypatch.setenv("INGEST_SWAP_INDEX_WAIT_S", str(bound))
    fake, _, _ = _published_one(tmp_path, monkeypatch, store=_Indexing())
    published = fake.aliases[ALIAS]
    assert events[-1] == ("swap",) and fake.collections[published]
    assert [event for event in events if event[0] == "status"] == [("status", published)] * reads
    assert [event[1] for event in events if event[0] == "sleep"] == sleeps
    waits = [json.loads(line[line.index("{"):]) for line in capsys.readouterr().err.splitlines()
             if '"swap_index_wait"' in line]
    if bound == 0:
        assert waits == []
    else:
        assert [(w["ready"], w["waited_s"], w["bound_s"], w["collection"]) for w in waits] == [
            (green_at is not None, sum(sleeps), bound, published)]


@pytest.mark.parametrize("pool", ["works", "cannot-start"])
def test_page_worker_keys_reach_the_publish_passes(tmp_path, monkeypatch, capsys, pool):
    """INGEST_COPY_STREAMS and INGEST_SEAL_READERS from the environment fan out the staging copy
    and the publication seal, with the proof of what was carried, of an incremental publish, which
    carries and publishes as at 1; a seal pool that cannot start a worker fails the run and never
    reads as a passage that is not proven."""
    from concurrent.futures import Future, ThreadPoolExecutor
    from concurrent.futures.process import BrokenProcessPool

    from rosetta.ingest import page_workers

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]

    class _CannotStart(ThreadPoolExecutor):
        def submit(self, *args, **kwargs):
            raise RuntimeError("can't start new thread")

    # One thread: the fake store is not thread-safe; production workers are processes.
    executor = ThreadPoolExecutor if pool == "works" else _CannotStart
    monkeypatch.setattr(page_workers, "_new_pool", lambda workers: executor(1))
    monkeypatch.setattr(page_workers, "worker_client", lambda: fake)
    monkeypatch.setenv("INGEST_SEAL_READERS", "2")
    if pool == "works":
        monkeypatch.setenv("INGEST_COPY_STREAMS", "2")
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    capsys.readouterr()
    if pool == "works":
        assert _run_main(monkeypatch, corpus, progress) == 0
    else:
        with pytest.raises(page_workers.PageWorkerLost):
            _run_main(monkeypatch, corpus, progress)
        killed = Future()
        killed.set_exception(BrokenProcessPool())
        monkeypatch.setattr(_CannotStart, "submit", lambda *_args: killed)
        with pytest.raises(page_workers.PageWorkerLost):
            page_workers.run_pages(page_workers.PageWorkers(_settings(), 1), [1], str, print)
    err = capsys.readouterr().err
    passes = [record for record in (json.loads(line) for line in err.splitlines() if line.startswith("{"))
              if record.get("action") in ("copy", "seal_read")]
    assert '"disabled"' not in err
    if pool == "works":
        gen2 = fake.aliases[ALIAS]
        assert gen2 != gen1
        for doc in (DOC_A, DOC_B):
            _assert_carried(fake, gen2, doc, gen1)
        assert [(p["action"], p["collection"], p["workers"]) for p in passes] == [
            ("copy", gen2, 2), ("seal_read", gen2, 2), ("seal_read", gen1, 2),
            ("seal_read", gen2 + "__completions", 2)]
        assert [p["points"] for p in passes[1:3]] == [len(fake.collections[gen2]), 0]
        assert passes[0]["points"] == len(fake.collections[gen1])
    else:
        assert fake.aliases[ALIAS] == gen1 and passes == []


def test_content_seal_readers_keep_the_projection_refusal(monkeypatch):
    """With seal readers each page is retrieved in a reader; a reader whose retrieve returns
    fewer points than the page's ids still raises the incomplete-projection error."""
    import uuid
    from concurrent.futures import ThreadPoolExecutor

    from rosetta.ingest import page_workers
    from rosetta.ingest.seal import capture_content_seal

    fake = PublishFake()
    fake.collections = {"physical__completions": [], "physical": [
        models.Record(id=str(uuid.UUID(int=n + 1)), payload={"n": n},
                      vector={"dense": [0.25], "bm25": models.SparseVector(indices=[1], values=[1.0])})
        for n in range(250)]}
    lost = str(uuid.UUID(int=180))

    class _ShortReader(PublishFake):
        def retrieve(self, collection, ids, **kwargs):
            return [p for p in fake.retrieve(collection, ids, **kwargs) if str(p.id) != lost]

    monkeypatch.setattr(page_workers, "_new_pool", lambda workers: ThreadPoolExecutor(workers.count))
    monkeypatch.setattr(page_workers, "worker_client", _ShortReader)
    readers = page_workers.PageWorkers(_settings(), 3)
    with pytest.raises(ValueError, match="^incomplete content seal projection$"):
        capture_content_seal(fake, build_id="b", alias="a", physical="physical", gen_fp="g",
                             corpus_fp="c", receipt_id="receipt", page_size=100, readers=readers)



def test_content_seal_schema_2_readers_give_the_serial_seal_and_count_text_vectors(monkeypatch):
    """Seal readers compute a schema 2 seal as the ingest process does, page by page, and
    both add to the open stage how many value lists were kept as text; a schema 1 pass adds
    no such field."""
    import random
    import uuid
    from concurrent.futures import ThreadPoolExecutor

    from rosetta.ingest import page_workers, stage_timing
    from rosetta.ingest.seal import capture_content_seal

    rng = random.Random(3)
    fake = PublishFake()
    fake.collections = {"physical": [
        models.Record(id=str(uuid.UUID(int=n + 1)), payload={"n": n},
                      vector={"dense": _as_served(rng, 8) if n % 100 else [1 / 3] * 8,
                              "bm25": models.SparseVector(indices=[n, n + 7], values=[1.0, 2.0])})
        for n in range(250)], "physical__completions": []}
    args = {"build_id": "b", "alias": "a", "physical": "physical", "gen_fp": "g", "corpus_fp": "c",
            "receipt_id": "receipt", "page_size": 100}
    monkeypatch.setattr(page_workers, "_new_pool", lambda workers: ThreadPoolExecutor(1))
    monkeypatch.setattr(page_workers, "worker_client", lambda: fake)
    readers = page_workers.PageWorkers(_settings(), 3)
    with stage_timing.stage("seal") as serial_stage:
        serial = capture_content_seal(fake, **args, schema=2)
    with stage_timing.stage("seal") as fanned_stage:
        fanned = capture_content_seal(fake, **args, schema=2, readers=readers)
    with stage_timing.stage("seal") as first_stage:
        first = capture_content_seal(fake, **args, readers=readers)
    assert fanned == serial and serial["schema"] == 2 and first["schema"] == 1
    assert serial_stage.fields == fanned_stage.fields == {"points": 250, "text_vectors": 3}
    assert first_stage.fields == {"points": 250}


def test_completed_binding_without_seal_is_not_retroactively_certified(tmp_path, monkeypatch):
    from copy import deepcopy

    from rosetta.ingest.publish import verify_publication_seal

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    physical = fake.aliases[ALIAS]
    control = physical + "__completions"
    receipt = next(p for p in fake.collections[control] if p.payload.get("record_type") == "publication-metadata")
    receipt.payload["build_schema"] = 1
    del receipt.payload["content_seal"]
    del receipt.payload["source_catalog"]  # a real schema-1 receipt never had one
    before = deepcopy(fake.collections), dict(fake.aliases)
    assert verify_publication_seal(fake, control) is False
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert (fake.collections, fake.aliases) == before
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] != physical
    assert verify_publication_seal(fake, fake.aliases[ALIAS] + "__completions") is True
    assert fake.collections[physical] == before[0][physical]
    assert fake.collections[control] == before[0][control]


@pytest.mark.parametrize("damage", ["missing-receipt", "corrupt-seal"])
def test_publication_verifies_receipt_readback_before_cutover(tmp_path, monkeypatch, damage):
    from rosetta.ingest import run_ingest

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    upsert = fake.upsert
    def lose_receipt(collection, *, points, wait=True):
        if any(p.payload.get("record_type") == "publication-metadata" for p in points):
            if damage == "missing-receipt":
                return SimpleNamespace()
            points[0].payload["content_seal"]["data"]["sha256"] = "0" * 64
        return upsert(collection, points=points, wait=wait)
    monkeypatch.setattr(fake, "upsert", lose_receipt)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inv.jsonl"
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    with pytest.raises(RuntimeError, match="seal"):
        _run_main(monkeypatch, corpus, progress)
    assert not fake.aliases and not fake.alias_calls


def test_unfinished_schema_one_sealed_build_requires_its_old_release(tmp_path, monkeypatch):
    import json
    from copy import deepcopy

    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    fake.fail_swap = "raise"
    with pytest.raises(RuntimeError, match="injected swap failure"):
        _run_main(monkeypatch, corpus, progress)
    sidecar = publish_state_path(progress, ALIAS)
    control = json.loads(sidecar.read_text())["staging"] + "__completions"
    receipt = next(p for p in fake.collections[control] if p.payload.get("record_type") == "publication-metadata")
    receipt.payload["build_schema"] = 1
    del receipt.payload["content_seal"]
    del receipt.payload["source_catalog"]  # a real schema-1 receipt never had one
    before = deepcopy(fake.collections), sidecar.read_bytes(), progress.read_bytes()
    fake.fail_swap = None
    with pytest.raises(RuntimeError, match="old-format"):
        _run_main(monkeypatch, corpus, progress)
    assert (fake.collections, sidecar.read_bytes(), progress.read_bytes()) == before
    assert not fake.aliases


# ------------------------------------------------ distributed recovery guard
class _TopologyFake(PublishFake):

    def __init__(self, shard_number=1, replication_factor=1):
        super().__init__()
        self.layout = (shard_number, replication_factor)

    def get_collection(self, name):
        info = super().get_collection(name)
        info.config.params.shard_number, info.config.params.replication_factor = self.layout
        return info


def _seed_live_pair(fake, live="mainframe_manuals__genLIVE"):

    fake.collections[live] = [
        models.PointStruct(
            id="00000000-0000-0000-0000-000000000001",
            vector={"dense": [0.0] * 256, "bm25": models.SparseVector(indices=[0], values=[1.0])},
            payload={"doc_id": "D", "text": "kept"},
        )
    ]
    fake.collections[f"{live}__completions"] = []
    fake.aliases[ALIAS] = live
    return live


def _point_records(fake, name):
    return [(str(p.id), dict(p.payload or {}), getattr(p, "vector", None)) for p in fake.collections[name]]


class _RecordingTopologyFake(_TopologyFake):

    def __init__(self, *layout):
        super().__init__(*layout)
        self.created: dict[str, dict] = {}
        self.mutations: list[str] = []

    def create_collection(self, name, **kwargs):
        self.created[name] = kwargs
        self.mutations.append("create")
        return super().create_collection(name, **kwargs)

    def create_snapshot(self, *args, **kwargs):
        self.mutations.append("snapshot")
        return super().create_snapshot(*args, **kwargs)

    def recover_snapshot(self, *args, **kwargs):
        self.mutations.append("recover")
        return super().recover_snapshot(*args, **kwargs)

    def delete_collection(self, *args, **kwargs):
        self.mutations.append("delete")
        return super().delete_collection(*args, **kwargs)


@pytest.mark.parametrize("layout", [(6, 3), (None, 1), ("missing", "6")])
def test_clone_copies_any_source_topology_exactly_through_the_api(layout):
    """Staging preparation copies points (ids, named vectors,
    payloads) through scroll/upsert, so distributed sources are copied
    shard-complete; no node-local snapshot is taken and live is unchanged."""
    from rosetta.ingest.qdrant_io import clone_collection

    fake = _RecordingTopologyFake(*layout)
    live = _seed_live_pair(fake)
    before = _point_records(fake, live)
    clone_collection(fake, _settings(), live, "mainframe_manuals__genNEW")
    assert _point_records(fake, "mainframe_manuals__genNEW") == before
    assert _point_records(fake, live) == before and fake.aliases[ALIAS] == live
    assert fake.snapshots == {} and "snapshot" not in fake.mutations and "delete" not in fake.mutations


def test_clone_creates_staging_with_the_selected_distribution_policy():
    from rosetta.ingest.qdrant_io import clone_collection

    fake = _RecordingTopologyFake(1, 1)
    live = _seed_live_pair(fake)
    settings = _settings(
        qdrant_shard_number=6, qdrant_replication_factor=3, qdrant_write_consistency_factor=2
    )
    clone_collection(fake, settings, live, "mainframe_manuals__genNEW")
    created = fake.created["mainframe_manuals__genNEW"]
    assert (created["shard_number"], created["replication_factor"], created["write_consistency_factor"]) == (6, 3, 2)
    assert created["vectors_config"]["dense"].size == 256


@pytest.mark.parametrize("case", ["unreadable-source", "existing-target"])
def test_clone_refuses_before_any_write(case):
    from rosetta.ingest.qdrant_io import clone_collection

    class _Unreadable(_RecordingTopologyFake):
        def get_collection(self, name):
            raise ConnectionError("peer down")

    fake = _Unreadable() if case == "unreadable-source" else _RecordingTopologyFake(1, 1)
    live = _seed_live_pair(fake)
    if case == "existing-target":
        fake.collections["mainframe_manuals__genNEW"] = []
    with pytest.raises(
        (ConnectionError, RuntimeError), match="peer down" if case == "unreadable-source" else "already exists"
    ):
        clone_collection(fake, _settings(), live, "mainframe_manuals__genNEW")
    assert fake.mutations == []
    if case == "unreadable-source":
        assert "mainframe_manuals__genNEW" not in fake.collections


def test_clone_refuses_a_partial_copy():
    from rosetta.ingest.qdrant_io import clone_collection

    class _Lossy(_RecordingTopologyFake):
        def upsert(self, collection, *, points, wait=True):
            if collection == "mainframe_manuals__genNEW":
                points = points[1:]
            return super().upsert(collection, points=points, wait=wait)

    fake = _Lossy(6, 3)
    live = _seed_live_pair(fake)
    with pytest.raises(RuntimeError, match="unverified: 0 of 1 point ids"):
        clone_collection(fake, _settings(), live, "mainframe_manuals__genNEW")
    assert _point_records(fake, live) and fake.aliases[ALIAS] == live


@pytest.mark.parametrize(
    ("field", "value"),
    [("shard_number", v) for v in (None, 0, "missing")]
    + [("replication_factor", None)],
)
def test_unknown_topology_legacy_migration_never_deletes_the_squatter(tmp_path, monkeypatch, field, value):
    """A legacy squatter of unknown topology is never snapshotted or deleted; the walked
    case is test_legacy_migration_refuses_distributed_squatter_before_any_delete."""
    from rosetta.ingest import run_ingest

    class UnknownTopology(_RecordingTopologyFake):
        def get_collection(self, name):
            info = super().get_collection(name)
            if value == "missing":
                delattr(info.config.params, field)
            else:
                setattr(info.config.params, field, value)
            return info

    fake = UnknownTopology()
    live = _seed_live_pair(fake, live=ALIAS)
    fake.aliases.clear()
    before = _point_records(fake, live)
    _publish_env(monkeypatch)
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc(corpus, "SA22-0000-00_first")
    with pytest.raises(RuntimeError):
        _run_main(monkeypatch, corpus, tmp_path / "inv.jsonl", "--reingest")
    assert "delete" not in fake.mutations and fake.snapshots == {}
    assert _point_records(fake, live) == before and ALIAS not in fake.aliases


def test_publication_checks_take_a_reader_and_what_writes_takes_a_writer():
    """The type checker (qa:typecheck) holds each body to its parameter's type; the types are held
    here: a check takes `QdrantReader`, which has no write, what writes takes `QdrantPoints`, and
    what deletes also refuses the base Settings, which name the serving alias."""
    import annotationlib
    from dataclasses import FrozenInstanceError

    from rosetta.config import StagingSettings
    from rosetta.ingest import publish, qdrant_io, representation, run_ingest
    from rosetta.ports import QdrantPoints, QdrantReader

    def types(function, *names):
        found = annotationlib.get_annotations(function, format=annotationlib.Format.STRING)
        return [found[name] for name in names]

    for check in (publish.verify_staging_distribution, publish.audit_unmarked_residue,
                  publish.resolve_publish_staging, representation.check_ingest_compatible,
                  run_ingest._resolve_publication, run_ingest._certify_live):
        assert types(check, "client") == ["QdrantReader"], check.__name__
    for write in (publish.ensure_staging, qdrant_io.swap_alias_to, run_ingest._recertify_live):
        assert types(write, "client") == ["QdrantPoints"], write.__name__
    assert types(publish.ensure_staging, "staging_settings") == ["StagingSettings"]
    assert types(qdrant_io.delete_by_revision, "client", "settings") == ["QdrantPoints", "StagingSettings"]
    assert types(publish.apply_approved_removals, "client", "staging_settings") == ["QdrantPoints", "StagingSettings"]
    # The placement map: the explicit 1/1/1 profile yields the publisher's own client, so its
    # handles must be readers too.
    assert types(run_ingest._placement_clients, "return") == ["Iterator[dict[str, QdrantReader] | None]"]
    assert StagingSettings.__supertype__ is Settings  # a type of its own, made from settings
    for name in ("upsert", "delete", "set_payload", "create_collection", "delete_collection",
                 "update_collection", "update_collection_aliases", "create_snapshot", "recover_snapshot"):
        assert hasattr(QdrantPoints, name) and not hasattr(QdrantReader, name), name

    # A build's record changes only by a whole new one, and a new one names every field.
    with pytest.raises(FrozenInstanceError):
        build_attempt(ALIAS, "s", "g", "c").uncopied = False
    with pytest.raises(TypeError, match="deferred_optimizers"):
        publish.BuildAttempt(alias="a", staging="s", gen_fp="g", corpus_fp="c", build_id="b", previous=None,
                             forced=True, retire_docs=None, retire_plan=None, dense_reuse=None,
                             server_copy=False, uncopied=False)


def test_sealed_build_cannot_serve_until_published():
    """Published and retained builds pass the same check."""
    from rosetta.ingest.build import BuildBinding, build_aliases, require_published_binding

    build_id = "0b0d3b0e-5d4e-4a43-9a40-3f1d2f6a7c11"
    data, control = build_aliases("corpus", build_id)
    binding = BuildBinding(build_id, "corpus", data, "gen-fp", "corpus-fp")
    with pytest.raises(ValueError, match="unpublished build cannot serve"):
        require_published_binding(binding, "corpus", data, {})
    retained = {data: data, control: data + "__completions"}
    require_published_binding(binding, "corpus", data, retained)
    require_published_binding(binding, "corpus", data, {**retained, "corpus": data})


# ------------------------------------------------ source catalog
def _marker(physical, doc_id, sha, rev, expected, *, target=None):
    from rosetta.ingest.completion import CompletionRecord

    return CompletionRecord(
        doc_id=doc_id, sha256=sha, rules_v="rules", target_collection=target or physical,
        generation_id=f"{sha}|gen|", expected_chunks=expected, chunk_ids_digest="c", content_digest="d",
        manifest_digest="m", source_rev=rev,
    ).model_dump()


def _chunk(i, rev, doc_id, sha, title, product, version, start, end, label):
    return SimpleNamespace(id=f"00000000-0000-4000-8000-{i:012d}", vector=None, payload={
        "source_rev": rev, "doc_id": doc_id, "sha256": sha, "title": title, "product": product,
        "version": version, "page_start": start, "page_end": end, "page_label": label,
        "text": f"SENTINEL manual text {i}", "heading_path": "SENTINEL heading",
    })


class _ProjectionFake(PublishFake):
    """Records each scroll's payload projection, and projects like the server."""

    def __init__(self):
        super().__init__()
        self.projections: list[tuple[str, object]] = []

    def scroll(self, collection, *, scroll_filter=None, limit=10, with_payload=None, with_vectors=False,
               offset=None):
        self.projections.append((collection, with_payload))
        page, nxt = super().scroll(collection, scroll_filter=scroll_filter, limit=limit,
                                   with_payload=with_payload, offset=offset)
        if isinstance(with_payload, list):
            page = [SimpleNamespace(id=p.id, vector=None,
                                    payload={k: v for k, v in (p.payload or {}).items() if k in with_payload})
                    for p in page]
        return page, nxt


def _catalog_store():
    """Three published revisions (two share a doc_id), an inherited ancestor
    marker and the manifest point; independent literal page facts."""
    phys = "corpus__gen_catalog"
    sha_a, sha_b, sha_c = "a" * 64, "b" * 64, "c" * 64
    r1, r2, r3 = f"ibm|z/os|2.5|{sha_a}", f"ibm|z/os|3.1|{sha_b}", f"||4.5|{sha_c}"
    fake = _ProjectionFake()
    fake.collections[phys] = [
        _chunk(1, r1, "SC27-1", sha_a, "Guide", "z/OS", "2.5", 0, 0, "i"),
        _chunk(2, r1, "SC27-1", sha_a, "Guide", "z/OS", "2.5", 1, 2, "ii–1"),
        _chunk(3, r1, "SC27-1", sha_a, "Guide", "z/OS", "2.5", 5, 5, "4"),
        _chunk(4, r2, "SC27-1", sha_b, "Guide", "z/OS", "3.1", 3, 3, ""),
        _chunk(5, r2, "SC27-1", sha_b, "Guide", "z/OS", "3.1", 3, 4, ""),
        _chunk(6, r3, "GC31-2", sha_c, "Codes", None, "4.5", 10, 12, "A-1–A-3"),
    ]
    fake.collections[phys + "__completions"] = [
        SimpleNamespace(id="m1", vector=None, payload=_marker(phys, "SC27-1", sha_a, r1, 3)),
        SimpleNamespace(id="m2", vector=None, payload=_marker(phys, "SC27-1", sha_b, r2, 2)),
        SimpleNamespace(id="m3", vector=None, payload=_marker(phys, "GC31-2", sha_c, r3, 1)),
        SimpleNamespace(id="m4", vector=None, payload=_marker(phys, "OLD-1", "d" * 64, "x|y|z|" + "d" * 64, 9,
                                                              target="corpus__gen_ancestor")),
        SimpleNamespace(id="man", vector=None, payload={"record_type": "representation-manifest"}),
    ]
    expected = [
        {"source_revision": r1, "source_sha256": sha_a, "doc_id": "SC27-1", "title": "Guide", "product": "z/OS",
         "version": "2.5", "chunk_count": 3, "pages": {"first": 0, "last": 5},
         "page_labels": {"first": "i", "last": "4"}, "indexed_pages": 4},
        {"source_revision": r2, "source_sha256": sha_b, "doc_id": "SC27-1", "title": "Guide", "product": "z/OS",
         "version": "3.1", "chunk_count": 2, "pages": {"first": 3, "last": 4},
         "page_labels": {"first": None, "last": None}, "indexed_pages": 2},
        {"source_revision": r3, "source_sha256": sha_c, "doc_id": "GC31-2", "title": "Codes", "product": None,
         "version": "4.5", "chunk_count": 1, "pages": {"first": 10, "last": 12},
         "page_labels": {"first": "A-1", "last": "A-3"}, "indexed_pages": 3},
    ]
    return fake, phys, expected


def test_source_catalog_entries_are_exact_and_read_labels_and_pages_only():
    """One entry per bound revision (not inherited markers) with extent, end labels and
    text pages; the scan projects only identity and page fields, never text."""
    from rosetta.ingest.catalog import DATA_FIELDS, build_source_catalog

    fake, phys, expected = _catalog_store()
    entries = build_source_catalog(fake, phys)
    assert entries == expected
    data_scans = [proj for coll, proj in fake.projections if coll == phys]
    assert data_scans and all(proj == list(DATA_FIELDS) for proj in data_scans)
    assert "SENTINEL" not in repr(entries)


@pytest.mark.parametrize("damage", [
    "marker-without-data", "data-without-marker", "count", "doc-id", "label-disagrees",
    "page-span", "duplicate-marker", "no-markers", "sha",
])
def test_source_catalog_refuses_a_build_it_cannot_account_for(damage):
    from rosetta.ingest.catalog import SourceCatalogError, build_source_catalog

    fake, phys, _ = _catalog_store()
    data, control = fake.collections[phys], fake.collections[phys + "__completions"]
    if damage == "marker-without-data":
        fake.collections[phys] = [p for p in data if p.payload["doc_id"] != "GC31-2"]
    elif damage == "data-without-marker":
        fake.collections[phys + "__completions"] = [p for p in control if p.id != "m3"]
    elif damage == "count":
        control[0].payload["expected_chunks"] = 4
    elif damage == "doc-id":
        data[0].payload["doc_id"] = "SC27-9"
    elif damage == "label-disagrees":
        data[1].payload["version"] = "2.4"
    elif damage == "page-span":
        data[2].payload["page_end"] = 4
    elif damage == "duplicate-marker":
        control.append(SimpleNamespace(id="m1b", vector=None, payload=dict(control[0].payload)))
    elif damage == "no-markers":
        fake.collections[phys + "__completions"] = control[3:]
    elif damage == "sha":
        control[2].payload["sha256"] = "e" * 64
    with pytest.raises(SourceCatalogError):
        build_source_catalog(fake, phys)


def test_receipt_schemas_bind_the_source_catalog_summary():
    """Schema 3 requires an exact catalog summary; schema 1 and 2 receipts
    still decode (their builds serve without a catalog) and cannot carry one."""
    from rosetta.ingest.build import decode_build_binding
    from rosetta.ingest.catalog import catalog_summary

    control = "corpus__gen_x__completions"
    seal = {"schema": 1, "data": {"count": 1, "sha256": "a" * 64}, "control": {"count": 2, "sha256": "b" * 64}}
    base = {"record_type": "publication-metadata", "target_collection": control, "build_schema": 3,
            "build_id": "12345678-1234-4234-8234-123456789abc", "logical_alias": "corpus",
            "data_collection": "corpus__gen_x", "gen_fp": "g", "corpus_fp": "c", "content_seal": seal}
    summary = catalog_summary(_catalog_store()[2])
    assert decode_build_binding({**base, "source_catalog": summary}, control).physical == "corpus__gen_x"
    for bad in (None, {**summary, "count": 0}, {**summary, "sha256": "x"}, {**summary, "schema": 2},
                {**summary, "extra": 1}):
        payload = {**base, "source_catalog": bad} if bad is not None else dict(base)
        with pytest.raises(ValueError):
            decode_build_binding(payload, control)
    assert decode_build_binding({**base, "build_schema": 2}, control).build_id == base["build_id"]
    with pytest.raises(ValueError, match="schema 3"):
        decode_build_binding({**base, "build_schema": 2, "source_catalog": summary}, control)


def _catalog_entries(fake, physical):
    from rosetta.ingest.catalog import read_source_catalog

    return read_source_catalog(fake, physical + "__completions")


def test_publication_seals_its_source_catalog_and_the_next_runs_keep_it_exact(tmp_path, monkeypatch):
    """Entries are written before a schema-3 receipt and sealed; reruns re-certify
    read-only, tampering is refused, and retired documents drop out."""
    from copy import deepcopy

    from rosetta.ingest.catalog import (
        CATALOG_RECORD_TYPE,
        build_source_catalog,
        catalog_summary,
    )
    from rosetta.ingest.completion import stale_completion_markers
    from rosetta.ingest.publish import read_publication_record

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    first = fake.aliases[ALIAS]
    entries = _catalog_entries(fake, first)
    assert [e["doc_id"] for e in entries] == [DOC_A]
    assert entries == build_source_catalog(fake, first)
    markers = [p.payload for p in fake.collections[first + "__completions"]
               if p.payload.get("target_collection") == first and "record_type" not in p.payload]
    assert entries[0]["chunk_count"] == markers[0]["expected_chunks"]
    assert entries[0]["source_revision"] == markers[0]["source_rev"]
    receipt = read_publication_record(fake, first + "__completions")
    assert receipt["build_schema"] == 3 and receipt["source_catalog"] == catalog_summary(entries)
    # Entries never look like completion markers to the control readers.
    entry_points = [p for p in fake.collections[first + "__completions"]
                    if p.payload.get("record_type") == CATALOG_RECORD_TYPE]
    assert len(entry_points) == 1 and "doc_id" not in entry_points[0].payload
    settings = _settings(qdrant_collection=first)
    assert stale_completion_markers(fake, settings, receipt["gen_fp"])[0] == 1  # only the real marker

    before = deepcopy(fake.collections), dict(fake.aliases)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert (fake.collections, fake.aliases) == before

    entry_points[0].payload["entry"]["title"] = "tampered"
    with pytest.raises(RuntimeError):
        _run_main(monkeypatch, corpus, progress)
    entry_points[0].payload["entry"] = deepcopy(entries[0])

    _build_doc_with_id(corpus, "doc_b", DOC_B)
    assert _run_main(monkeypatch, corpus, progress) == 0
    second = fake.aliases[ALIAS]
    assert second != first
    assert sorted(e["doc_id"] for e in _catalog_entries(fake, second)) == [DOC_A, DOC_B]
    assert _catalog_entries(fake, first) == entries  # the retained build is untouched

    (corpus / "doc_a.pdf").unlink()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A) == 0
    third = fake.aliases[ALIAS]
    assert [e["doc_id"] for e in _catalog_entries(fake, third)] == [DOC_B]


@pytest.mark.parametrize("damage", ["lost-entry", "altered-entry"])
def test_a_catalog_that_does_not_read_back_is_never_sealed(tmp_path, monkeypatch, damage):
    from rosetta.ingest import run_ingest
    from rosetta.ingest.catalog import CATALOG_RECORD_TYPE

    _publish_env(monkeypatch)
    fake = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    upsert = fake.upsert

    def damaged(collection, *, points, wait=True):
        if any((p.payload or {}).get("record_type") == CATALOG_RECORD_TYPE for p in points):
            if damage == "lost-entry":
                return SimpleNamespace()
            points[0].payload["entry"]["indexed_pages"] += 1
        return upsert(collection, points=points, wait=wait)

    monkeypatch.setattr(fake, "upsert", damaged)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    with pytest.raises(RuntimeError, match="source catalog"):
        _run_main(monkeypatch, corpus, tmp_path / "inventory.jsonl")
    assert not fake.aliases and not fake.alias_calls
    # Checked before the receipt, so the damage was never sealed: an
    # ordinary retry rewrites the entries and publishes them exactly.
    monkeypatch.setattr(fake, "upsert", upsert)
    assert _run_main(monkeypatch, corpus, tmp_path / "inventory.jsonl") == 0
    published = fake.aliases[ALIAS]
    from rosetta.ingest.catalog import build_source_catalog

    assert _catalog_entries(fake, published) == build_source_catalog(fake, published)


def test_interrupted_catalog_publication_resumes_with_identical_entries(tmp_path, monkeypatch):
    """A crash before the receipt leaves the alias untouched and the retry rebuilds
    identical entries; a sealed schema-2 candidate is refused without mutation."""
    import json
    from copy import deepcopy

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    with monkeypatch.context() as patch:
        def crash(*args, **kwargs):
            raise RuntimeError("injected crash before the receipt")
        patch.setattr(run_ingest, "write_publication_metadata", crash)
        with pytest.raises(RuntimeError, match="injected crash"):
            _run_main(monkeypatch, corpus, progress)
    staging = json.loads(publish_state_path(progress, ALIAS).read_text())["staging"]
    written = _catalog_entries(fake, staging)
    assert written and not fake.aliases
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == staging
    assert _catalog_entries(fake, staging) == written

    fake = PublishFake()  # a separate store: an older release's interrupted, sealed build
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: fake)
    other = tmp_path / "other"
    other.mkdir()
    _build_doc_with_id(other, "doc_b", DOC_B)
    progress_b = tmp_path / "inventory_b.jsonl"
    fake.fail_swap = "raise"
    with pytest.raises(RuntimeError, match="injected swap failure"):
        _run_main(monkeypatch, other, progress_b)
    sidecar = publish_state_path(progress_b, ALIAS)
    control = json.loads(sidecar.read_text())["staging"] + "__completions"
    receipt = next(p for p in fake.collections[control] if p.payload.get("record_type") == "publication-metadata")
    receipt.payload["build_schema"] = 2
    del receipt.payload["source_catalog"]
    before = deepcopy(fake.collections), dict(fake.aliases), sidecar.read_bytes()
    fake.fail_swap = None
    with pytest.raises(RuntimeError, match="old-format"):
        _run_main(monkeypatch, other, progress_b)
    assert (fake.collections, fake.aliases, sidecar.read_bytes()) == before


# ------------------------------------------------ corpus confinement
def _nothing_written(fake: PublishFake, progress: Path) -> bool:
    return not fake.collections and not fake.aliases and not progress.exists()


@pytest.mark.parametrize("shape", ["file", "chain", "relative", "relative-deep"])
def test_out_of_root_link_variants_are_refused_and_outside_bytes_never_served(
    tmp_path, monkeypatch, shape
):
    """A file symlink, a link chain and relative `../` targets resolving outside the
    root are a typed planning refusal before any write."""
    from rosetta.ingest.corpus_scan import OutOfRootLinkError

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "normal", DOC_A)
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = _build_doc_with_id(outside, "confidential", DOC_B)
    if shape == "file":
        link = corpus / "linked.pdf"
        link.symlink_to(secret)
    elif shape == "chain":
        (corpus / "l2.pdf").symlink_to(secret)
        link = corpus / "l1.pdf"
        link.symlink_to("l2.pdf")
    elif shape == "relative":
        link = corpus / "l1.pdf"
        link.symlink_to("../outside/confidential.pdf")
    else:
        (corpus / "a" / "b").mkdir(parents=True)
        link = corpus / "a" / "b" / "l1.pdf"
        link.symlink_to("../../../outside/confidential.pdf")
    with pytest.raises(OutOfRootLinkError, match=link.name):
        _run_main(monkeypatch, corpus, progress)
    assert _nothing_written(fake, progress)


def test_in_root_file_symlink_and_symlinked_directory_policy(tmp_path, monkeypatch):
    """Policy: a file symlink resolving inside the root is walked; a
    symlinked directory is never traversed (its PDFs are not the corpus),
    in-root or not, and the skip is logged with a fixed action."""
    from rosetta.ingest.corpus_scan import confined_documents

    corpus = tmp_path / "corpus"
    (corpus / "real").mkdir(parents=True)
    pdf = _build_doc_with_id(corpus / "real", "a", DOC_A)
    (corpus / "alias.pdf").symlink_to(pdf)
    outside = tmp_path / "outside"
    outside.mkdir()
    _build_doc_with_id(outside, "o", DOC_B)
    (corpus / "linkdir").symlink_to(outside, target_is_directory=True)
    (corpus / "samedir").symlink_to(corpus / "real", target_is_directory=True)
    assert [p.name for p in confined_documents(corpus)] == ["alias.pdf", "a.pdf"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
@pytest.mark.parametrize("mode", [0o000, 0o444, 0o311])
def test_unreadable_subtree_fails_closed_before_any_write(tmp_path, monkeypatch, mode):
    """A directory with mode 0o000, 0o444 or 0o311 makes the walk partial: publication
    refuses with a typed error and writes nothing."""
    from rosetta.ingest.corpus_scan import UnreadableSubtreeError

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "a", DOC_A)
    hidden = corpus / "hidden"
    hidden.mkdir()
    _build_doc_with_id(hidden, "b", DOC_B)
    hidden.chmod(mode)
    try:
        with pytest.raises(UnreadableSubtreeError, match="hidden"):
            _run_main(monkeypatch, corpus, progress)
        assert _nothing_written(fake, progress)
    finally:
        hidden.chmod(0o755)


def _store_view(fake: PublishFake, progress: Path) -> tuple:
    """What a publish leaves: aliases, every collection's point ids and doc ids, and the
    publication files beside the inventory. A build alias names its build's random id,
    which is masked."""

    def mask(name: str) -> str:
        return re.sub(r"__build_[0-9a-f-]{36}", "__build_<id>", name)

    aliases = {mask(name): target for name, target in fake.aliases.items()}
    collections = {
        name: sorted((str(p.id), (p.payload or {}).get("doc_id")) for p in points)
        for name, points in fake.collections.items()
    }
    files = sorted(p.name for p in progress.parent.iterdir() if p.name.startswith("publish-"))
    return aliases, collections, files


def _count_embed_requests(monkeypatch) -> list[int]:
    """Count the ingest's embedding requests (the real embedder still answers)."""
    from rosetta.ingest import run_ingest

    requests: list[int] = []
    real_embed_batch = run_ingest.embed_batch

    def counting_embed_batch(*args, **kwargs):
        requests.append(1)
        return real_embed_batch(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "embed_batch", counting_embed_batch)
    return requests


def _unreadable_reports(capsys) -> list[str]:
    """The paths of the fixed unreadable-file error lines the run printed."""
    reports = []
    for line in capsys.readouterr().err.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("action") == "error" and entry.get("error_type") == "UnreadableFile":
            reports.append(entry["path"])
    return sorted(reports)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
@pytest.mark.parametrize("recovery", [(), ("--reingest",)], ids=["ordinary", "reingest"])
def test_unreadable_file_stops_before_staging_and_the_next_run_publishes(
    tmp_path, monkeypatch, capsys, recovery
):
    """Any unreadable file stops a publish run before staging: one fixed `error` line per
    unreadable file, exit 1, no embedding request, and nothing written: no inventory record,
    publish state or collection. Once the files are readable the next run, ordinary or
    `--reingest`, publishes the whole corpus and leaves exactly what a clean publish of the
    same corpus leaves."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "good", DOC_A)
    bad = [_build_doc_with_id(corpus, "bad1", DOC_B), _build_doc_with_id(corpus, "bad2", "SA22-0000-02")]
    embed_requests = _count_embed_requests(monkeypatch)
    for path in bad:
        path.chmod(0)
    try:
        assert _run_main(monkeypatch, corpus, progress) == 1
    finally:
        for path in bad:
            path.chmod(0o644)
    assert _unreadable_reports(capsys) == sorted(str(path) for path in bad)
    assert embed_requests == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["corpus"]  # no inventory, lock or state
    assert not fake.collections and not fake.aliases

    assert _run_main(monkeypatch, corpus, progress, *recovery) == 0
    assert embed_requests
    assert _live_doc_ids(fake) == {DOC_A, DOC_B, "SA22-0000-02"}
    assert {record.status for record in load_inventory(progress).values()} == {"upserted"}
    recovered = _store_view(fake, progress)

    control = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: control)
    control_progress = tmp_path / "control" / "inv.jsonl"
    control_progress.parent.mkdir()
    assert _run_main(monkeypatch, corpus, control_progress, *recovery) == 0
    assert recovered == _store_view(control, control_progress)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
@pytest.mark.parametrize("repair", ["readable_again", "removed_and_retired"])
def test_a_published_file_turned_unreadable_stops_and_keeps_its_approved_history(
    tmp_path, monkeypatch, capsys, repair
):
    """A published document whose file turns unreadable stops the run with its fixed
    `error` line, and the run writes nothing: the inventory keeps the document's approved
    record. Readable again with the same bytes, the next ordinary run re-certifies live
    with no embedding request; removed, `--retire-doc` retires it as any removed
    published document."""
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    published = _store_view(fake, progress)
    inventory = progress.read_bytes()
    embed_requests = _count_embed_requests(monkeypatch)
    bad = corpus / "doc_b.pdf"
    capsys.readouterr()
    bad.chmod(0)
    try:
        assert _run_main(monkeypatch, corpus, progress) == 1
    finally:
        bad.chmod(0o644)
    assert _unreadable_reports(capsys) == [str(bad)]
    assert embed_requests == []
    assert progress.read_bytes() == inventory
    assert not publish_state_path(progress, ALIAS).exists()
    assert _store_view(fake, progress) == published

    if repair == "readable_again":
        assert _run_main(monkeypatch, corpus, progress) == 0
        assert embed_requests == []
        assert fake.aliases[ALIAS] == live
        assert _live_doc_ids(fake) == {DOC_A, DOC_B}
    else:
        bad.unlink()
        assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_B) == 0
        assert _live_doc_ids(fake) == {DOC_A}


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_corpus_of_only_unreadable_files_reports_each_and_exits_nonzero(tmp_path, monkeypatch, capsys):
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    bad = [_build_doc_with_id(corpus, "x", DOC_A), _build_doc_with_id(corpus, "y", DOC_B)]
    for b in bad:
        b.chmod(0)
    try:
        assert _run_main(monkeypatch, corpus, progress) == 1
    finally:
        for b in bad:
            b.chmod(0o644)
    assert _unreadable_reports(capsys) == sorted(str(b) for b in bad)
    assert not progress.exists()
    assert not fake.aliases and not fake.collections


def _parse_task(corpus: Path, path: Path, sha: str):
    from rosetta.ingest import run_ingest

    return run_ingest.ParseTask(str(path), None, None, None, str(corpus), sha, False, None)


@pytest.mark.parametrize(
    ("damage", "error_type", "message"),
    [
        ("moved", "WalkedFileMovedError",
         "walked_file_outside_root: walked file no longer resolves inside the corpus root"),
        ("changed", "WalkedFileChangedError",
         "walked_file_changed: walked file changed after the corpus scan"),
    ],
)
def test_walked_file_damage_after_the_scan_is_refused_at_parse_time(
    tmp_path, monkeypatch, damage, error_type, message
):
    """TOCTOU: a path that became a symlink to an outside file, or whose
    bytes differ from the walk-time digest, is refused with its fixed record
    after the worker read it — never parsed, chunked or served."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.ibm_pdf import sha256_file

    _publish_env(monkeypatch)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    pdf = _build_doc_with_id(corpus, "a", DOC_A)
    sha = sha256_file(pdf)
    if damage == "moved":
        outside = tmp_path / "outside"
        outside.mkdir()
        secret = _build_doc_with_id(outside, "o", DOC_B)
        pdf.unlink()
        pdf.symlink_to(secret)

        def forbidden(*args, **kwargs):
            raise AssertionError("outside bytes were parsed")

        monkeypatch.setattr(run_ingest, "parse_walked", forbidden)
    else:
        _build_doc_with_id(corpus, "a", DOC_B)  # same path, different bytes
    record, _, chunks, vectors, _ = run_ingest._parse_one(_parse_task(corpus, pdf, sha))
    assert record.status == "error" and record.error_type == error_type
    assert record.error == message
    assert chunks == [] and vectors == []


def test_swap_and_restore_during_parse_never_feeds_foreign_bytes_to_the_parser(tmp_path, monkeypatch):
    """The path is swapped and restored while the parser runs, so a digest re-read would
    pass; the worker parses a private copy of the verified bytes."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.ibm_pdf import sha256_file

    _publish_env(monkeypatch)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    pdf = _build_doc_with_id(corpus, "a", DOC_A)
    sha = sha256_file(pdf)
    original = pdf.read_bytes()
    foreign = _build_doc_with_id(tmp_path, "foreign", DOC_B).read_bytes()
    real_parse = run_ingest.parse_walked
    seen = []

    def swapping_parse(path, *args, **kwargs):
        seen.append(Path(path))
        pdf.write_bytes(foreign)
        try:
            return real_parse(path, *args, **kwargs)
        finally:
            pdf.write_bytes(original)

    monkeypatch.setattr(run_ingest, "parse_walked", swapping_parse)
    record, parsed, chunks, _vectors, _ = run_ingest._parse_one(_parse_task(corpus, pdf, sha))
    assert record.status != "error", record.error
    assert record.path == str(pdf)
    assert seen and seen[0] != pdf
    assert parsed.doc_id == DOC_A
    assert chunks


def test_in_root_symlink_keeps_target_labels_and_identity_through_the_private_copy(
    tmp_path, monkeypatch
):
    """Labels come from the symlink target and the stem from the link name, so doc_id,
    labels and source_rev equal parse_pdf(<live lexical path>)."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.ibm_pdf import parse_pdf, sha256_file

    _publish_env(monkeypatch)
    corpus = tmp_path / "corpus"
    (corpus / "misc" / "Precisely" / "x").mkdir(parents=True)
    (corpus / "IBM" / "zOS" / "2.5").mkdir(parents=True)
    target = _build_doc_with_id(corpus / "misc" / "Precisely" / "x", "b", DOC_A)
    link = corpus / "IBM" / "zOS" / "2.5" / "a.pdf"
    link.symlink_to(target)
    sha = sha256_file(link)
    expected = parse_pdf(link, corpus_root=corpus, sha256=sha)
    assert expected.product != "zOS"  # the guard is only meaningful if target labels differ
    record, parsed, _chunks, _vectors, _ = run_ingest._parse_one(_parse_task(corpus, link, sha))
    assert record.status != "error", record.error
    assert record.path == str(link)
    assert (parsed.doc_id, parsed.vendor, parsed.product, parsed.version) == (
        expected.doc_id,
        expected.vendor,
        expected.product,
        expected.version,
    )
    assert record.source_rev == run_ingest.walked_source_rev(expected)


# ------------------------------------------------ publish I/O dedup
class _CountingPublishFake(PublishFake):

    def __init__(self, dim: int = 256):
        super().__init__(dim)
        self.scroll_calls: list[tuple[str, object, int, object, bool]] = []
        self.retrieve_calls: list[tuple[str, int, bool]] = []
        self.exists_calls: list[str] = []
        self.upsert_waits: list[tuple[str, int, bool]] = []

    def reset_counts(self) -> None:
        self.scroll_calls.clear()
        self.retrieve_calls.clear()
        self.exists_calls.clear()
        self.upsert_waits.clear()

    def collection_exists(self, name):
        self.exists_calls.append(name)
        return super().collection_exists(name)

    def scroll(
        self,
        collection,
        *,
        scroll_filter=None,
        limit=10,
        with_payload=None,
        with_vectors=False,
        offset=None,
    ):
        self.scroll_calls.append((collection, scroll_filter, limit, with_payload, with_vectors))
        return super().scroll(
            collection,
            scroll_filter=scroll_filter,
            limit=limit,
            with_payload=with_payload,
            with_vectors=with_vectors,
            offset=offset,
        )

    def retrieve(self, collection, ids, *, with_payload=True, with_vectors=False):
        self.retrieve_calls.append((collection, len(ids), with_vectors))
        return super().retrieve(
            collection, ids, with_payload=with_payload, with_vectors=with_vectors
        )

    def upsert(self, collection, *, points, wait=True):
        self.upsert_waits.append((collection, len(points), wait))
        return super().upsert(collection, points=points, wait=wait)


def test_build_and_cut_over_single_seal_and_bounded_verification_scans(tmp_path, monkeypatch):
    """The content seal is captured once. One verification scan serves the commit of the contract, and
    one after the last write and the index build verify_all_complete and the catalog: what was read
    before them says nothing about the passages the seal covers. All within ingest_scan_page_size."""
    from rosetta.ingest import publish, run_ingest, seal
    from rosetta.ingest.publish import verify_publication_seal

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_CountingPublishFake())
    monkeypatch.setenv("INGEST_SCAN_PAGE_SIZE", "500")
    doc_ids = [f"SA22-900{i}-00" for i in range(5)]
    for i, doc_id in enumerate(doc_ids):
        _build_doc_with_id(corpus, f"doc_{i}", doc_id)

    seal_calls = 0
    real_capture = seal.capture_content_seal

    def counting_capture(*args, **kwargs):
        nonlocal seal_calls
        seal_calls += 1
        return real_capture(*args, **kwargs)

    monkeypatch.setattr(publish, "capture_content_seal", counting_capture)

    # Reset counters right as migration commit starts so we measure the
    # post-upsert commit + verify_all_complete + catalog + seal phase cleanly.
    real_commit = run_ingest._commit_migration_representation

    def observing_commit(*args, **kwargs):
        fake.reset_counts()
        return real_commit(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_commit_migration_representation", observing_commit)

    assert _run_main(monkeypatch, corpus, progress) == 0
    published = fake.aliases[ALIAS]
    controls = published + "__completions"

    # Single content-seal capture under the publish lock (not back-to-back twice).
    assert seal_calls == 1
    data_vector_retrieves = [c for c in fake.retrieve_calls if c[0] == published and c[2]]
    assert len(data_vector_retrieves) == 1

    # Bounded scroll counts across commit, seal, and verify_all_complete with build_source_catalog:
    # No N+1 per-document scrolls.
    # Beside the page scans, the access label step and the last check each ask one question of one point per label.
    label_question = [c for c in fake.scroll_calls if c[0] == published and c[2] == 1]
    assert len(label_question) == 2, label_question
    data_scrolls = [c for c in fake.scroll_calls if c[0] == published and c[2] != 1]
    assert len(data_scrolls) <= 3, f"expected <=3 data scrolls, got {len(data_scrolls)}: {data_scrolls}"
    assert all(c[2] == 500 for c in data_scrolls), f"expected page_size=500, got {[c[2] for c in data_scrolls]}"

    control_scrolls = [c for c in fake.scroll_calls if c[0] == controls]
    assert len(control_scrolls) <= 6, f"expected bounded control scrolls, got {len(control_scrolls)}: {control_scrolls}"
    assert all(c[2] == 500 for c in control_scrolls), f"expected page_size=500, got {[c[2] for c in control_scrolls]}"

    # Next ordinary operation #1: steady-state no-op rerun succeeds read-only with bounded scans.
    seal_calls = 0
    fake.reset_counts()
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == published
    assert fake.upsert_waits == [], "steady-state rerun must be zero-write"
    assert seal_calls == 1, "steady-state rerun must still independently verify the content seal"
    steady_data_scrolls = [c for c in fake.scroll_calls if c[0] == published and c[2] != 1]
    assert len(steady_data_scrolls) <= 2, f"expected <=2 steady data scrolls, got {len(steady_data_scrolls)}"
    steady_control_scrolls = [c for c in fake.scroll_calls if c[0] == controls]
    assert len(steady_control_scrolls) <= 3, f"expected <=3 steady control scrolls, got {len(steady_control_scrolls)}"

    # Next ordinary operation #2: serving gate + search over the published alias succeeds.
    import asyncio

    from rosetta.ingest.representation import resolve_serving_generation
    from rosetta.ingest.rules_version import extraction_rules_version
    from rosetta.ports import AsyncReaderAdapter

    assert verify_publication_seal(fake, controls) is True
    physical, outcome, _ = asyncio.run(
        resolve_serving_generation(
            AsyncReaderAdapter(fake), _settings(qdrant_collection=ALIAS), extraction_rules_version()
        )
    )
    assert (physical, outcome) == (published, "compatible")
    served_docs = {(p.payload or {}).get("doc_id") for p in fake.alias_target_points(ALIAS)}
    assert served_docs == set(doc_ids)


@pytest.mark.parametrize("tamper", ["content-seal", "catalog-summary", "build-id", "collection-point"])
def test_publish_tampered_receipt_and_point_fail_closed(tmp_path, monkeypatch, tamper):
    """Readback rejects altered receipt fields before cutover (including mutation during
    upsert); the steady-state seal check catches tampered points."""
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)

    if tamper in ("content-seal", "catalog-summary", "build-id"):
        real_upsert = fake.upsert

        def corrupt_receipt(collection, *, points, wait=True):
            if any((p.payload or {}).get("record_type") == "publication-metadata" for p in points):
                if tamper == "content-seal":
                    points[0].payload["content_seal"]["data"]["sha256"] = "0" * 64
                elif tamper == "catalog-summary":
                    points[0].payload["source_catalog"]["sha256"] = "0" * 64
                else:
                    points[0].payload["build_id"] = "00000000-0000-4000-8000-000000000000"
            return real_upsert(collection, points=points, wait=wait)

        monkeypatch.setattr(fake, "upsert", corrupt_receipt)
        with pytest.raises(RuntimeError):
            _run_main(monkeypatch, corpus, progress)
        assert not fake.aliases and not fake.alias_calls
    else:
        assert _run_main(monkeypatch, corpus, progress) == 0
        published = fake.aliases[ALIAS]
        target_pt = fake.collections[published][0]
        target_pt.vector["dense"] = [1.0] + [0.0] * 255
        with pytest.raises(RuntimeError, match="seal"):
            _run_main(monkeypatch, corpus, progress)


@pytest.mark.parametrize("trailing_empty_page", [False, True])
def test_clone_collection_pipelines_upserts_and_avoids_second_source_scan(trailing_empty_page):
    """Under the explicit 1/1/1 policy clone_collection upserts intermediate pages with wait=False,
    ends with a wait=True barrier (even on an empty trailing page), and verifies
    dst IDs against the IDs observed during copy without re-scrolling src."""
    from rosetta.ingest.qdrant_io import clone_collection

    class _CloneCountingFake(_CountingPublishFake):
        def scroll(
            self,
            collection,
            *,
            scroll_filter=None,
            limit=10,
            with_payload=None,
            with_vectors=False,
            offset=None,
        ):
            self.scroll_calls.append((collection, scroll_filter, limit, with_payload, with_vectors))
            stored = self._filtered(collection, scroll_filter)
            start = int(offset) if offset is not None else 0
            page = stored[start : start + limit]
            if trailing_empty_page and collection == "src_col" and page and start + limit == len(stored):
                # Simulate a server returning a non-None offset at an exact page boundary.
                return page, str(start + limit)
            nxt = str(start + limit) if start + limit < len(stored) else None
            return page, nxt

    fake = _CloneCountingFake()
    count = 200 if trailing_empty_page else 250
    fake.collections["src_col"] = [
        models.PointStruct(
            id=f"00000000-0000-0000-0000-{i:012d}",
            vector={"dense": [0.0] * 256, "bm25": models.SparseVector(indices=[0], values=[1.0])},
            payload={"doc_id": "D", "text": f"p{i}"},
        )
        for i in range(count)
    ]
    settings = _settings(
        ingest_scan_page_size=100,
        qdrant_shard_number=1,
        qdrant_replication_factor=1,
        qdrant_write_consistency_factor=1,
    )
    clone_collection(fake, settings, "src_col", "dst_col")

    assert len(fake.collections["dst_col"]) == count
    dst_upserts = [(n, w) for col, n, w in fake.upsert_waits if col == "dst_col"]
    assert len(dst_upserts) >= 2
    assert dst_upserts[-1][1] is True, f"final upsert must be synchronous barrier: {dst_upserts}"
    assert any(w is False for _, w in dst_upserts[:-1]), f"intermediate pages must pipeline with wait=False: {dst_upserts}"

    # No second ID-only scan of src_col after copying (only the copy scrolls with vectors).
    src_id_only_scrolls = [c for c in fake.scroll_calls if c[0] == "src_col" and not c[4]]
    assert src_id_only_scrolls == [], f"unexpected post-copy src ID scan: {src_id_only_scrolls}"
    dst_id_scrolls = [c for c in fake.scroll_calls if c[0] == "dst_col" and not c[4]]
    assert dst_id_scrolls, "dst ID verification scan must still run"


@pytest.mark.parametrize(
    "policy",
    [
        # The production tuple.
        {"qdrant_shard_number": 6, "qdrant_replication_factor": 3, "qdrant_write_consistency_factor": 2},
        # No policy selected: the server default creates the target, and on a
        # multi-peer cluster that default is one shard per peer. 1/1/1 is never
        # inferred from unset values (docs/deploy.md, collection policy).
        {},
        # A partial tuple is not the explicit 1/1/1 claim either.
        {"qdrant_shard_number": 1},
    ],
    ids=["6/3/2", "unset", "partial"],
)
@pytest.mark.parametrize(
    ("count", "trailing_empty_page"),
    [
        (201, False),  # 3 pages: 100, 100, 1-point final page -> only 1 of 6 shards touched last
        (200, True),   # 2 pages + empty trailing page -> single-point barrier touches only 1 of 6 shards
    ],
)
def test_clone_collection_6_3_2_flushes_every_shard_synchronously(count, trailing_empty_page, policy):
    """Unless the explicit 1/1/1 tuple is selected, every cloned page uses wait=True so
    all shards flush before dst ID verification."""
    from rosetta.ingest.qdrant_io import clone_collection

    class _ShardedCloneFake(_CountingPublishFake):
        """Models Qdrant per-shard visibility: wait=False buffers per shard;
        wait=True flushes ONLY the shards touched by that call's points."""

        def __init__(self, shards: int = 6):
            super().__init__()
            self.shards = shards
            self.unflushed: dict[str, dict[int, list]] = {}

        def _shard_of(self, point_id: object) -> int:
            return int(str(point_id).rsplit("-", 1)[-1]) % self.shards

        def scroll(
            self,
            collection,
            *,
            scroll_filter=None,
            limit=10,
            with_payload=None,
            with_vectors=False,
            offset=None,
        ):
            self.scroll_calls.append((collection, scroll_filter, limit, with_payload, with_vectors))
            stored = self._filtered(collection, scroll_filter)
            start = int(offset) if offset is not None else 0
            page = stored[start : start + limit]
            if trailing_empty_page and collection == "src_col" and page and start + limit == len(stored):
                return page, str(start + limit)
            nxt = str(start + limit) if start + limit < len(stored) else None
            return page, nxt

        def upsert(self, collection, *, points, wait=True):
            self.upsert_waits.append((collection, len(points), wait))
            if collection != "dst_col":
                return super().upsert(collection, points=points, wait=wait)
            buf = self.unflushed.setdefault(collection, {})
            touched: set[int] = set()
            for pt in points:
                sh = self._shard_of(pt.id)
                touched.add(sh)
                buf.setdefault(sh, []).append(pt)
            if wait:
                to_commit = []
                for sh in sorted(touched):
                    to_commit.extend(buf.pop(sh, []))
                if to_commit:
                    super().upsert(collection, points=to_commit, wait=True)
            return SimpleNamespace()

    fake = _ShardedCloneFake(shards=6)
    fake.collections["src_col"] = [
        models.PointStruct(
            id=f"00000000-0000-0000-0000-{i:012d}",
            vector={"dense": [0.0] * 256, "bm25": models.SparseVector(indices=[0], values=[1.0])},
            payload={"doc_id": "D", "text": f"p{i}"},
        )
        for i in range(count)
    ]
    settings = _settings(ingest_scan_page_size=100, **policy)
    clone_collection(fake, settings, "src_col", "dst_col")

    assert len(fake.collections["dst_col"]) == count
    assert not fake.unflushed.get("dst_col"), f"unflushed shards remained: {fake.unflushed}"
    dst_upserts = [(n, w) for col, n, w in fake.upsert_waits if col == "dst_col"]
    assert len(dst_upserts) >= 2
    assert all(w is True for _, w in dst_upserts), (
        f"multi-shard/replicated clone must use wait=True on every page: {dst_upserts}"
    )
    src_id_only_scrolls = [c for c in fake.scroll_calls if c[0] == "src_col" and not c[4]]
    assert src_id_only_scrolls == [], f"unexpected post-copy src ID scan: {src_id_only_scrolls}"





# ------------------------------------------------- carry forward
DOC_D = "SA22-0000-03"


def _capture_parses(monkeypatch) -> list[str]:
    from rosetta.ingest import run_ingest

    parsed: list[str] = []
    original = run_ingest._parse_one

    def capture(args):
        parsed.append(Path(args[0]).stem)
        return original(args)

    monkeypatch.setattr(run_ingest, "_parse_one", capture)
    return parsed


def _doc_markers(fake: PublishFake, physical: str, doc_id: str) -> list[dict]:
    return [
        p.payload for p in fake.collections.get(physical + "__completions", [])
        if (p.payload or {}).get("doc_id") == doc_id
    ]


def _doc_points(fake: PublishFake, physical: str, doc_id: str) -> list[dict]:
    return sorted(
        (p.model_dump() for p in fake.collections[physical] if p.payload.get("doc_id") == doc_id),
        key=lambda d: str(d["id"]),
    )


def _assert_carried(fake: PublishFake, physical: str, doc_id: str, ancestor: str) -> None:
    markers = _doc_markers(fake, physical, doc_id)
    assert [(m["target_collection"], m.get("carried_from")) for m in markers] == [(physical, ancestor)]


def _spoil(points: list, doc_id: str, how: str) -> None:
    """Change the first stored point of a document, in this collection only: a copied generation
    shares its point objects with its source."""
    at = next(i for i, p in enumerate(points) if p.payload.get("doc_id") == doc_id)
    point = points[at].model_copy(deep=True)
    if how == "dense":
        point.vector["dense"] = [-x for x in point.vector["dense"]]
    elif how == "sparse":
        point.vector["bm25"].values[0] += 0.5
    elif how == "text":
        point.payload["text"] = "Corrupt stored text"
    elif how == "page":
        point.payload["page_start"] = point.payload["page_end"] + 1  # the source catalog refuses it
    elif how == "surplus":
        points.append(point.model_copy(update={"id": "00000000-0000-4000-8000-0000000013a2"}))
        return
    points[at:at + 1] = [] if how == "missing" else [point]


def _recorded(progress) -> dict:
    from rosetta.ingest.publish import publish_state_path

    return json.loads(publish_state_path(progress, ALIAS).read_text())


def _then(monkeypatch, owner, name: str, step) -> None:
    """Run `step` each time right after `owner.name` has returned."""
    real = getattr(owner, name)

    def wrapped(*args, **kwargs):
        result = real(*args, **kwargs)
        step()
        return result

    monkeypatch.setattr(owner, name, wrapped)


@pytest.mark.parametrize("after", ["_run_impl", "data_seal"])
@pytest.mark.parametrize("documents", [1, 3])  # one is checked by itself, several by one read
@pytest.mark.parametrize("damage", [{"page_start": 9999}, {"page_end": None}, {"title": 7}, {"version": "another"}], ids=repr)
def test_a_document_the_source_catalog_cannot_take_is_embedded_again_by_the_same_command(
    tmp_path, monkeypatch, documents, damage, after
):
    """The catalog reads fields that no marker covers. A document whose passages were damaged there after its
    check, up to the read that seals them, is not complete: the run names its file, and the same command
    embeds that document and no other, where it would else skip it and end at the catalog each time."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    for n in range(documents):
        _build_doc_with_id(corpus, f"doc_{n}", f"SA22-0000-0{n}")
    sound: list[dict] = []

    def once():
        if not sound:
            [staging] = _gen_collections(fake)
            sound.extend(_doc_points(fake, staging, "SA22-0000-00"))
            next(p for p in fake.collections[staging] if p.payload["doc_id"] == "SA22-0000-00").payload.update(damage)

    _then(monkeypatch, run_ingest, after, once)
    with pytest.raises(RuntimeError, match=r"incomplete for 1 path\(s\) .*doc_0\.pdf"):
        _run_main(monkeypatch, corpus, progress)
    assert len(sound) > 1 and ALIAS not in fake.aliases
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert parsed == ["doc_0"]
    assert _doc_points(fake, fake.aliases[ALIAS], "SA22-0000-00") == sound


def test_carry_addition_embeds_only_the_new_document_and_chains(tmp_path, monkeypatch):
    """Unchanged documents carry live's bytes with one staging-bound marker each;
    carries chain across builds and --reingest rebuilds everything."""
    from rosetta.ingest.publish import verify_build_catalog, verify_publication_seal

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    assert all("carried_from" not in m for d in (DOC_A, DOC_B) for m in _doc_markers(fake, gen1, d))
    old_points = {d: _doc_points(fake, gen1, d) for d in (DOC_A, DOC_B)}
    gen1_before = [p.model_dump() for p in fake.collections[gen1]]
    parsed = _capture_parses(monkeypatch)

    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == ["doc_c"]
    for doc in (DOC_A, DOC_B):
        assert _doc_points(fake, gen2, doc) == old_points[doc]
        _assert_carried(fake, gen2, doc, gen1)
    assert [m.get("carried_from") for m in _doc_markers(fake, gen2, DOC_C)] == [None]
    # The stored input digest rides every point, carried or new, and never enters a marker.
    assert all(len(p.payload["dense_input_sha256"]) == 64 for p in fake.collections[gen2])
    assert not any("dense_input_sha256" in m for d in (DOC_A, DOC_B, DOC_C) for m in _doc_markers(fake, gen2, d))
    assert [p.model_dump() for p in fake.collections[gen1]] == gen1_before
    assert verify_publication_seal(fake, gen2 + "__completions")
    assert verify_build_catalog(fake, gen2 + "__completions")
    assert len(_catalog_entries(fake, gen2)) == 3

    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2 and parsed == ["doc_c"]

    _build_doc_with_id(corpus, "doc_d", DOC_D)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, gen2) and parsed == ["doc_c", "doc_d"]
    for doc in (DOC_A, DOC_B, DOC_C):
        _assert_carried(fake, gen3, doc, gen2)
    assert verify_publication_seal(fake, gen3 + "__completions")
    assert len(_catalog_entries(fake, gen3)) == 4

    parsed.clear()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    gen4 = fake.aliases[ALIAS]
    assert gen4 != gen3 and sorted(parsed) == ["doc_a", "doc_b", "doc_c", "doc_d"]
    assert all(m.get("carried_from") is None
               for d in (DOC_A, DOC_B, DOC_C, DOC_D) for m in _doc_markers(fake, gen4, d))


def _seal_passes(capsys) -> list[tuple[str, bool]]:
    """Each seal-reading stage the last run logged, and whether its line has the field only
    a pass computed in schema 2 adds."""
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    return [(line["stage"], "text_vectors" in line) for line in lines
            if line.get("action") == "stage" and line["stage"] in ("seal", "seal_verify")]


def test_the_seal_schema_key_chooses_only_the_schema_of_a_new_seal(tmp_path, monkeypatch, capsys):
    """INGEST_SEAL_SCHEMA decides what a new seal is written in and nothing else: the proof of
    what was carried, a steady rerun and every later check compute in the schema of the stored
    seal they read, so a series that turns the key on and off again carries every time and never
    re-embeds an unchanged document."""
    from rosetta.ingest.publish import verify_publication_seal

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gens = [fake.aliases[ALIAS]]
    parsed = _capture_parses(monkeypatch)

    def publish_one_more(stem, doc_id):
        _build_doc_with_id(corpus, stem, doc_id)
        parsed.clear()
        capsys.readouterr()
        assert _run_main(monkeypatch, corpus, progress) == 0
        gens.append(fake.aliases[ALIAS])
        assert gens[-1] not in gens[:-1] and parsed == [stem]
        for doc in {p.payload["doc_id"] for p in fake.collections[gens[-2]]}:
            _assert_carried(fake, gens[-1], doc, gens[-2])
        return _seal(fake, gens[-1])["schema"], _seal_passes(capsys)

    assert _seal(fake, gens[0])["schema"] == 1
    # Key on over a live sealed in schema 1: what was carried is proven in live's schema, the seal is new.
    monkeypatch.setenv("INGEST_SEAL_SCHEMA", "2")
    assert publish_one_more("doc_c", DOC_C) == (2, [("seal", True)])
    assert publish_one_more("doc_d", DOC_D) == (2, [("seal", True)])
    # Key off again over a live sealed in schema 2.
    monkeypatch.delenv("INGEST_SEAL_SCHEMA")
    assert publish_one_more("doc_e", "SA22-0000-04") == (1, [("seal", True)])
    assert publish_one_more("doc_f", "SA22-0000-05") == (1, [("seal", False)])
    # A steady rerun with the key on re-checks the schema 1 seal as schema 1 and rewrites nothing.
    monkeypatch.setenv("INGEST_SEAL_SCHEMA", "2")
    receipts = {g: _points(fake, g + "__completions") for g in gens}
    parsed.clear()
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gens[-1] and parsed == []
    assert _seal_passes(capsys) == [("seal_verify", False)]
    assert {g: _points(fake, g + "__completions") for g in gens} == receipts
    assert [_seal(fake, g)["schema"] for g in gens] == [1, 2, 2, 1, 1]
    assert all(verify_publication_seal(fake, g + "__completions") for g in gens)


def test_a_rerun_after_a_crash_before_the_switch_follows_the_stored_seal(tmp_path, monkeypatch, capsys):
    """A build sealed in schema 2 and then stopped before the alias switch is published by
    the rerun as it was sealed although INGEST_SEAL_SCHEMA is unset by then: the receipt is
    checked in its own schema and not rewritten, and the next publish carries from it."""
    from rosetta.ingest.publish import publish_state_path, verify_publication_seal

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    monkeypatch.setenv("INGEST_SEAL_SCHEMA", "2")
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    fake.fail_swap = "raise"
    with pytest.raises(RuntimeError, match="injected swap failure"):
        _run_main(monkeypatch, corpus, progress)
    fake.fail_swap = None
    staging = json.loads(publish_state_path(progress, ALIAS).read_text())["staging"]
    sealed_controls = _points(fake, staging + "__completions")
    assert fake.aliases[ALIAS] == gen1 and _seal(fake, staging)["schema"] == 2

    monkeypatch.delenv("INGEST_SEAL_SCHEMA")
    parsed = _capture_parses(monkeypatch)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == staging and parsed == []
    assert _seal_passes(capsys) == [("seal_verify", True)]
    assert _points(fake, staging + "__completions") == sealed_controls
    assert verify_publication_seal(fake, staging + "__completions")

    _build_doc_with_id(corpus, "doc_d", DOC_D)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert parsed == ["doc_d"] and _seal(fake, gen3)["schema"] == 1
    for doc in (DOC_A, DOC_B, DOC_C):
        _assert_carried(fake, gen3, doc, staging)


@pytest.mark.parametrize(("seal_schema", "damage"), [(None, "dense"), ("2", "sparse"), (None, "page")])
@pytest.mark.parametrize("where", ["live", "copy", "copy after the documents"])
def test_a_carried_passage_that_live_did_not_seal_is_never_published(
        tmp_path, monkeypatch, capsys, seal_schema, damage, where):
    """A vector or a page number that changed after publication, in live or in the copy, at whatever
    time. What the plan does not see is carried, and the new seal is refused: the same run embeds that
    document, or everything that was carried when live itself no longer has what it sealed, keeps what
    it had embedded and publishes the original passages. A page number the source catalog cannot take
    is seen by the plan: that document is embedded at once, and the proof fails only for live."""
    from rosetta.ingest import run_ingest

    if seal_schema:
        monkeypatch.setenv("INGEST_SEAL_SCHEMA", seal_schema)
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    assert _seal(fake, gen1)["schema"] == int(seal_schema or 1)
    original = _doc_points(fake, gen1, DOC_A)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    if where == "live":
        _spoil(fake.collections[gen1], DOC_A, damage)
    else:
        damaged: list[str] = []

        def once():
            if not damaged:
                damaged.append(_recorded(progress)["staging"])
                _spoil(fake.collections[damaged[0]], DOC_A, damage)

        _then(monkeypatch, run_ingest, "ensure_staging" if where == "copy" else "_run_impl", once)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    err, gen2 = capsys.readouterr().err, fake.aliases[ALIAS]
    planned = damage == "page" and where != "copy after the documents"
    first, second = (["doc_a", "doc_c"], ["doc_b"]) if planned else (["doc_c"], ["doc_a", "doc_b"])
    if where != "live":
        second = [] if planned else ["doc_a"]
    assert (sorted(parsed[:len(first)]), sorted(parsed[len(first):])) == (first, second)
    assert ('"action":"carry","result":"refused","reason":"seal"' in err) is bool(second)
    assert not second or f'"markers":{len(second)}' in err
    assert gen2 != gen1 and _doc_points(fake, gen2, DOC_A) == original
    assert _doc_points(fake, gen2, DOC_B) == _doc_points(fake, gen1, DOC_B)
    embedded = {m["doc_id"] for d in (DOC_A, DOC_B) for m in _doc_markers(fake, gen2, d) if m.get("carried_from") is None}
    assert embedded == ({DOC_A, DOC_B} if where == "live" else {DOC_A})


def test_a_build_whose_live_loses_its_control_record_is_never_published_without_the_proof(tmp_path, monkeypatch):
    """What the build carried can then be compared with nothing: the run ends and nothing is switched."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    _then(monkeypatch, run_ingest, "_run_impl", lambda: fake.collections.update({gen1 + "__completions": []}))
    with pytest.raises(RuntimeError, match="live build controls"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == gen1


def test_a_refused_proof_embeds_again_exactly_the_documents_that_differ(tmp_path, monkeypatch, capsys):
    """After the copy one passage is lost, one is there twice, one has another text and one another
    vector, each in a document of its own. The same run embeds these again, with a record that an earlier
    release refuses, because the others still wait for their proof; then it publishes the original passages."""
    from rosetta.ingest import run_ingest

    stems = {f"doc_{n}": f"SA24-000{n}-00" for n in range(6)}
    fake, corpus, progress = _published(tmp_path, monkeypatch, *stems.items())
    gen1 = fake.aliases[ALIAS]
    original = {doc: _doc_points(fake, gen1, doc) for doc in stems.values()}
    damage = dict(zip(stems, ("missing", "surplus", "text", "dense"), strict=False))
    refused_by_earlier: list[bool] = []

    def spoil():
        if not refused_by_earlier:
            for stem, how in damage.items():
                _spoil(fake.collections[_recorded(progress)["staging"]], stems[stem], how)
        refused_by_earlier.append(not _an_earlier_release_reads(_recorded(progress)))

    _then(monkeypatch, run_ingest, "_run_impl", spoil)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_new", DOC_C)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    err, gen2 = capsys.readouterr().err, fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed[0] == "doc_new" and sorted(parsed[1:]) == sorted(damage)
    assert '"action":"carry","result":"refused","reason":"seal"' in err and f'"markers":{len(damage)}' in err
    assert {doc: _doc_points(fake, gen2, doc) for doc in stems.values()} == original
    for stem in stems.keys() - damage.keys():
        _assert_carried(fake, gen2, stems[stem], gen1)
    assert refused_by_earlier == [True, True]


@pytest.mark.parametrize("both_markers", [False, True])
def test_after_a_refused_proof_nothing_is_carried_again_also_when_the_number_of_points_is_the_same(
        tmp_path, monkeypatch, both_markers):
    """A document went and another of as many points came, so the unfinished build holds as many
    points as live sealed and may carry again; the refused document has no marker left to carry it by.
    A stop between a carried marker and the removal of the one it replaced leaves both: then the run
    is refused twice and stops, and the next one publishes."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    original = _doc_points(fake, gen1, DOC_A)
    (corpus / "doc_b.pdf").unlink()
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    _spoil(fake.collections[gen1], DOC_A, "dense")
    parsed = _capture_parses(monkeypatch)
    if both_markers:
        with monkeypatch.context() as patched:
            patched.setattr(run_ingest, "delete_superseded_completions", lambda *a, **k: None)
            with pytest.raises(RuntimeError, match="are not the ones it sealed; nothing was switched"):
                _run_main(patched, corpus, progress, "--retire-doc", DOC_B)
        assert fake.aliases[ALIAS] == gen1
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_B) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == ["doc_c", "doc_a"]
    assert len(fake.collections[gen2]) == len(fake.collections[gen1])
    assert _doc_points(fake, gen2, DOC_A) == original


def test_whichever_read_of_a_contract_fails_the_run_stops_and_the_same_command_goes_on(tmp_path, monkeypatch):
    """The representation contract of live or of the new generation cannot be read once, at each place
    an ordinary run reads one: read as "there is none", it would open a migration that only
    --reingest continues, or put live's markers in place of the build's own."""
    from rosetta.ingest.representation import manifest_point_id

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    retrieve, reads, fail_at = fake.retrieve, 0, 0

    def failing(collection, ids, **kwargs):
        nonlocal reads
        if list(ids) == [manifest_point_id(collection)]:
            reads += 1
            if reads == fail_at:
                raise ConnectionError("synthetic upstream text")
        return retrieve(collection, ids, **kwargs)

    monkeypatch.setattr(fake, "retrieve", failing)
    parsed = _capture_parses(monkeypatch)
    while True:
        before, reads, fail_at = fake.aliases[ALIAS], 0, fail_at + 1
        new = f"doc_{fail_at:02d}"
        _build_doc_with_id(corpus, new, f"SA23-{fail_at:04d}-00")
        try:
            assert _run_main(monkeypatch, corpus, progress) == 0
            assert reads < fail_at, f"the run went on without the contract it asked for in read {fail_at}"
            break
        except ConnectionError:
            assert fake.aliases[ALIAS] == before
        parsed.clear()
        assert _run_main(monkeypatch, corpus, progress) == 0
        assert fake.aliases[ALIAS] != before and set(parsed) <= {new}
    assert fail_at > 5


def _an_earlier_release_reads(record: dict) -> bool:
    """The rule of the releases that proved the copy before they carried from it: they finish what
    this accepts, and take every carried marker as proven."""
    return record["version"] in (1, 2, 3) and (record["version"] == 3) == (
        "uncopied" in record or "deferred_optimizers" in record)


def test_an_earlier_release_refuses_a_build_until_what_it_carried_is_proven(tmp_path, monkeypatch):
    """The record says so from before the first carried marker, through a stop after the documents,
    one in the rerun and one between the refusal and the end of the carried markers, and is again one
    an earlier release reads once nothing unproven is left."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    original = _doc_points(fake, gen1, DOC_A)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    at_marker: list[bool] = []
    original_write = run_ingest.write_completion

    def recording_write(client, settings, **kwargs):
        if kwargs.get("carried_from"):
            at_marker.append(_an_earlier_release_reads(_recorded(progress)))
        return original_write(client, settings, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(run_ingest, "write_completion", recording_write)
        _then(patched, run_ingest, "ensure_staging",
              lambda: _spoil(fake.collections[_recorded(progress)["staging"]], DOC_A, "dense"))
        _crash_before(patched, run_ingest, "data_seal")
        with pytest.raises(KeyboardInterrupt):
            _run_main(patched, corpus, progress)
    assert at_marker == [False, False] and not _an_earlier_release_reads(_recorded(progress))
    for stop in ("data_seal", "delete_carried_completions"):
        with monkeypatch.context() as patched:
            _crash_before(patched, run_ingest, stop)
            with pytest.raises(KeyboardInterrupt):
                _run_main(patched, corpus, progress)
        assert not _an_earlier_release_reads(_recorded(progress)), stop
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress) == 0
    held = _recorded(progress)
    assert _an_earlier_release_reads(held) and fake.aliases[ALIAS] == gen1
    assert _doc_points(fake, held["staging"], DOC_A) == original


@pytest.mark.parametrize("stop", [None, "verify_staging_distribution", "verify_publication_receipt"])
def test_a_build_whose_carried_documents_are_proven_has_a_record_an_earlier_release_reads(
        tmp_path, monkeypatch, stop):
    """Held before the switch; or stopped at the first check after the proof or right behind the
    receipt, and held by the rerun."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    if stop:
        with monkeypatch.context() as patched:
            _crash_before(patched, run_ingest, stop)
            with pytest.raises(KeyboardInterrupt):
                _run_main(patched, corpus, progress)
        assert _an_earlier_release_reads(_recorded(progress))
    assert _run_main(monkeypatch, corpus, progress) == 0
    held = _recorded(progress)
    assert fake.aliases[ALIAS] == gen1 and _an_earlier_release_reads(held)
    _assert_carried(fake, held["staging"], DOC_A, gen1)


@pytest.mark.parametrize("corpus_size", ["pair", "one"])
@pytest.mark.parametrize("damage", ["text", "missing", "surplus"])
def test_a_copied_document_that_does_not_verify_is_embedded_and_the_others_are_carried(
        tmp_path, monkeypatch, damage, corpus_size):
    """The copy of one document differs from its marker, on both the batched and the per-document
    path: no marker is written for it, it is embedded, and the proof of the others, which reads
    that document from live, still passes."""
    from rosetta.ingest import run_ingest

    published = _published_pair if corpus_size == "pair" else _published_one
    fake, corpus, progress = published(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    original = _doc_points(fake, gen1, DOC_A)
    _then(monkeypatch, run_ingest, "_carry_ancestor",
          lambda: _spoil(fake.collections[_recorded(progress)["staging"]], DOC_A, damage))
    written: list[tuple[str, str | None]] = []
    original_write = run_ingest.write_completion

    def recording_write(client, settings, **kwargs):
        written.append((kwargs["doc_id"], kwargs.get("carried_from")))
        return original_write(client, settings, **kwargs)

    monkeypatch.setattr(run_ingest, "write_completion", recording_write)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert sorted(parsed) == ["doc_a", "doc_c"]
    assert (DOC_A, gen1) not in written
    assert _doc_points(fake, gen2, DOC_A) == original
    if corpus_size == "pair":
        assert (DOC_B, gen1) in written
        _assert_carried(fake, gen2, DOC_B, gen1)


def _carried_world(own: int, theirs: int):
    """Live holds three documents of three points, sealed in schema `theirs`; the new build took the
    first two, gave the first another label, and holds a new version of the third. Returns the store and
    the new build's data seal in schema `own` with the proof of what it took."""
    import uuid

    from rosetta.ingest.seal import Carried, data_seal

    def point(rev, n, text="text", label="everyone"):
        return models.Record(id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{rev}|{n}")), payload={
            "source_rev": rev, "sha256": f"sha-{rev}", "text": f"{text} {n}", "access_label": label},
            vector={"dense": [0.5, n + 0.25], "bm25": models.SparseVector(indices=[n, 7], values=[1.5, 0.75])})

    fake = PublishFake()
    fake.collections = {
        "live": [point(rev, n) for rev in ("one", "two", "three") for n in range(3)],
        "new": [point("one", n, label="team") for n in range(3)] + [point("two", n) for n in range(3)]
        + [point("three-new", n, "new text") for n in range(4)],
    }
    binding = ["build", "alias", "live", "g", "c"]

    def seal(collection, bound, schema, carried=None):
        build_id, alias, physical, gen_fp, corpus_fp = bound
        return data_seal(fake, collection, build_id=build_id, alias=alias, physical=physical, gen_fp=gen_fp,
                         corpus_fp=corpus_fp, page_size=2, schema=schema, carried=carried)

    sealed = {"schema": theirs, "data": seal("live", binding, theirs)}

    def new_seal(revisions=("one", "two"), labels=None):
        held = {"sha-one": "everyone"} if labels is None else labels
        return seal("new", ["next", "alias", "new", "g", "c"], own, Carried(
            "live", binding, sealed, frozenset(revisions), {sha: {"access_label": label} for sha, label in held.items()}))

    return fake, new_seal, seal("new", ["next", "alias", "new", "g", "c"], own)


@pytest.mark.parametrize(("own", "theirs"), [(1, 1), (2, 2), (1, 2), (2, 1)])
def test_a_new_seal_is_made_only_when_everything_carried_is_what_live_sealed(own, theirs):
    """One read of the new build gives its seal, the one it has without the proof, and the proof. Each
    difference between a carried passage and the sealed one refuses it, and so does a passage of live
    that was not carried and is no longer the sealed one, since the proof rests on all of them. The
    refusal names the documents that differ, and none when live is not what it sealed or its copies
    do not agree."""
    from rosetta.ingest.seal import NotProven

    fake, new_seal, plain = _carried_world(own, theirs)
    assert new_seal() == plain

    def edit(collection, rev, **changes):
        points = fake.collections[collection]
        at = next(i for i, p in enumerate(points) if p.payload["source_rev"] == rev)
        payload = {**points[at].payload, **changes.pop("payload", {})}
        points[at] = points[at].model_copy(update={"payload": payload, **changes})

    def one_copy_lacks(point):  # the copy that answers the scan has it, the one that answers the read has not
        fake.retrieve = lambda collection, ids, **wanted: [
            p for p in PublishFake.retrieve(fake, collection, ids, **wanted) if collection != "live" or p.id != point.id]

    first = {collection: list(points) for collection, points in fake.collections.items()}
    one, live_three = fake.collections["new"][0], fake.collections["live"][6]
    faults = {
        "dense vector": ({"one"}, lambda: edit("new", "one", vector={**one.vector, "dense": [0.5, 0.5]})),
        "sparse value": ({"two"}, lambda: edit("new", "two", vector={
            **one.vector, "bm25": models.SparseVector(indices=[0, 7], values=[1.5, 0.5])})),
        "text": ({"two"}, lambda: edit("new", "two", payload={"text": "another"})),
        "a field more": ({"two"}, lambda: edit("new", "two", payload={"note": 1})),
        "a relabelled passage": ({"one"}, lambda: edit("new", "one", payload={"text": "another"})),
        "missing": ({"one"}, lambda: fake.collections["new"].pop(0)),
        "surplus": ({"one"}, lambda: fake.collections["new"].append(
            one.model_copy(update={"id": "00000000-0000-4000-8000-000000000001"}))),
        "an id of a passage not carried": ({"one"}, lambda: fake.collections["new"].append(
            one.model_copy(update={"id": live_three.id}))),
        "in both": ({"one", "two"}, lambda: (edit("new", "one", payload={"note": 1}), fake.collections["new"].pop(3))),
        "live lost a passage": (None, lambda: fake.collections["live"].pop(6)),
        "live changed": (None, lambda: edit("live", "three", payload={"text": "another"})),
        "live changed and the new build": (None, lambda: (
            edit("live", "three", payload={"text": "another"}), edit("new", "two", payload={"text": "another"}))),
        "the copies of live do not agree": (None, lambda: one_copy_lacks(live_three)),
        "nor on what was carried": (None, lambda: (
            one_copy_lacks(fake.collections["live"][0]), edit("new", "two", payload={"text": "another"}))),
    }
    for name, (differ, fault) in faults.items():
        fault()
        with pytest.raises(NotProven) as refused:
            pytest.fail(f"proven with: {name} {new_seal()}")
        assert refused.value.revisions == differ, name
        fake.collections.update({collection: list(points) for collection, points in first.items()})
        vars(fake).pop("retrieve", None)
    for wrong, differ in (({"revisions": ("one", "two", "three-new")}, {"three-new"}), ({"labels": {}}, {"one"}),
                          ({"labels": {"sha-one": None}}, {"one"}), ({"labels": {"sha-one": "team"}}, {"one"})):
        with pytest.raises(NotProven) as refused:
            pytest.fail(f"proven with {wrong} {new_seal(**wrong)}")
        assert refused.value.revisions == differ, wrong
    edit("live", "two", payload={"text": "another"})  # after the copy: the new build holds what was sealed
    assert new_seal() == plain


def test_only_a_marker_written_for_this_build_makes_a_document_carried(tmp_path, monkeypatch):
    """A copied control collection also holds live's own markers, some of them carried by the build
    that made live: a document this build embedded itself is not proven against live."""
    from rosetta.config import Settings
    from rosetta.ingest import run_ingest
    from rosetta.ingest.access_labels import AccessLabels

    fake, _corpus, _progress = _published_pair(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]

    def carried(*markers):
        fake.collections["staging__completions"] = [
            SimpleNamespace(id=marker["doc_id"], payload=marker) for marker in markers]
        return run_ingest._carried(fake, live, Settings(qdrant_collection="staging"), AccessLabels())

    own = _marker("staging", "own", "s1", "rev-own", 1)
    earlier = {**_marker("staging", "earlier", "s2", "rev-earlier", 1, target=live), "carried_from": "older"}
    here = {**_marker("staging", "here", "s3", "rev-here", 1), "carried_from": live}
    assert carried(own, earlier) is None
    found = carried(own, earlier, here)
    assert (found.live, found.revisions, found.replaced) == (live, {"rev-here"}, {})
    assert found.seal == _seal(fake, live)


@pytest.mark.parametrize("damage", ["missing", "surplus"])
def test_a_live_with_another_number_of_points_than_it_sealed_carries_nothing(tmp_path, monkeypatch, capsys, damage):
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    original = _doc_points(fake, gen1, DOC_A)
    _spoil(fake.collections[gen1], DOC_A, damage)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]
    assert _doc_points(fake, fake.aliases[ALIAS], DOC_A) == original


@pytest.mark.parametrize("field, value", [
    ("sha256", "f" * 64),
    ("rules_v", "0" * 16),
    ("generation_id", "stale-generation"),
    ("manifest_digest", "stale-contract"),
    ("embed_model", "another-model"),
    ("dense_dim", 7),
    ("target_collection", "mainframe_manuals__genTHIRD"),
])
def test_carry_refuses_an_ancestor_marker_that_differs_in_any_identity_field(
        tmp_path, monkeypatch, field, value):
    """Live's marker for one document is
    edited in a single field (a third-collection target included);
    that document re-embeds, the untouched one is carried."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    marker = next(p for p in fake.collections[gen1 + "__completions"]
                  if (p.payload or {}).get("doc_id") == DOC_A)
    marker.payload[field] = value
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert sorted(parsed) == ["doc_a", "doc_c"]
    _assert_carried(fake, gen2, DOC_B, gen1)


def test_carry_refuses_under_changed_source_labels(tmp_path, monkeypatch):
    _fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress, "--product", "OtherProduct") == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]


def test_carry_refuses_when_the_inventory_binding_differs(tmp_path, monkeypatch):
    """The inventory line's generation binding is an
    independent witness. A mismatch with the ancestor marker re-embeds."""
    from rosetta.ingest.inventory import append_record, load_inventory

    _fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    record = next(r for r in load_inventory(progress).values() if r.doc_id == DOC_A)
    append_record(progress, record.model_copy(update={"content_digest": "0" * 64}))
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ["doc_a", "doc_c"]


@pytest.mark.parametrize("resume", [False, True])
def test_record_only_drift_re_embeds_instead_of_carrying(tmp_path, monkeypatch, resume):
    """A query prefix change carries nothing (strict manifest digest), even on a resume
    where the staging contract already reads current."""
    from rosetta.ingest import run_ingest

    _fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    monkeypatch.setenv("DENSE_QUERY_PREFIX", "Another synthetic prefix: ")
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    if resume:
        original_execute = run_ingest._execute

        def crash(*args, **kwargs):
            raise RuntimeError("synthetic crash after the build opened")

        monkeypatch.setattr(run_ingest, "_execute", crash)
        with pytest.raises(RuntimeError, match="synthetic crash"):
            _run_main(monkeypatch, corpus, progress)
        monkeypatch.setattr(run_ingest, "_execute", original_execute)
        assert parsed == []
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]


def test_forced_attempt_keeps_its_build_forced_on_an_unforced_retry(tmp_path, monkeypatch):
    """A build whose attempt ran --reingest and was
    interrupted before any document ran is still forced when retried without
    the flag, so nothing is carried."""
    import json

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    _fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    original_execute = run_ingest._execute

    def crash(*args, **kwargs):
        raise RuntimeError("synthetic crash before any document")

    monkeypatch.setattr(run_ingest, "_execute", crash)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    assert json.loads(publish_state_path(progress, ALIAS).read_text())["forced"] is True
    monkeypatch.setattr(run_ingest, "_execute", original_execute)
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]


def test_forced_retry_after_a_carry_re_embeds_the_carried_documents(tmp_path, monkeypatch):
    """A forced checkpoint resume never accepts a carried marker: an
    unforced attempt that carried and then failed, retried with --reingest,
    re-embeds the carried documents too."""
    import json

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    original_upsert = run_ingest._upsert_one

    def failing_upsert(doc, *args, **kwargs):
        if doc.doc_id == DOC_C:
            raise RuntimeError("synthetic connection interruption")
        return original_upsert(doc, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_upsert_one", failing_upsert)
    assert _run_main(monkeypatch, corpus, progress) == 1
    staging = json.loads(publish_state_path(progress, ALIAS).read_text())["staging"]
    _assert_carried(fake, staging, DOC_A, gen1)
    monkeypatch.setattr(run_ingest, "_upsert_one", original_upsert)
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]
    assert fake.aliases[ALIAS] == staging


def test_crash_between_carry_write_and_cleanup_converges(tmp_path, monkeypatch):
    """A crash after a carried marker is written but before the ancestor's is removed
    converges: the rerun publishes and the next addition removes it."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    original_cleanup = run_ingest.delete_superseded_completions

    def crash(*args, **kwargs):
        raise RuntimeError("synthetic crash before cleanup")

    monkeypatch.setattr(run_ingest, "delete_superseded_completions", crash)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    with pytest.raises(RuntimeError, match="synthetic crash before cleanup"):
        _run_main(monkeypatch, corpus, progress)
    monkeypatch.setattr(run_ingest, "delete_superseded_completions", original_cleanup)
    assert parsed == [] and fake.aliases[ALIAS] == gen1
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == ["doc_c"]
    leftovers = [m for d in (DOC_A, DOC_B) for m in _doc_markers(fake, gen2, d)
                 if m["target_collection"] == gen1]
    assert len(leftovers) == 1
    assert len(_catalog_entries(fake, gen2)) == 3
    _build_doc_with_id(corpus, "doc_d", DOC_D)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert parsed == ["doc_c", "doc_d"]
    for doc in (DOC_A, DOC_B, DOC_C):
        _assert_carried(fake, gen3, doc, gen2)


def _staging_data(fake: PublishFake, name: str) -> bool:
    return name.startswith(ALIAS + "__gen") and not name.endswith("__completions") and name not in fake.aliases.values()


def _work_files_outside(root: Path, skip: str) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and skip not in p.relative_to(root).parts}


def _published_content(fake: PublishFake) -> dict:
    """The serving generation's stored content: every data and control point (id, payload,
    vectors) without the receipt (it binds a fresh build id each run) and without a marker's
    finish time, the data's content seal under one fixed binding, and whether the stored
    publication seal verifies."""
    from rosetta.ingest.publish import publication_metadata_point_id, verify_publication_seal
    from rosetta.ingest.seal import data_seal

    live = fake.aliases[ALIAS]
    receipt = publication_metadata_point_id(live + "__completions")

    def stored(point) -> dict:
        dumped = point.model_dump()
        dumped["payload"] = {k: v for k, v in (dumped["payload"] or {}).items() if k != "finished_at"}
        return dumped

    content: dict = {
        role: sorted((stored(p) for p in fake.collections[name] if str(p.id) != receipt),
                     key=lambda d: str(d["id"]))
        for role, name in (("data", live), ("control", live + "__completions"))
    }
    content["data_seal"] = data_seal(fake, live, build_id="fixed", alias=ALIAS, physical="fixed",
                                     gen_fp="fixed", corpus_fp="fixed")
    content["seal_verifies"] = verify_publication_seal(fake, live + "__completions")
    return content


def _run_on_a_copy(tmp_path, monkeypatch, fake: PublishFake, corpus: Path, progress: Path, *extra: str,
                   env: dict[str, str] | None = None) -> dict:
    """One run from the current store and work files, made on copies (the work files are put
    back as they were afterwards). Returns its exit or error, the documents it parsed, the
    collections it left and what the alias then serves."""
    import copy

    from rosetta.ingest import run_ingest

    files = _work_files_outside(tmp_path, corpus.name)
    twin = copy.deepcopy(fake)
    parsed = _capture_parses(monkeypatch)
    with monkeypatch.context() as patched:
        patched.setattr(run_ingest, "_get_qdrant", lambda settings: twin)
        for key, value in (env or {}).items():
            patched.setenv(key, value)
        try:
            outcome: object = _run_main(monkeypatch, corpus, progress, *extra)
        except Exception as exc:  # noqa: BLE001 - the outcome under comparison
            outcome = (type(exc).__name__, str(exc))
    for path in _work_files_outside(tmp_path, corpus.name):
        if path not in files:
            path.unlink()
    for path, data in files.items():
        path.write_bytes(data)
    return {
        "outcome": outcome, "parsed": sorted(parsed), "collections": sorted(twin.collections),
        "content": _published_content(twin) if ALIAS in twin.aliases else None,
        "alias_moves": len(twin.alias_calls),
    }


def _uninterrupted_run(tmp_path, monkeypatch, fake: PublishFake, corpus: Path, progress: Path) -> dict:
    """What one uninterrupted run publishes from the current store and work files."""
    result = _run_on_a_copy(tmp_path, monkeypatch, fake, corpus, progress)
    assert result["outcome"] == 0
    return result


def _crash_in_copy(patched, fake: PublishFake, *, kind: str, keep: str = "half") -> None:
    """The process dies inside the staging copy: the first upsert into a staging collection of
    `kind` ("data" or "control") stores the first half of its batch (`keep="half"`, as a request
    cut off part way can leave it) or nothing (`keep="none"`), then the run ends without any
    cleanup (KeyboardInterrupt passes every `except Exception`)."""
    real = fake.upsert

    def upsert(collection, *, points, wait=True):
        name = fake._physical(collection)
        is_control = name.endswith("__completions")
        if _staging_data(fake, name.removesuffix("__completions")) and is_control == (kind == "control"):
            if keep == "half" and len(points) > 1:
                real(collection, points=list(points)[: len(points) // 2], wait=wait)
                raise KeyboardInterrupt
            if keep == "none":
                raise KeyboardInterrupt
        return real(collection, points=points, wait=wait)

    patched.setattr(fake, "upsert", upsert)


def _crash_before(patched, owner, name: str, when=lambda *a, **k: True) -> None:
    real = getattr(owner, name)

    def crashed(*args, **kwargs):
        if when(*args, **kwargs):
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    patched.setattr(owner, name, crashed)


def _single_shard_policy(monkeypatch, fake: PublishFake) -> None:
    """The explicit one-node 1/1/1 policy: the copy pipelines wait=False upserts. The double
    has no cluster view, so the placement gate (its own tests above) passes here."""
    from rosetta.ingest import run_ingest

    monkeypatch.setattr(run_ingest, "verify_staging_placement", lambda *a, **k: [])
    for key in _POLICY_KEYS:
        monkeypatch.setenv(key, "1")
    real = fake.get_collection

    def get_collection(name):
        info = real(name)
        info.config.params.write_consistency_factor = 1
        return info

    monkeypatch.setattr(fake, "get_collection", get_collection)


def _two_copy_streams(monkeypatch, fake: PublishFake) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from rosetta.ingest import page_workers, run_ingest

    # One thread: the fake store is not thread-safe; production workers are processes.
    monkeypatch.setattr(page_workers, "_new_pool", lambda workers: ThreadPoolExecutor(1))
    # Whichever store the run talks to (the reference run uses a copy).
    monkeypatch.setattr(page_workers, "worker_client", lambda: run_ingest._get_qdrant(None))
    monkeypatch.setenv("INGEST_COPY_STREAMS", "2")


def _inject_copy_crash(patched, fake: PublishFake, point: str) -> None:
    from rosetta.ingest import run_ingest

    if point == "staging_created":
        _crash_in_copy(patched, fake, kind="data", keep="none")
    elif point in ("mid_data", "mid_data_single_shard", "mid_data_two_streams", "twice"):
        _crash_in_copy(patched, fake, kind="data")
    elif point == "before_control":
        _crash_before(patched, fake, "create_collection", lambda name, **k: name.endswith("__completions"))
    elif point == "mid_control":
        _crash_in_copy(patched, fake, kind="control")
    else:
        assert point == "before_carry_decision"
        _crash_before(patched, run_ingest, "_carry_ancestor")


@pytest.mark.parametrize("point", [
    "staging_created", "mid_data", "mid_data_single_shard", "mid_data_two_streams",
    "before_control", "mid_control", "before_carry_decision", "twice",
])
def test_a_rerun_after_a_crash_inside_the_staging_copy_carries_and_publishes_what_an_uninterrupted_run_does(
        tmp_path, monkeypatch, point):
    """The copy of live into a new generation dies at one point (the staging created and
    empty; part way through the data on each copy branch; between the data and the control
    copy; part way through the control copy; after both, before the carry decision; or part
    way through the data and then again inside the rerun's own completion). The next ordinary
    run, with the publish state file left in place, completes the copy, carries every unchanged
    document, embeds only the new one and publishes the uninterrupted run's content with one
    alias move; the run after it is ordinary too."""
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    if point == "mid_data_single_shard":
        _single_shard_policy(monkeypatch, fake)
    elif point == "mid_data_two_streams":
        _two_copy_streams(monkeypatch, fake)
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    reference = _uninterrupted_run(tmp_path, monkeypatch, fake, corpus, progress)
    assert reference["parsed"] == ["doc_c"]

    parsed = _capture_parses(monkeypatch)
    alias_moves = len(fake.alias_calls)
    for _attempt in range(2 if point == "twice" else 1):
        with monkeypatch.context() as patched:
            _inject_copy_crash(patched, fake, point)
            with pytest.raises(KeyboardInterrupt):
                _run_main(monkeypatch, corpus, progress)
        assert fake.aliases[ALIAS] == gen1 and publish_state_path(progress, ALIAS).exists()
    staging = next(n for n in fake.collections if _staging_data(fake, n))
    if point.startswith("mid_data") or point == "twice":
        assert 0 < len(fake.collections[staging]) < len(fake.collections[gen1]), "the copy stopped part way"

    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 == staging and parsed == ["doc_c"]
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, gen2, doc, gen1)
    assert _published_content(fake) == reference["content"]
    assert len(fake.alias_calls) - alias_moves == reference["alias_moves"] - alias_moves == 1

    _build_doc_with_id(corpus, "doc_d", DOC_D)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 != gen2 and parsed == ["doc_c", "doc_d"]
    for doc in (DOC_A, DOC_B, DOC_C):
        _assert_carried(fake, gen3, doc, gen2)


@pytest.mark.parametrize("point", ["mid_data", "mid_data_two_streams", "finish_fails"])
def test_finishing_an_interrupted_copy_is_timed_in_the_copy_stage(tmp_path, monkeypatch, capsys, point):
    """The rerun's completion of an interrupted copy runs inside the copy stage: after the
    stage's start line, before its end line, and its reads, writes, readback and points are
    on that line like any copy's; its own interrupted_copy line is unchanged. When finishing
    fails, the copy stage ends the ordinary way (its line with its seconds, marked failed, at
    WARNING) and the run fails with the fixed message, its summary naming the copy stage."""
    from rosetta.ingest.publish import INTERRUPTED_COPY_FAILED

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    if point == "mid_data_two_streams":
        _two_copy_streams(monkeypatch, fake)
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    with monkeypatch.context() as patched:
        _inject_copy_crash(patched, fake, "mid_data" if point == "finish_fails" else point)
        with pytest.raises(KeyboardInterrupt):
            _run_main(monkeypatch, corpus, progress)
    staging = next(n for n in fake.collections if _staging_data(fake, n))
    capsys.readouterr()
    if point == "finish_fails":
        with monkeypatch.context() as patched:
            _fail_while_finishing(patched, fake, "store_write")
            with pytest.raises(RuntimeError) as failed:
                _run_main(monkeypatch, corpus, progress)
        assert str(failed.value) == INTERRUPTED_COPY_FAILED
    else:
        assert _run_main(monkeypatch, corpus, progress) == 0
    records = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    at = {key: i for i, r in enumerate(records)
          for key in [{"stage_start": f"start:{r.get('stage')}", "stage": f"end:{r.get('stage')}",
                       "interrupted_copy": "finish"}.get(r.get("action"))] if key}
    assert at["start:copy"] < at["finish"] < at["end:copy"]
    finish, copy = records[at["finish"]], records[at["end:copy"]]
    result = "failed" if point == "finish_fails" else "finished"
    assert {k: v for k, v in finish.items() if k not in ("ts", "level", "logger", "reason")} == {
        "action": "interrupted_copy", "staging": staging, "live": gen1, "result": result}
    assert copy["seconds"] >= 0 and copy["collection"] == staging
    if point == "finish_fails":
        assert finish["reason"] == "error:ConnectionError"
        assert copy["failed"] is True and copy["level"] == "WARNING" and "mode" not in copy
        [summary] = [r for r in records if r.get("action") == "stages"]
        assert summary["result"] == "failed" and summary["failed_stage"] == "copy"
        assert summary["stages"][-1] == {"stage": "copy", "seconds": copy["seconds"], "failed": True}
        later = [r for r in records[at["end:copy"] + 1:] if r.get("action") in ("stage", "stage_start")]
        assert later == [] and fake.aliases[ALIAS] == gen1
        return
    assert "reason" not in finish and "failed" not in copy
    assert copy["mode"] == "repaired" and copy["points"] == len(fake.collections[gen1])
    assert copy["read_requests"] >= 1 and copy["write_requests"] >= 1
    assert copy["read_seconds"] >= 0 and copy["write_seconds"] >= 0 and copy["readback_seconds"] >= 0


def _interrupted_copy_lines(capsys) -> list[dict]:
    return [record for record in (json.loads(line) for line in capsys.readouterr().err.splitlines()
                                  if line.startswith("{")) if record.get("action") == "interrupted_copy"]


def _fail_doc_b_upsert(patched) -> None:
    """DOC_B's points fail to store; DOC_A's are already embedded into the staging."""
    from rosetta.ingest import run_ingest

    real = run_ingest._upsert_one

    def failing(doc, *args, **kwargs):
        if doc.doc_id == DOC_B:
            raise RuntimeError("synthetic connection interruption")
        return real(doc, *args, **kwargs)

    patched.setattr(run_ingest, "_upsert_one", failing)


@pytest.mark.parametrize(("case", "rerun"), [
    ("key_off", ()),
    ("foreign_point", ()),
    ("ingest_write", ()),
    ("forced_mid_copy", ()),
    ("forced_mid_copy", ("--reingest",)),
    ("forced_embedded", ()),
    ("forced_embedded", ("--reingest",)),
    ("first_embedded", ()),
    ("first_embedded", ("--reingest",)),
])
def test_an_interrupted_copy_the_rerun_cannot_prove_is_left_and_the_run_goes_on_as_before(
        tmp_path, monkeypatch, capsys, case, rerun):
    """Wherever the rerun cannot show the staging is an unfinished copy of live by an unforced
    build (the key off; a point live does not hold; a record of a build write in its control;
    a forced build, before or after it embedded; a first publication
    with no live), staging is not completed and the rerun's outcome (exit or error, documents
    parsed, collections, published content) equals the run with INGEST_FINISH_INTERRUPTED_COPY
    off: no new error, no embedded work rewritten."""
    monkeypatch.setenv("INGEST_UPSERT_STREAMS", "1")
    monkeypatch.setenv("INGEST_SCAN_PAGE_SIZE", "100")
    if case == "first_embedded":
        fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
        _two_doc_corpus(corpus)
    else:
        fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
        _build_doc_with_id(corpus, "doc_c", DOC_C)
    first = ("--reingest",) if case.startswith("forced") else ()
    with monkeypatch.context() as patched:
        if case.endswith("_embedded"):
            _fail_doc_b_upsert(patched)
            assert _run_main(monkeypatch, corpus, progress, *first) == 1
        else:
            _crash_in_copy(patched, fake, kind="data")
            with pytest.raises(KeyboardInterrupt):
                _run_main(monkeypatch, corpus, progress, *first)
    staging = next(n for n in fake.collections if _staging_data(fake, n))
    if case == "foreign_point":
        fake.collections[staging].append(
            fake.collections[staging][0].model_copy(update={"id": "00000000-0000-4000-8000-00000000f0f0"}))
    elif case == "ingest_write":
        fake.collections[staging + "__completions"] = [models.PointStruct(  # it stands on the second page
            id=f"00000000-0000-4000-8000-0000000{n:05}", vector={"dense": [0.0] * fake.dim},
            payload={"doc_id": DOC_A, "target_collection": target}) for n, target in enumerate(["live"] * 100 + [staging])]
    before_rerun = {name: [p.model_dump() for p in points] for name, points in fake.collections.items()}

    as_before = _run_on_a_copy(tmp_path, monkeypatch, fake, corpus, progress, *rerun,
                               env={"INGEST_FINISH_INTERRUPTED_COPY": "false"})
    assert {name: [p.model_dump() for p in points] for name, points in fake.collections.items()} == before_rerun
    capsys.readouterr()
    on = _run_on_a_copy(tmp_path, monkeypatch, fake, corpus, progress, *rerun,
                        env={"INGEST_FINISH_INTERRUPTED_COPY": "true"} if case != "key_off" else
                        {"INGEST_FINISH_INTERRUPTED_COPY": "false"})
    lines = _interrupted_copy_lines(capsys)
    assert on == as_before
    if case == "key_off":
        assert as_before["outcome"] == 0 and as_before["parsed"] == ["doc_a", "doc_b", "doc_c"]
    expected_reason = {"foreign_point": "foreign_points", "ingest_write": "ingest_write"}.get(case)
    if expected_reason is None:
        assert lines == []
    else:
        assert [(line["result"], line["reason"]) for line in lines] == [("kept", expected_reason)]



def _fail_while_finishing(patched, fake: PublishFake, where: str) -> None:
    """The rerun's own finishing step meets an error: while it reads the leftover's point ids,
    in a store write part way through the data it finishes (half the batch stored), or as a
    lost copy worker."""
    from rosetta.ingest import qdrant_io
    from rosetta.ingest.page_workers import PageWorkerLost

    if where == "reading":
        def unreadable(*args, **kwargs):
            raise ConnectionError("synthetic upstream text")
        patched.setattr(qdrant_io, "_point_ids", unreadable)
    elif where == "store_write":
        real = fake.upsert

        def upsert(collection, *, points, wait=True):
            if _staging_data(fake, fake._physical(collection)):
                real(collection, points=list(points)[: max(1, len(points) // 2)], wait=wait)
                raise ConnectionError("synthetic upstream text")
            return real(collection, points=points, wait=wait)

        patched.setattr(fake, "upsert", upsert)
    else:
        assert where == "lost_copy_worker"

        def lost(*args, **kwargs):
            raise PageWorkerLost("synthetic upstream text")
        patched.setattr(qdrant_io, "finish_copy", lost)


@pytest.mark.parametrize("where", ["reading", "store_write", "lost_copy_worker"])
def test_an_error_while_finishing_an_interrupted_copy_fails_the_run_and_the_next_rerun_finishes_it(
        tmp_path, monkeypatch, capsys, where):
    """An error while the rerun establishes what the leftover is or finishes the copy fails the
    run with one fixed message (no upstream text), logs result "failed" with the error's type,
    deletes nothing and leaves the alias and the publish state file in place; the next ordinary
    rerun finishes the copy, carries every unchanged document and publishes what an
    uninterrupted run does."""
    from rosetta.ingest.publish import INTERRUPTED_COPY_FAILED, publish_state_path

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    reference = _uninterrupted_run(tmp_path, monkeypatch, fake, corpus, progress)
    with monkeypatch.context() as patched:
        _crash_in_copy(patched, fake, kind="data")
        with pytest.raises(KeyboardInterrupt):
            _run_main(monkeypatch, corpus, progress)
    staging = next(n for n in fake.collections if _staging_data(fake, n))
    left = {name: {str(p.id) for p in points} for name, points in fake.collections.items()}

    parsed = _capture_parses(monkeypatch)
    capsys.readouterr()
    with monkeypatch.context() as patched:
        _fail_while_finishing(patched, fake, where)
        with pytest.raises(RuntimeError) as failed:
            _run_main(monkeypatch, corpus, progress)
    assert str(failed.value) == INTERRUPTED_COPY_FAILED and failed.value.__cause__ is None
    assert "synthetic" not in INTERRUPTED_COPY_FAILED
    reason = {"reading": "ConnectionError", "store_write": "ConnectionError",
              "lost_copy_worker": "PageWorkerLost"}[where]
    assert [(line["result"], line["reason"]) for line in _interrupted_copy_lines(capsys)] == [
        ("failed", "error:" + reason)]
    assert parsed == [] and fake.aliases[ALIAS] == gen1 and publish_state_path(progress, ALIAS).exists()
    now = {name: {str(p.id) for p in points} for name, points in fake.collections.items()}
    assert set(now) == set(left) and all(left[name] <= now[name] for name in left), "nothing deleted"

    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == staging and parsed == ["doc_c"]
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, staging, doc, gen1)
    assert _published_content(fake) == reference["content"]
    assert [line["result"] for line in _interrupted_copy_lines(capsys)] == ["finished"]


@pytest.mark.parametrize("case", ["alias_moved", "manual_cleanup"])
def test_after_an_interrupted_copy_a_moved_alias_still_refuses_and_the_manual_cleanup_still_carries(
        tmp_path, monkeypatch, case):
    """A hand re-point of the serving alias between the crash and the rerun is refused before
    any write, as before (the recorded build's predecessor no longer serves). Deleting the
    unfinished generation, its control collection and the publish state file, the manual steps
    of earlier releases, still lets the next run copy afresh and carry."""
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_d", DOC_D)
    with monkeypatch.context() as patched:
        _crash_in_copy(patched, fake, kind="data")
        with pytest.raises(KeyboardInterrupt):
            _run_main(monkeypatch, corpus, progress)
    staging = next(n for n in fake.collections if _staging_data(fake, n))
    parsed = _capture_parses(monkeypatch)
    if case == "alias_moved":
        fake.aliases[ALIAS] = gen1
        stored = {name: [p.model_dump() for p in points] for name, points in fake.collections.items()}
        with pytest.raises(RuntimeError, match="live target no longer matches the recorded build predecessor"):
            _run_main(monkeypatch, corpus, progress)
        assert parsed == [] and fake.aliases[ALIAS] == gen1
        assert {name: [p.model_dump() for p in points] for name, points in fake.collections.items()} == stored
        return
    for name in (staging, staging + "__completions"):
        fake.collections.pop(name, None)
    publish_state_path(progress, ALIAS).unlink()
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, gen2) and parsed == ["doc_d"]
    for doc in (DOC_A, DOC_B, DOC_C):
        _assert_carried(fake, gen3, doc, gen2)


# ------------------------------------------------ server-side staging copy (INGEST_COPY_SERVER_SIDE)
_WRITER_KEY = "writer-key-never-logged"


def _refusal(status, text):
    """An error answer as the client raises it."""
    import httpx
    from qdrant_client.http.exceptions import UnexpectedResponse

    return UnexpectedResponse(status, "refused", json.dumps({"status": {"error": text}}).encode(), httpx.Headers())


class _CopyPeer(_PlacementFake):
    """One of the three peers of a _CopyCluster: its own cluster view, its own reads, its recover."""

    def __init__(self, cluster, index):
        super().__init__(peer_id=cluster.ids[index], members=cluster.ids)
        self.cluster, self.index = cluster, index

    def collection_cluster_info(self, name):
        c = self.cluster
        return models.CollectionClusterInfo(
            peer_id=c.ids[self.index], shard_count=c.SHARDS,
            local_shards=[
                models.LocalShardInfo(shard_id=n, points_count=len(c.replica(self.index, name, n)),
                                      state=models.ReplicaState.ACTIVE)
                for n in range(c.SHARDS) if (self.index, name, n) not in c.missing],
            remote_shards=[models.RemoteShardInfo(shard_id=n, peer_id=other, state=models.ReplicaState.ACTIVE)
                           for other in c.ids if other != c.ids[self.index] for n in range(c.SHARDS)],
            shard_transfers=[])

    def scroll(self, collection, *, limit=10, offset=None, **_):
        c = self.cluster
        ids = [i for n in range(c.SHARDS) for i in (
            [str(p.id) for p in c.stored(collection, n)] if (self.index, collection, n) in c.read_elsewhere
            else c.replica(self.index, collection, n))]
        start = int(offset or 0)
        return [SimpleNamespace(id=i) for i in ids[start:start + limit]], (
            str(start + limit) if start + limit < len(ids) else None)

    def recover_shard_snapshot(self, collection_name, shard_id, location, *, api_key=None, checksum=None,
                               priority=None, wait=True):
        if checksum is not None:
            return self.cluster.ask(self.index, collection_name, shard_id, location, api_key, checksum)
        return self.cluster.recover(self.index, collection_name, shard_id, location, api_key, priority, wait)


class _CopyCluster:
    """Three peers in front of a PublishFake (the entry URL's store). A peer's replica of a shard
    is what the store holds for it, except in a collection no alias serves (a staging): there a
    peer holds only what it recovered, so a replica can be Active and empty while the entry store
    reads whole. `other_text` is the text one peer's replica of live holds for a point instead of the
    store's, and what a peer recovers is what the peer in the address holds (`texts`, and the
    entry store). `fault(peer, shard)` decides one recover call: None, "kill" (the Job dies in the
    call), "error" (unanswered), "empty" (answered, the replica empty, and a read through that
    peer served by another replica) or "other_ids" (answered, as many points, one under another id).
    `answer(peer)` decides how a peer answers a recover with a checksum: by default it has fetched the
    stream and refuses it, as the pinned server does."""

    SHARDS = 4

    def __init__(self, fake, state_path):
        self.fake, self.state_path = fake, state_path
        self.ids = (101, 202, 303)
        self.endpoints = [f"http://peer{i}:6333" for i in range(3)]
        self.peers = [_CopyPeer(self, i) for i in range(3)]
        self.recovered: dict[tuple, list[str]] = {}
        self.missing: set[tuple] = set()  # (peer, collection, shard) with no local replica
        self.lost: set[tuple[int, str]] = set()  # (peer, point id) its replica of live does not hold
        self.read_elsewhere: set[tuple] = set()  # (peer, collection, shard) read from another replica
        self.reshape_staging = False  # a staging the create calls made differently from live
        self.calls: list[tuple] = []
        self.at_control_create: list[tuple] = []  # (mark, data upserts so far) per staging control create
        self.fault = lambda peer, shard: None
        self.other_text: dict[tuple[int, str], str] = {}  # (peer, point id) -> text
        self.texts: dict[tuple, dict[str, str]] = {}  # (peer, collection, shard) -> text by point id
        self.asked: list[tuple] = []
        self.answer = lambda peer: _refusal(400, "Snapshot checksum mismatch: expected 0, got 1")
        self.lock = threading.Lock()

    def shard_of(self, point_id) -> int:
        return int(str(point_id)[-2:], 16) % self.SHARDS

    def stored(self, collection, shard):
        return [p for p in self.fake.collections[collection] if self.shard_of(p.id) == shard]

    def replica(self, peer, collection, shard) -> list[str]:
        if collection in self.fake.aliases.values():
            return [str(p.id) for p in self.stored(collection, shard) if (peer, str(p.id)) not in self.lost]
        if collection not in self.fake.collections:
            raise LookupError(collection)  # as the server refuses a collection it does not hold
        return self.recovered.get((peer, collection, shard), [])

    def mark(self):
        return json.loads(self.state_path.read_text()).get("server_copy") if self.state_path.exists() else None

    def recover(self, peer, collection, shard, location, api_key, priority, wait):
        import copy

        with self.lock:
            self.calls.append((self.endpoints[peer], collection, shard, location, api_key,
                               getattr(priority, "value", priority), wait, self.mark()))
            fault = self.fault(peer, shard)
            if fault == "kill":
                raise KeyboardInterrupt
            if fault == "error":
                raise ConnectionError("synthetic upstream text")
            origin, path = location.split("/collections/")
            source = [copy.deepcopy(p) for p in self.stored(path.split("/")[0], shard)]
            for point in source:
                held = self.other_text.get((self.endpoints.index(origin), str(point.id)))
                if held is not None:
                    point.payload["text"] = held
            self.texts[(peer, collection, shard)] = {str(p.id): p.payload["text"] for p in source}
            ids = [str(p.id) for p in source]
            assert ids, "every shard of the fixture holds points"
            self.recovered[(peer, collection, shard)] = {
                None: ids, "empty": [], "other_ids": ["00000000-0000-0000-0000-00000000dead", *ids[1:]]}[fault]
            (self.read_elsewhere.add if fault == "empty" else self.read_elsewhere.discard)((peer, collection, shard))
            if fault is None:
                self.fake.collections[collection] = [
                    p for p in self.fake.collections[collection] if self.shard_of(p.id) != shard
                ] + source
            return True

    def ask(self, peer, collection, shard, location, api_key, checksum):
        self.asked.append((self.endpoints[peer], collection, shard, location, api_key, self.mark()))
        assert len(checksum) == 64 and set(checksum) <= set("0123456789abcdef"), "the server refuses any other form unread"
        assert not self.fake.collections[collection], "only a staging that holds nothing yet may be asked"
        answer = self.answer(peer)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def pairs(self) -> list[tuple]:
        return [(call[0], call[2]) for call in self.calls]

    def every_pair(self) -> list[tuple]:
        return [(endpoint, shard) for endpoint in self.endpoints for shard in range(self.SHARDS)]


def _copy_cluster(monkeypatch, fake: PublishFake, progress: Path) -> _CopyCluster:
    """The key on, the writer key set, and the three peers in place of the per-endpoint clients."""
    from contextlib import contextmanager

    from rosetta.ingest import server_copy
    from rosetta.ingest.publish import publish_state_path

    cluster = _CopyCluster(fake, publish_state_path(progress, ALIAS))

    @contextmanager
    def peer_clients(settings):
        yield [server_copy.Peer(endpoint, peer, peer)
               for endpoint, peer in zip(cluster.endpoints, cluster.peers, strict=False)]

    get_collection, create_collection = fake.get_collection, fake.create_collection

    def described(name):
        info = get_collection(name)
        info.payload_schema = {}
        if cluster.reshape_staging and name not in fake.aliases.values():
            info.config.params.shard_number = 7
        return info

    def created(name, **kwargs):
        if name.endswith("__completions"):
            data = name.removesuffix("__completions")
            cluster.at_control_create.append((cluster.mark(), [c for c in fake.upsert_calls if c[0] == data]))
        return create_collection(name, **kwargs)

    monkeypatch.setattr(server_copy, "peer_clients", peer_clients)
    monkeypatch.setattr(server_copy, "ROUND_PAUSE_S", 0.0)
    monkeypatch.setattr(fake, "get_collection", described)
    monkeypatch.setattr(fake, "create_collection", created)
    monkeypatch.setenv("QDRANT_API_KEY", _WRITER_KEY)
    monkeypatch.setenv("INGEST_COPY_SERVER_SIDE", "true")
    return cluster


def _copy_world(tmp_path, monkeypatch):
    """A published pair, one new document, what a key-off run publishes from there, and the cluster."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    reference = _uninterrupted_run(tmp_path, monkeypatch, fake, corpus, progress)
    return fake, corpus, progress, reference, _copy_cluster(monkeypatch, fake, progress)


def _copy_lines(err: str) -> tuple[list[dict], dict]:
    """(the server_copy lines, the copy stage's line) of one run's log."""
    records = [json.loads(line) for line in err.splitlines() if line.startswith("{")]
    [stage] = [r for r in records if r.get("action") == "stage" and r.get("stage") == "copy"]
    return [r for r in records if r.get("action") == "server_copy"], stage


def test_the_server_side_copy_fills_staging_by_peer_recovers_and_publishes_what_the_points_copy_does(
        tmp_path, monkeypatch, capsys):
    """With the key on, each peer is asked once per shard to recover the staging shard from one
    peer's stream of the live shard, the same for all peers and another for the next shard, no two
    peers asking for the same shard in one step (priority no_sync, the writer key in the call),
    the state file carrying the mark at every call and no longer when the control copy starts;
    no data point is written through the entry client before that. The run publishes the content
    a key-off run publishes, and the writer key is in no log line."""
    fake, corpus, progress, reference, cluster = _copy_world(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    err = capsys.readouterr().err
    gen2 = fake.aliases[ALIAS]
    assert sorted(cluster.calls) == [
        (endpoint, gen2, shard, f"{cluster.endpoints[shard % 3]}/collections/{gen1}/shards/{shard}/snapshot",
         _WRITER_KEY, "no_sync", True, "started")
        for endpoint, shard in cluster.every_pair()]
    turns = [[shard for peer, shard in cluster.pairs() if peer == endpoint] for endpoint in cluster.endpoints]
    assert all(len(set(step)) == 3 for step in zip(*turns, strict=True)), (
        "a peer streams one shard to one asker at a time: two that ask for the same one wait for each other")
    assert sorted(cluster.asked) == [
        (endpoint, gen2, shard, f"{cluster.endpoints[shard]}/collections/{gen2}/shards/{shard}/snapshot",
         _WRITER_KEY, None)
        for endpoint in cluster.endpoints for shard in range(3)
    ], "each peer once per source, about the empty staging, before the mark"
    assert cluster.at_control_create == [(None, [])]
    assert _published_content(fake) == reference["content"]
    lines, stage = _copy_lines(err)
    assert [(line["result"], line["calls"], line["resumed"]) for line in lines] == [("copied", 12, False)]
    assert (stage["mode"], stage["server_copy_fallbacks"], stage["server_copy_calls"], stage["points"]) == (
        "cloned", 0, 12, len(fake.collections[gen1]))
    assert _WRITER_KEY not in err


@pytest.mark.parametrize("reason", [
    "peers", "scheme", "cluster", "layout", "layout: a point less", "layout: fewer shards than peers", "config"])
def test_a_layout_the_server_side_copy_was_not_proven_on_is_copied_through_the_points_api(
        tmp_path, monkeypatch, capsys, reason):
    """One direct endpoint, an endpoint that is not plain HTTP, a peer that does not answer, a
    peer without a replica of every live shard or with a point less in one, fewer shards than peers
    (some peers would wait for the same shard), or a staging created differently from live: no
    recover call and no mark; one fallback line names the reason, the copy stage counts it, and the
    points-API copy publishes the content a key-off run publishes."""
    fake, corpus, progress, reference, cluster = _copy_world(tmp_path, monkeypatch)
    if reason == "peers":
        del cluster.endpoints[1:]
    elif reason == "scheme":
        cluster.endpoints[:] = [endpoint.replace("http://", "https://") for endpoint in cluster.endpoints]
    elif reason == "cluster":
        cluster.peers[2]._status_error = ConnectionError("synthetic upstream text")
    elif reason == "layout":
        cluster.missing.add((2, fake.aliases[ALIAS], 1))
    elif reason == "layout: a point less":
        cluster.lost.add((2, str(cluster.stored(fake.aliases[ALIAS], 1)[0].id)))
    elif reason == "layout: fewer shards than peers":
        cluster.SHARDS = 2
    else:
        cluster.reshape_staging = True
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    err = capsys.readouterr().err
    lines, stage = _copy_lines(err)
    assert cluster.calls == [] and [mark for mark, _ in cluster.at_control_create] == [None]
    assert [(line["result"], line["reason"]) for line in lines] == [("fallback", reason.partition(":")[0])]
    assert (stage["mode"], stage["server_copy_fallbacks"]) == ("cloned", 1) and "server_copy_calls" not in stage
    assert _published_content(fake) == reference["content"]
    assert "synthetic" not in err


@pytest.mark.parametrize("peer", [0, 2])
def test_a_text_that_only_one_peers_live_replica_holds_is_not_served_after_the_server_side_copy(
        tmp_path, monkeypatch, capsys, peer):
    """Peer 0 feeds the shard of that point, peer 2 feeds none. After the refresh every peer holds
    the same text for every point, and it is the published one: a wrong replica nobody fetched from
    is gone, and of what everybody fetched the one document that does not verify is embedded."""
    fake, corpus, progress, reference, cluster = _copy_world(tmp_path, monkeypatch)
    point = cluster.stored(fake.aliases[ALIAS], 0)[0]
    wrong, damaged = str(point.id), {DOC_A: "doc_a", DOC_B: "doc_b"}[point.payload["doc_id"]]
    cluster.other_text[(peer, wrong)] = "another text"
    parsed = _capture_parses(monkeypatch)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ([damaged, "doc_c"] if peer == 0 else ["doc_c"])
    lines, _stage = _copy_lines(capsys.readouterr().err)
    assert [line["result"] for line in lines] == ["copied"]
    staging = fake.aliases[ALIAS]
    copied = [cluster.texts[(p, staging, 0)] for p in range(3)]
    assert copied[0] == copied[1] == copied[2] and (copied[0][wrong] == "another text") is (peer == 0)
    assert _published_content(fake)["data"] == reference["content"]["data"]


@pytest.mark.parametrize(("answer", "logged"), [
    (_refusal(500, "synthetic upstream text"), 500),
    (_refusal(400, "synthetic upstream text: status - 401"), 400),
    (TimeoutError("synthetic upstream text"), "TimeoutError"),
    (True, True),
])
def test_when_a_peer_does_not_show_that_it_can_fetch_its_shard_the_points_api_copies(
        tmp_path, monkeypatch, capsys, answer, logged):
    """The last peer answers the question with anything but the refusal for the checksum: no
    recover call and no mark, one line names the peer and its answer (never its text), and the
    points-API copy publishes the content a key-off run publishes. The next run copies by peers."""
    fake, corpus, progress, reference, cluster = _copy_world(tmp_path, monkeypatch)
    good = cluster.answer
    cluster.answer = lambda peer: answer if peer == 2 else good(peer)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    err = capsys.readouterr().err
    lines, stage = _copy_lines(err)
    assert cluster.calls == [] and [mark for mark, _ in cluster.at_control_create] == [None]
    assert [(line["result"], line.get("peer"), line.get("answer"), line.get("reason")) for line in lines] == [
        ("call_failed", cluster.endpoints[2], logged, None), ("fallback", None, None, "fetch")]
    assert lines[0]["source"].startswith(cluster.endpoints[1])
    assert (stage["mode"], stage["server_copy_fallbacks"]) == ("cloned", 1)
    assert _published_content(fake) == reference["content"]
    assert "synthetic" not in err and _WRITER_KEY not in err
    cluster.answer = good
    _build_doc_with_id(corpus, "doc_d", DOC_D)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(cluster.pairs()) == cluster.every_pair()


def test_a_run_that_retires_a_document_copies_points_not_files(tmp_path, monkeypatch, capsys):
    """Files would bring the retired text along: no peer is asked for anything."""
    fake, corpus, progress, _reference, cluster = _copy_world(tmp_path, monkeypatch)
    (corpus / "doc_a.pdf").unlink()
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A) == 0
    lines, _stage = _copy_lines(capsys.readouterr().err)
    assert [(line["result"], line["reason"]) for line in lines] == [("fallback", "retires")]
    assert cluster.asked == [] and cluster.calls == []
    assert DOC_A not in {(p.payload or {}).get("doc_id") for p in fake.collections[fake.aliases[ALIAS]]}


@pytest.mark.parametrize(("rerun", "extra"), [
    ("key_on", ()), ("key_off", ()), ("key_off", ("--reingest",)), ("staging_removed", ()),
])
def test_a_run_that_finds_the_server_copy_mark_sends_every_recover_again_before_it_uses_staging(
        tmp_path, monkeypatch, capsys, rerun, extra):
    """The Job dies inside a recover call: the state file keeps the mark, and one peer's replica
    of that shard is Active and empty while the entry store reads whole. The next run, with the
    key on or unset, forced or not, sends every (peer, shard) recover again, clears the mark
    only then, and publishes what an uninterrupted key-off run publishes; the trace conforms to
    the publication model's steps (the recorder sees the state file and the entry client's
    writes, not the peers' recover calls). When the marked staging was removed by hand there is
    nothing to finish: one line, the mark cleared, and that run copies through the points API."""
    from contextlib import nullcontext

    from tests.specs.conformance import recording

    fake, corpus, progress, reference, cluster = _copy_world(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    conforming = nullcontext() if rerun == "staging_removed" else recording(
        monkeypatch, fake, ALIAS, progress, names=(gen1,))
    with conforming:
        cluster.fault = lambda peer, shard: "kill" if (peer, shard) == (2, 1) else None
        with pytest.raises(KeyboardInterrupt):
            _run_main(monkeypatch, corpus, progress)
        staging = json.loads(cluster.state_path.read_text())["staging"]
        assert cluster.mark() == "started" and cluster.replica(2, staging, 1) == []
        assert len(fake.collections[staging]) == len(fake.collections[gen1])
        cluster.fault = lambda peer, shard: None
        cluster.calls.clear()
        if rerun != "key_on":
            monkeypatch.delenv("INGEST_COPY_SERVER_SIDE")
        if rerun == "staging_removed":
            del fake.collections[staging]
        capsys.readouterr()
        assert _run_main(monkeypatch, corpus, progress, *extra) == 0
    lines, _stage = _copy_lines(capsys.readouterr().err)
    if rerun == "staging_removed":
        assert cluster.calls == [] and [line["result"] for line in lines] == ["absent"]
    else:
        assert sorted(cluster.pairs()) == cluster.every_pair()
        assert [(line["result"], line["resumed"]) for line in lines] == [("copied", True)]
    assert cluster.at_control_create[-1][0] is None and fake.aliases[ALIAS] == staging
    if not extra:
        assert _published_content(fake) == reference["content"]


@pytest.mark.parametrize(("fault", "reason"), [("error", "recover"), ("empty", "proof"), ("other_ids", "proof")])
def test_a_server_side_copy_that_cannot_be_proven_fails_the_run_keeps_the_mark_and_deletes_nothing(
        tmp_path, monkeypatch, capsys, fault, reason):
    """One (peer, shard) recover is never answered, or is answered while that replica stays empty
    (only its local count shows it), or holds as many points with one under another id (only the
    id set read through that peer shows it): the run sends it three times, then fails with the
    fixed message (no cause, no upstream text, no writer key in the log), the mark and staging
    left, the alias unmoved and no collection deleted. A second failing run keeps the mark and
    sends every pair again; once the peer is well, a run with the key unset finishes the copy
    and publishes what an uninterrupted key-off run publishes."""
    from rosetta.ingest import server_copy

    fake, corpus, progress, reference, cluster = _copy_world(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    deleted: list[str] = []
    monkeypatch.setattr(fake, "delete_collection", deleted.append)
    cluster.fault = lambda peer, shard: fault if (peer, shard) == (2, 3) else None  # the last call of peer 2
    for attempt in range(2):
        cluster.calls.clear()
        capsys.readouterr()
        with pytest.raises(RuntimeError) as failed:
            _run_main(monkeypatch, corpus, progress)
        err = capsys.readouterr().err
        assert str(failed.value) == server_copy.FAILED and failed.value.__cause__ is None
        assert cluster.mark() == "started" and fake.aliases[ALIAS] == gen1 and deleted == []
        assert cluster.pairs().count((cluster.endpoints[2], 3)) == 3
        assert sorted(set(cluster.pairs())) == cluster.every_pair()
        lines, stage = _copy_lines(err)
        assert [(line["reason"], line["resumed"]) for line in lines if line["result"] == "failed"] == [
            (reason, attempt == 1)]
        assert stage["failed"] is True and "mode" not in stage
        assert "synthetic" not in err and _WRITER_KEY not in err
    cluster.fault = lambda peer, shard: None
    monkeypatch.delenv("INGEST_COPY_SERVER_SIDE")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _published_content(fake) == reference["content"] and deleted == []


@pytest.mark.parametrize("field, value, named", [
    ("forced", 1, "forced flag"),
    ("forced", "yes", "forced flag"),
    ("forced", None, "forced flag"),
    ("dense_reuse", "maybe", "dense reuse state"),
    ("server_copy", False, "server copy mark"),
])
def test_publish_state_refuses_a_field_whose_value_it_does_not_know(tmp_path, field, value, named):
    """A field that is present with another value than the ones it can hold, null included, is
    refused: never read as absent and never as set."""
    from rosetta.ingest.publish import publish_state_path, read_publish_state, write_publish_state

    progress = tmp_path / "inv.jsonl"
    write_publish_state(progress, build_attempt(ALIAS, ALIAS + "__genbuild", "g" * 16, "c" * 12))
    path = publish_state_path(progress, ALIAS)
    path.write_text(json.dumps({**json.loads(path.read_text()), field: value}))
    with pytest.raises(RuntimeError, match=f"invalid {named} in publish state"):
        read_publish_state(progress, ALIAS)


@pytest.mark.parametrize("held,version", [
    ({"uncopied": True}, 3), ({"deferred_optimizers": "auto"}, 3), ({"unproven_carry": True}, 4),
    ({"uncopied": True, "deferred_optimizers": 2, "unproven_carry": True}, 4),
])
def test_the_publish_record_is_one_an_earlier_release_refuses_exactly_while_it_holds_a_guard_field(
        tmp_path, held, version):
    """The record is written as the version of the newest field an earlier release must not
    ignore, and as version 2 without one. It is read back with its fields; a record whose version
    and fields disagree, or whose field is not `true`, is refused and left as it is."""
    from dataclasses import replace

    from rosetta.ingest.publish import publish_state_path, read_publish_state, write_publish_state

    progress = tmp_path / "inv.jsonl"
    path = publish_state_path(progress, ALIAS)
    attempt = build_attempt(ALIAS, ALIAS + "__genbuild", "g" * 16, "c" * 12)
    write_publish_state(progress, attempt)
    plain = json.loads(path.read_text())
    assert plain["version"] == 2 and not {"uncopied", "deferred_optimizers", "unproven_carry"} & set(plain)
    attempt = replace(attempt, **held)
    write_publish_state(progress, attempt)
    guarded = json.loads(path.read_text())
    assert guarded == {**plain, "version": version, **held}
    assert read_publish_state(progress, ALIAS) == attempt
    others = [{**guarded, "version": other} for other in range(6) if other != version]
    unknown = [{**guarded, field: value} for field in held for value in (False, 1.5, "true", None)]
    for damaged in (*others, *unknown, {**plain, "version": version}):
        raw = json.dumps(damaged)
        path.write_text(raw)
        with pytest.raises(RuntimeError, match="publish state"):
            read_publish_state(progress, ALIAS)
        assert path.read_text() == raw


# ------------------------------------------------ deferred optimizers (INGEST_DEFER_OPTIMIZERS)

class _OptimizerLog(PublishFake):
    """In order: each point write into a collection, each optimizer request (with what the
    publish state file records for the restore at that moment, and whether the collection is
    sealed by then) and each alias request. `created_with` is the optimizer thread number every
    new collection carries, as on a server whose own configuration sets one."""

    def __init__(self, created_with=None):
        super().__init__()
        self.events: list[tuple] = []
        self.state_path: Path | None = None
        self.created_with = created_with

    def create_collection(self, name, **kwargs):
        made = super().create_collection(name, **kwargs)
        if self.created_with is not None:
            self.optimization_threads[name] = self.created_with
        return made

    def upsert(self, collection, *, points, wait=True):
        self.events.append(("write", self._physical(collection)))
        return super().upsert(collection, points=points, wait=wait)

    def update_collection(self, name, *, optimizers_config):
        from rosetta.ingest.publish import read_build_binding

        assert self.state_path is not None
        recorded = (json.loads(self.state_path.read_text()).get("deferred_optimizers")
                    if self.state_path.exists() else None)
        sealed = read_build_binding(self, name + "__completions") is not None
        self.events.append(("optimizers", name, optimizers_config.max_optimization_threads, recorded, sealed))
        return super().update_collection(name, optimizers_config=optimizers_config)

    def update_collection_aliases(self, ops):
        self.events.append(("alias",))
        return super().update_collection_aliases(ops)


def _optimizer_log(tmp_path, monkeypatch, created_with=None):
    """A published generation of one document under an _OptimizerLog, its events cleared."""
    from rosetta.ingest.publish import publish_state_path

    fake = _OptimizerLog(created_with)
    fake.state_path = publish_state_path(tmp_path / "inv.jsonl", ALIAS)
    fake, corpus, progress = _published_one(tmp_path, monkeypatch, store=fake)
    fake.events.clear()
    return fake, corpus, progress


_AUTO = models.MaxOptimizationThreadsSetting.AUTO


@pytest.mark.parametrize("over_live, created_with", [(False, None), (True, None), (True, 2)])
def test_a_run_writes_into_a_staging_whose_optimizers_are_off_and_restores_what_it_was_created_with(
        tmp_path, monkeypatch, over_live, created_with):
    """A first build, and a publish that copies the serving generation first: the new data
    collection's optimizers are turned off before the first point is written into it, with the
    value to restore already in the publish state file, and set back to exactly that value
    (the number the collection was created with, or none) after its last point and before any
    alias request and before it is sealed. No other collection gets an optimizer request: not
    the serving generation and not a control collection."""
    from rosetta.ingest.publish import publish_state_path

    if over_live:
        fake, corpus, progress = _optimizer_log(tmp_path, monkeypatch, created_with)
        served = fake.aliases[ALIAS]
        _build_doc_with_id(corpus, "doc_b", DOC_B)
    else:
        fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_OptimizerLog(created_with))
        fake.state_path, served = publish_state_path(progress, ALIAS), None
        _build_doc_with_id(corpus, "doc_a", DOC_A)
    assert _run_main(monkeypatch, corpus, progress) == 0
    new = fake.aliases[ALIAS]
    assert new != served
    restores = "auto" if created_with is None else created_with
    requests = [event for event in fake.events if event[0] == "optimizers"]
    assert requests == [("optimizers", new, 0, restores, False),
                        ("optimizers", new, _AUTO if created_with is None else created_with, restores, False)]
    off, on = (fake.events.index(request) for request in requests)
    writes = [at for at, event in enumerate(fake.events) if event == ("write", new)]
    assert writes and off < writes[0] and writes[-1] < on < fake.events.index(("alias",))
    assert fake.optimization_threads.get(new) == created_with
    assert not publish_state_path(progress, ALIAS).exists()


def test_a_generation_whose_indexes_are_not_built_in_time_is_not_sealed_or_served(
        tmp_path, monkeypatch, capsys):
    """After the restore the new generation never reports green: the run waits the two hours,
    saying so once a minute, and stops with the fixed message, the optimizers back on,
    nothing sealed, the alias where it was and the restore value still recorded. Once the indexes are built the rerun waits
    again and publishes without parsing a document again, and the next ordinary run publishes
    over it."""
    import functools

    from rosetta.ingest import publish, run_ingest
    from rosetta.ingest.publish import (
        INDEX_BUILD_UNFINISHED,
        read_build_binding,
        read_publish_state,
    )

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    served = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    now, building = [0.0], [True]

    def sleep(seconds):
        now[0] += seconds

    real_update = fake.update_collection

    def update(name, *, optimizers_config):
        if building[0] and optimizers_config.max_optimization_threads != 0:
            fake.unbuilt.add(name)  # the indexes are owed from the moment the optimizers are back
        return real_update(name, optimizers_config=optimizers_config)

    monkeypatch.setattr(fake, "update_collection", update)
    monkeypatch.setattr(run_ingest, "restore_optimizers", functools.partial(
        publish.restore_optimizers, clock=lambda: now[0], sleep=sleep))
    capsys.readouterr()
    with pytest.raises(RuntimeError) as stopped:
        _run_main(monkeypatch, corpus, progress)
    assert str(stopped.value) == INDEX_BUILD_UNFINISHED and now[0] == 7200.0
    [staging] = [name for name in _gen_collections(fake) if name != served]
    waits = [json.loads(line) for line in capsys.readouterr().err.splitlines()
             if '"action":"index_build"' in line.replace(" ", "")]
    assert [w.get("waited_s") for w in waits if w.get("result") == "waiting"] == [60.0 * n for n in range(1, 121)]
    assert [(w["collection"], w["ready"], w["waited_s"]) for w in waits if "ready" in w] == [(staging, False, 7200.0)]
    assert fake.aliases[ALIAS] == served and staging not in fake.aliases.values()
    assert read_build_binding(fake, staging + "__completions") is None
    assert staging not in fake.optimization_threads
    assert read_publish_state(progress, ALIAS).deferred_optimizers == "auto"

    building[0] = False
    fake.unbuilt.clear()
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == staging and parsed == []
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] not in (served, staging) and 0 not in fake.optimization_threads.values()


@pytest.mark.parametrize("rerun", ["key_off", "value_lost", "state_file_lost"])
def test_a_rerun_restores_the_optimizers_a_killed_run_left_off(tmp_path, monkeypatch, rerun):
    """A run dies after its staging copy, the new generation's optimizers off and the restore
    value recorded. The rerun turns them back on before it seals anything and sends no second
    off request, whether the key is off by then or the record no longer holds the value (the
    staging then gets what a collection that set no number has), and publishes that staging.
    With the whole state file gone the staging is not continued: it stays off and unserved,
    and the rerun builds and publishes another generation."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path, read_publish_state

    fake, corpus, progress = _optimizer_log(tmp_path, monkeypatch)
    served = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    with monkeypatch.context() as patched:
        _crash_before(patched, run_ingest, "_carry_ancestor")
        with pytest.raises(KeyboardInterrupt):
            _run_main(monkeypatch, corpus, progress)
    [staging] = [name for name in _gen_collections(fake) if name != served]
    assert fake.optimization_threads == {staging: 0} and fake.aliases[ALIAS] == served
    assert read_publish_state(progress, ALIAS).deferred_optimizers == "auto"
    fake.events.clear()
    path = publish_state_path(progress, ALIAS)
    if rerun == "state_file_lost":
        path.unlink()
        assert _run_main(monkeypatch, corpus, progress) == 0
        new = fake.aliases[ALIAS]
        assert new not in (served, staging) and staging not in fake.aliases.values()
        assert fake.optimization_threads == {staging: 0}
        assert {event[1] for event in fake.events if event[0] == "optimizers"} == {new}
        return
    if rerun == "key_off":
        monkeypatch.setenv("INGEST_DEFER_OPTIMIZERS", "false")
    else:
        state = json.loads(path.read_text())
        del state["deferred_optimizers"]
        path.write_text(json.dumps({**state, "version": 2}))
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == staging and fake.optimization_threads == {}
    assert [event for event in fake.events if event[0] == "optimizers"] == [
        ("optimizers", staging, _AUTO, "auto", False)]


def test_a_peer_that_restarted_during_the_index_build_is_sent_the_request_again(tmp_path, monkeypatch):
    """A Qdrant peer that restarts while the indexes are built reports grey and builds nothing
    until a request reaches it: the wait sends the restore request again and the run publishes."""
    import functools

    from rosetta.ingest import publish, run_ingest

    fake, corpus, progress = _optimizer_log(tmp_path, monkeypatch)
    served = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    now, idle, restores = [0.0], set(), []
    real_update, real_get = fake.update_collection, fake.get_collection

    def update(name, *, optimizers_config):
        if optimizers_config.max_optimization_threads != 0:
            restores.append(name)
            (idle.add if len(restores) == 1 else idle.discard)(name)  # restarted after the first
        return real_update(name, optimizers_config=optimizers_config)

    def get_collection(name):
        info = real_get(name)
        if fake._physical(name) in idle:
            info.status = models.CollectionStatus.GREY
        return info

    monkeypatch.setattr(fake, "update_collection", update)
    monkeypatch.setattr(fake, "get_collection", get_collection)
    monkeypatch.setattr(run_ingest, "restore_optimizers", functools.partial(
        publish.restore_optimizers, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)))
    assert _run_main(monkeypatch, corpus, progress) == 0
    new = fake.aliases[ALIAS]
    assert new != served and restores == [new, new] and now[0] == 5.0
    assert fake.events.index(("optimizers", new, _AUTO, "auto", False)) < fake.events.index(("alias",))


class _PeerReport:
    """One peer's client for one collection: the status it reports and its optimizer threads,
    or a status read that fails; it accepts or refuses an optimizer request."""

    def __init__(self, status: str = "green", threads: int | None = None, *, accepts: bool = True):
        self.status, self.threads, self.accepts = status, threads, accepts
        self.requests: list[object] = []

    def get_collection(self, name):
        from types import SimpleNamespace

        if self.status == "unreadable":
            raise ConnectionError("peer unreachable")
        return SimpleNamespace(
            status=models.CollectionStatus(self.status),
            config=SimpleNamespace(optimizer_config=SimpleNamespace(max_optimization_threads=self.threads)))

    def update_collection(self, name, *, optimizers_config):
        self.requests.append(optimizers_config.max_optimization_threads)
        return self.accepts


@pytest.mark.parametrize("peers, built", [
    ([("green", None), ("green", None)], True),
    ([("green", 0)], False),
    ([("green", None), ("yellow", None)], False),
    ([("green", None), ("unreadable", None)], False),
], ids=["every_peer_green", "green_with_the_optimizers_off", "one_peer_still_building", "one_peer_unreadable"])
def test_the_index_build_ends_only_when_every_peer_reports_green_with_its_optimizers_on(peers, built):
    """The wait that precedes the gates and the seal is over only when every peer it reads
    reports the collection green with its optimizers on. A collection whose optimizers are off
    reports green whenever nothing is queued for them, one peer's green says nothing of
    another's, and a peer that cannot be read has not said it is built: each keeps the run
    waiting to its bound, where it stops."""
    from rosetta.ingest.publish import INDEX_BUILD_UNFINISHED, restore_optimizers

    now = [0.0]
    writer = _PeerReport()
    clients = {f"peer-{n}": _PeerReport(status, threads) for n, (status, threads) in enumerate(peers)}

    def restore() -> None:
        restore_optimizers(writer, clients, "generation", "auto", bound_s=30.0,
                           clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))

    if built:
        restore()
        assert now[0] == 0.0
    else:
        with pytest.raises(RuntimeError) as refused:
            restore()
        assert str(refused.value) == INDEX_BUILD_UNFINISHED and now[0] == 30.0
    assert writer.requests == [_AUTO]


@pytest.mark.parametrize("request_", ["off", "restore"])
def test_an_optimizer_request_the_server_does_not_accept_stops_the_run(request_):
    """The server answers an optimizer request with whether it took it. A refused off request
    stops the run with the value to restore already recorded; a refused restore stops it
    before any wait, so nothing is certified over optimizers the server left off."""
    from rosetta.ingest.publish import defer_optimizers, restore_optimizers

    refusing = _PeerReport(accepts=False)
    recorded: list[object] = []
    waits: list[float] = []
    with pytest.raises(RuntimeError, match="optimizer configuration of 'generation' was not accepted"):
        if request_ == "off":
            defer_optimizers(refusing, "generation", None, recorded.append)
        else:
            restore_optimizers(refusing, {"peer": _PeerReport()}, "generation", 2,
                               bound_s=30.0, clock=lambda: 0.0, sleep=waits.append)
    assert refusing.requests == ([0] if request_ == "off" else [2]) and waits == []
    assert recorded == (["auto"] if request_ == "off" else [])


def test_a_held_candidate_found_with_its_optimizers_off_is_restored_before_the_switch(tmp_path, monkeypatch):
    """A candidate is held with its optimizers on. Someone turns them off while it waits: the
    releasing run turns them back on and waits for the indexes before the alias request."""
    fake, corpus, progress = _optimizer_log(tmp_path, monkeypatch)
    served = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress) == 0
    [held] = [name for name in _gen_collections(fake) if name != served]
    assert fake.aliases[ALIAS] == served and fake.optimization_threads == {}
    fake.optimization_threads[held] = 0
    fake.events.clear()
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == held and fake.optimization_threads == {}
    assert fake.events.index(("optimizers", held, _AUTO, None, True)) < fake.events.index(("alias",))


def test_with_the_key_off_a_run_sends_no_optimizer_request_and_has_no_index_build_stage(
        tmp_path, monkeypatch, capsys):
    """INGEST_DEFER_OPTIMIZERS=false: a first build and a publish over it send no optimizer
    request and time no index_build stage."""
    monkeypatch.setenv("INGEST_DEFER_OPTIMIZERS", "false")
    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    assert _run_main(monkeypatch, corpus, progress) == 0
    stages = [json.loads(line).get("stage") for line in capsys.readouterr().err.splitlines()
              if line.startswith("{") and '"stage"' in line]
    assert fake.optimizer_updates == [] and "gates" in stages and "index_build" not in stages


def test_publish_state_refuses_a_restore_value_that_would_leave_the_optimizers_off(tmp_path):
    """The recorded restore value is "auto" or a positive thread number, or absent; zero and
    anything else is refused, never read as a value to restore. The value is a guard field:
    a record that holds it is written as the version an earlier release refuses."""
    from rosetta.ingest.publish import publish_state_path, read_publish_state, write_publish_state

    progress = tmp_path / "inv.jsonl"
    path = publish_state_path(progress, ALIAS)
    for kept in ("auto", 3):
        write_publish_state(progress, build_attempt(ALIAS, ALIAS + "__genbuild", "g" * 16, "c" * 12,
                                                    deferred_optimizers=kept))
        assert json.loads(path.read_text())["version"] == 3
        assert read_publish_state(progress, ALIAS).deferred_optimizers == kept
    marked = json.loads(path.read_text())
    for refused in (0, -1, True, "on", 1.5, None):
        path.write_text(json.dumps({**marked, "deferred_optimizers": refused}))
        with pytest.raises(RuntimeError, match="invalid deferred optimizers record"):
            read_publish_state(progress, ALIAS)
    path.write_text(json.dumps({k: v for k, v in marked.items() if k != "deferred_optimizers"}))
    with pytest.raises(RuntimeError, match="unrecognized publish state"):
        read_publish_state(progress, ALIAS)


def test_a_rebuild_without_a_copy_keeps_each_guard_field_for_its_own_time(tmp_path, monkeypatch):
    """A rebuild over other extraction rules with its optimizers deferred has two reasons an
    earlier release must not resume it. Its record holds both from before the first point
    write; the optimizer value leaves it once the staging is seen built, before anything is
    sealed, and the uncopied field once the candidate is sealed: the held candidate's record
    is the ordinary one."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    path = publish_state_path(progress, ALIAS)

    def fields() -> tuple[int, object, object]:
        record = json.loads(path.read_text())
        return record["version"], record.get("uncopied"), record.get("deferred_optimizers")

    seen: dict[str, tuple[int, object, object]] = {}
    real_upsert = fake.upsert

    def upsert(collection, *, points, wait=True):
        if not fake._physical(collection).endswith("__completions"):
            seen.setdefault("first_point_write", fields())
        return real_upsert(collection, points=points, wait=wait)

    monkeypatch.setattr(fake, "upsert", upsert)
    def reading_the_record_first(name: str, real):
        def spy(*args, **kwargs):
            seen.setdefault(name, fields())
            return real(*args, **kwargs)

        return spy

    for name in ("write_publication_metadata", "verify_publication_receipt"):
        monkeypatch.setattr(run_ingest, name, reading_the_record_first(name, getattr(run_ingest, name)))
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert seen == {"first_point_write": (3, True, "auto"),
                    "write_publication_metadata": (3, True, None),
                    "verify_publication_receipt": (3, True, None)}
    assert fake.aliases[ALIAS] == gen_a and fields() == (2, None, None)


# What a rebuild's record holds beside its fixed fields after each write of it, in order.
_REBUILD_RECORD: dict[str, dict[str, object]] = {
    "started": {"version": 2},
    "copy_skipped": {"version": 3, "uncopied": True},
    "optimizers_off": {"version": 3, "uncopied": True, "deferred_optimizers": "auto"},
    "optimizers_on": {"version": 3, "uncopied": True},
    "sealed": {"version": 2},
}


@pytest.mark.parametrize("killed_after", list(_REBUILD_RECORD))
def test_a_rebuild_killed_after_any_write_of_its_record_is_finished_by_the_same_command(
        tmp_path, monkeypatch, killed_after):
    """Each write of a rebuild's record holds every field of the one before, but for the field
    whose time begins or ends. A run killed right after any of them leaves the served generation
    alone; the same command finishes that build in that staging, and the ordinary run after it
    publishes a new document."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    path, real = publish_state_path(progress, ALIAS), run_ingest.write_publish_state
    expected = list(_REBUILD_RECORD.values())[:list(_REBUILD_RECORD).index(killed_after) + 1]
    written: list[dict] = []

    def killed(*args, **kwargs):
        real(*args, **kwargs)
        written.append(json.loads(path.read_text()))
        if len(written) == len(expected):
            raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(run_ingest, "write_publish_state", killed)
        with pytest.raises(KeyboardInterrupt):
            _run_main(monkeypatch, corpus, progress, "--reingest")
    named = {key: written[0][key] for key in ("build_id", "staging", "gen_fp", "corpus_fp")}
    assert written == [{"alias": ALIAS, "previous": gen_a, "forced": True, "retire_docs": [], "retire_plan": {},
                        **named, **fields} for fields in expected]
    assert fake.aliases[ALIAS] == gen_a

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] == named["staging"] and _live_doc_ids(fake) == {DOC_A, DOC_B}
    assert not path.exists() and fake.optimization_threads == {}
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, DOC_B, DOC_C}


def test_a_record_with_a_field_this_release_does_not_know_still_resumes_its_build(tmp_path, monkeypatch):
    """A field that must not be ignored comes with the guarded version; any other unknown field
    of a recorded build is ignored, and the next run finishes that build."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    with monkeypatch.context() as patched:
        _crash_before(patched, run_ingest, "ensure_staging")
        with pytest.raises(KeyboardInterrupt):
            _run_main(monkeypatch, corpus, progress)
    path = publish_state_path(progress, ALIAS)
    record = json.loads(path.read_text())
    path.write_text(json.dumps({**record, "a_later_field": {"any": 1}}))
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == record["staging"] and _live_doc_ids(fake) == {DOC_A, DOC_B}


def test_the_server_side_copy_runs_with_the_staging_optimizers_as_created(tmp_path, monkeypatch):
    """The server-side copy creates the staging, compares its configuration with the serving
    generation's and has every peer recover its shards before any optimizer request: at each
    recover call no collection has its optimizers off. The off request comes with the build's
    own writes, and the run publishes what a points copy publishes."""
    fake, corpus, progress, reference, cluster = _copy_world(tmp_path, monkeypatch)
    seen: list[dict] = []

    def at_recover(peer, shard):
        seen.append(dict(fake.optimization_threads))

    cluster.fault = at_recover
    sent = len(fake.optimizer_updates)
    assert _run_main(monkeypatch, corpus, progress) == 0
    new = fake.aliases[ALIAS]
    assert sorted(cluster.pairs()) == sorted(cluster.every_pair()) and seen == [{}] * len(cluster.calls)
    assert fake.optimizer_updates[sent:] == [(new, 0), (new, _AUTO)]
    assert _published_content(fake) == reference["content"]


# ------------------------------------------------ carried markers in chunks (INGEST_CARRY_BATCH)


def _pinned_runs(monkeypatch):
    """Pin marker and record timestamps and build ids, so two runs from one stored state differ
    only by what they did; call the returned reset before each run."""
    import itertools
    import time
    import uuid

    from rosetta.ingest import completion, run_ingest

    real = completion.completion_record

    def pinned(*args, **kwargs):
        return real(*args, **kwargs).model_copy(update={"finished_at": 1.0})

    monkeypatch.setattr(completion, "completion_record", pinned)
    monkeypatch.setattr(run_ingest, "completion_record", pinned)
    monkeypatch.setattr(time, "time", lambda: 1.0)

    def reset():
        counter = itertools.count(1)
        monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(counter)))
    return reset


def _published_many(tmp_path, monkeypatch, docs: int):
    """`docs` published documents; the inventory lives in its own directory so a test can copy
    the whole stored state (store double plus inventory) and run from it more than once."""
    return _published(tmp_path, monkeypatch, *((f"doc_{i:02d}", f"SA22-1000-{i:02d}") for i in range(docs)), work="base")


def _fork(tmp_path, monkeypatch, fake, progress, name):
    """An independent copy of the stored state: the store double and the inventory directory."""
    import copy

    from rosetta.ingest import run_ingest

    copy_fake = copy.deepcopy(fake)
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: copy_fake)
    target = tmp_path / name
    shutil.copytree(progress.parent, target)
    return copy_fake, target / progress.name


def _set_batch(monkeypatch, batch):
    if batch is None:
        monkeypatch.delenv("INGEST_CARRY_BATCH", raising=False)
    else:
        monkeypatch.setenv("INGEST_CARRY_BATCH", str(batch))


def _points(fake, collection):
    return sorted(((str(p.id), p.payload, p.vector) for p in fake.collections[collection]),
                  key=lambda t: t[0])


def _seal(fake, physical):
    return next(p.payload["content_seal"] for p in fake.collections[physical + "__completions"]
                if "content_seal" in (p.payload or {}))


def test_carried_markers_in_chunks_publish_what_one_at_a_time_publishes(tmp_path, monkeypatch):
    """14 published documents, then one changed, one added and one retired: 12 carried. Every
    chunk size publishes the same generation: data and control points (ids, payloads,
    vectors) and the content seal equal the one-at-a-time run's."""
    from rosetta.ingest.publish import verify_publication_seal

    base, corpus, progress = _published_many(tmp_path, monkeypatch, 14)
    gen1 = base.aliases[ALIAS]
    _make_manual(corpus / "doc_00.pdf", doc_id="SA22-1000-00", title="Revised Reference")
    _build_doc_with_id(corpus, "doc_new", "SA22-1000-99")
    (corpus / "doc_13.pdf").unlink()
    reset = _pinned_runs(monkeypatch)
    published = {}
    for batch in (1, 2, 7, 256):
        fake, inventory = _fork(tmp_path, monkeypatch, base, progress, f"batch{batch}")
        _set_batch(monkeypatch, batch)
        reset()
        assert _run_main(monkeypatch, corpus, inventory, "--retire-doc", "SA22-1000-13") == 0
        gen = fake.aliases[ALIAS]
        assert gen != gen1 and verify_publication_seal(fake, gen + "__completions")
        carried = sorted(p[1]["doc_id"] for p in _points(fake, gen + "__completions")
                         if p[1].get("carried_from") == gen1)
        assert carried == [f"SA22-1000-{i:02d}" for i in range(1, 13)]
        published[batch] = (gen, _points(fake, gen), _points(fake, gen + "__completions"),
                            _seal(fake, gen))
    assert all(published[batch] == published[1] for batch in (2, 7, 256))


class _Recorder:
    """Forwards every client call and records (method, first argument, keyword arguments)."""

    def __init__(self, client, calls):
        self._client, self._calls = client, calls

    def __getattr__(self, name):
        real = getattr(self._client, name)

        def call(*args, **kwargs):
            self._calls.append((name, args[0] if args else None, kwargs))
            return real(*args, **kwargs)
        return call


@pytest.mark.parametrize(("batch", "per_chunk"), [(None, 1), (2, 2), (256, 2)])
def test_the_carry_step_makes_todays_calls_unset_and_three_per_chunk_above_one(
    tmp_path, monkeypatch, batch, per_chunk
):
    """Unset: per carried document, in plan order, a waited upsert of its marker, an existence
    check, a doc_id read and a waited delete of its ancestor marker. Above 1: per chunk, one
    waited upsert, one read of the chunk's doc_ids and one waited delete; a chunk holds the
    key's count of documents or fewer when its estimated request bytes reach the copy request
    budget (here a point estimate inflated so that two fit under 256)."""
    from rosetta.ingest import qdrant_io, run_ingest
    from rosetta.ingest.completion import completion_point_id

    if batch == 256:
        monkeypatch.setattr(qdrant_io, "_POINT_JSON_OVERHEAD", 10_000_000)

    fake, corpus, progress = _published_many(tmp_path, monkeypatch, 5)
    gen1 = fake.aliases[ALIAS]
    ancestors = sorted((m["doc_id"], m["source_rev"], m["generation_id"])
                       for m in (p.payload for p in fake.collections[gen1 + "__completions"])
                       if m.get("doc_id"))
    assert [d for d, _, _ in ancestors] == [f"SA22-1000-{i:02d}" for i in range(5)]
    _build_doc_with_id(corpus, "doc_new", "SA22-1000-99")
    _set_batch(monkeypatch, batch)
    calls: list = []
    real = run_ingest._write_carries
    monkeypatch.setattr(run_ingest, "_write_carries",
                        lambda client, *a, **k: real(_Recorder(client, calls), *a, **k))
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    control = gen2 + "__completions"

    def shape(call):
        name, collection, kw = call
        if name == "upsert":
            return name, collection, [str(p.id) for p in kw["points"]], kw["wait"]
        if name == "delete":
            return name, collection, {str(i) for i in kw["points_selector"].points}, kw["wait"]
        if name == "scroll":
            return name, collection, kw["scroll_filter"], kw["with_payload"], kw["limit"], kw["offset"]
        return name, collection

    def read(match):
        return (models.Filter(must=[models.FieldCondition(key="doc_id", match=match)]),
                ["doc_id", "source_rev"], 1000, None)

    expected = []
    chunks = [ancestors[i:i + per_chunk] for i in range(0, len(ancestors), per_chunk)]
    for chunk in chunks:
        written = [completion_point_id(gen2, d, r, g) for d, r, g in chunk]
        swept = {completion_point_id(gen1, d, r, g) for d, r, g in chunk}
        if batch is None:
            (doc, *_), = chunk
            expected += [("upsert", control, written, True), ("collection_exists", control),
                         ("scroll", control, *read(models.MatchValue(value=doc))),
                         ("delete", control, swept, True)]
        else:
            expected += [("upsert", control, written, True),
                         ("scroll", control, *read(models.MatchAny(any=[d for d, _, _ in chunk]))),
                         ("delete", control, swept, True)]
    assert [shape(c) for c in calls] == expected
    for doc, _, _ in ancestors:
        _assert_carried(fake, gen2, doc, gen1)


def _crash_in_carry(monkeypatch, fake, crash):
    """Make the store fail at one point of the chunked carry: right after the first chunk's
    write, right after its read, or before the second chunk's write."""
    from tests.helpers_ingest_local import filter_match_any

    real_upsert, real_scroll = fake.upsert, fake.scroll
    writes = []

    def upsert(collection, *, points, **kwargs):
        if collection.endswith("__completions") and any((p.payload or {}).get("carried_from") for p in points):
            writes.append(collection)
            if crash == "between_chunks" and len(writes) == 2:
                raise RuntimeError("synthetic crash in the carry")
            result = real_upsert(collection, points=points, **kwargs)
            if crash == "after_write":
                raise RuntimeError("synthetic crash in the carry")
            return result
        return real_upsert(collection, points=points, **kwargs)

    def scroll(collection, **kwargs):
        result = real_scroll(collection, **kwargs)
        if crash == "after_read" and filter_match_any(kwargs.get("scroll_filter"), "doc_id") is not None:
            raise RuntimeError("synthetic crash in the carry")
        return result

    monkeypatch.setattr(fake, "upsert", upsert)
    monkeypatch.setattr(fake, "scroll", scroll)


@pytest.mark.parametrize("rerun_batch", [2, None])
@pytest.mark.parametrize("crash", ["after_write", "after_read", "between_chunks"])
def test_a_crash_inside_a_carried_chunk_publishes_on_the_next_ordinary_run(tmp_path, monkeypatch, crash, rerun_batch):
    """A crash in a chunked carry, then an ordinary run at the same or the default setting,
    publishes the data an uninterrupted run publishes. As for a crash between one document's
    write and sweep, the documents whose markers were written and not yet swept keep one inert
    ancestor marker each (here the first chunk's two), and the next carry of those revisions
    removes them; a crash between chunks leaves none."""
    import json

    from rosetta.ingest.publish import publish_state_path, verify_publication_seal

    base, corpus, progress = _published_many(tmp_path, monkeypatch, 4)
    gen1 = base.aliases[ALIAS]
    docs = [f"SA22-1000-{i:02d}" for i in range(4)]
    _build_doc_with_id(corpus, "doc_new", "SA22-1000-99")
    reset = _pinned_runs(monkeypatch)

    reference, inventory = _fork(tmp_path, monkeypatch, base, progress, "reference")
    _set_batch(monkeypatch, 2)
    reset()
    assert _run_main(monkeypatch, corpus, inventory) == 0
    gen2 = reference.aliases[ALIAS]

    fake, inventory = _fork(tmp_path, monkeypatch, base, progress, "crashed")
    reset()
    with monkeypatch.context() as patched:
        _crash_in_carry(patched, fake, crash)
        with pytest.raises(RuntimeError, match="synthetic crash in the carry"):
            _run_main(monkeypatch, corpus, inventory)
    staging = json.loads(publish_state_path(inventory, ALIAS).read_text())["staging"]
    assert staging == gen2 and fake.aliases[ALIAS] == gen1
    bound = {d: sorted(m["target_collection"] for m in _doc_markers(fake, staging, d)) for d in docs}
    first = sorted([gen1, gen2]) if crash != "between_chunks" else [gen2]
    assert bound == {docs[0]: first, docs[1]: first, docs[2]: [gen1], docs[3]: [gen1]}

    _set_batch(monkeypatch, rerun_batch)
    assert _run_main(monkeypatch, corpus, inventory) == 0
    assert fake.aliases[ALIAS] == gen2 and verify_publication_seal(fake, gen2 + "__completions")
    assert _points(fake, gen2) == _points(reference, gen2)
    markers = [p for p in _points(fake, gen2 + "__completions") if p[1].get("doc_id")]
    inert = [p for p in markers if p[1]["target_collection"] == gen1]
    assert sorted(p[1]["doc_id"] for p in inert) == ([] if crash == "between_chunks" else docs[:2])
    assert [p for p in markers if p not in inert] == [
        p for p in _points(reference, gen2 + "__completions") if p[1].get("doc_id")]
    if crash == "between_chunks":
        assert _points(fake, gen2 + "__completions") == _points(reference, gen2 + "__completions")

    _build_doc_with_id(corpus, "doc_next", "SA22-1000-98")
    assert _run_main(monkeypatch, corpus, inventory) == 0
    gen3 = fake.aliases[ALIAS]
    for doc in [*docs, "SA22-1000-99"]:
        _assert_carried(fake, gen3, doc, gen2)


def test_sidecar_without_forced_flag_never_carries(tmp_path, monkeypatch):
    """A recorded build from an older release has no `forced` field: it reads
    as forced, so its retry embeds every document."""
    import json

    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    _fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    original_ensure = run_ingest.ensure_staging

    def crash(*args, **kwargs):
        raise RuntimeError("synthetic crash after the sidecar")

    monkeypatch.setattr(run_ingest, "ensure_staging", crash)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        _run_main(monkeypatch, corpus, progress)
    monkeypatch.setattr(run_ingest, "ensure_staging", original_ensure)
    path = publish_state_path(progress, ALIAS)
    state = json.loads(path.read_text())
    assert state.pop("forced") is False
    path.write_text(json.dumps(state, sort_keys=True))
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]



def test_a_forced_attempt_revokes_earlier_carries_for_every_later_attempt(tmp_path, monkeypatch):
    """A --reingest attempt removes earlier carried markers, so a later plain retry
    re-embeds every document."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    original_upsert = run_ingest._upsert_one

    def failing_upsert(doc, *args, **kwargs):
        if doc.doc_id == DOC_C:
            raise RuntimeError("synthetic connection interruption")
        return original_upsert(doc, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_upsert_one", failing_upsert)
    assert _run_main(monkeypatch, corpus, progress) == 1
    monkeypatch.setattr(run_ingest, "_upsert_one", original_upsert)
    original_execute = run_ingest._execute

    def crash(*args, **kwargs):
        raise RuntimeError("synthetic crash before any document")

    monkeypatch.setattr(run_ingest, "_execute", crash)
    with pytest.raises(RuntimeError, match="synthetic crash"):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    monkeypatch.setattr(run_ingest, "_execute", original_execute)
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and sorted(parsed) == ["doc_a", "doc_b", "doc_c"]
    assert all(m.get("carried_from") is None
               for d in (DOC_A, DOC_B, DOC_C) for m in _doc_markers(fake, gen2, d))


def test_carry_refuses_when_the_contract_moves_after_planning(tmp_path, monkeypatch):
    """The plan was made against a committed current contract; if the build
    opens to anything but `already_current`, the run stops before any carried
    marker is written."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    original_begin = run_ingest.begin_manifest
    monkeypatch.setattr(run_ingest, "begin_manifest",
                        lambda *a, **k: (original_begin(*a, **k)[0], "committed"))
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    with pytest.raises(RuntimeError, match="contract changed between carry planning"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == gen1
    stagings = [n for n in _gen_collections(fake) if n != gen1]
    assert stagings and all(
        m.get("carried_from") is None for s in stagings for d in (DOC_A, DOC_B) for m in _doc_markers(fake, s, d)
    )


@pytest.mark.parametrize("case", ["unsealed_live", "unreadable_seal"])
def test_carry_needs_a_readable_live_content_seal(tmp_path, monkeypatch, case):
    """A live build without a content seal, or with one this release cannot
    read, disables carry for the build (every document re-embeds); it never
    fails the publication."""
    from rosetta.ingest import publish, run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    if case == "unsealed_live":
        # A schema-1 receipt: bound, never sealed (still served).
        receipt = next(p for p in fake.collections[gen1 + "__completions"]
                       if (p.payload or {}).get("record_type") == "publication-metadata")
        receipt.payload["build_schema"] = 1
        for key in ("content_seal", "source_catalog"):
            receipt.payload.pop(key, None)
        assert publish.sealed_content(fake, gen1) is None
    else:
        def broken(*args, **kwargs):
            raise ValueError("unsupported content seal")

        monkeypatch.setattr(run_ingest, "sealed_content", broken)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert sorted(parsed) == ["doc_a", "doc_b", "doc_c"]


def test_retirement_only_build_carries_the_retained_documents(tmp_path, monkeypatch):
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    a_path = corpus / "doc_a.pdf"
    gen1 = fake.aliases[ALIAS]
    old_b = _doc_points(fake, gen1, DOC_B)
    a_path.unlink()
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == []
    assert _live_doc_ids(fake) == {DOC_B}
    assert _doc_points(fake, gen2, DOC_B) == old_b
    _assert_carried(fake, gen2, DOC_B, gen1)
    assert _doc_markers(fake, gen2, DOC_A) == []


# ------------------------------------------------ text documents beside PDFs

TEXT_DOC = "SITE-NOHAL-GIBUY-1"
_TEXT_TITLE = "נוהל גיבוי שבועי"
_TEXT_LINES_1 = (
    "יש להריץ את העבודה WKBKUP01 מתוך PROD.JCLLIB.WEEKLY ולחכות לסיומה.",
    "1. עצור את האזור CICSPRD1 (ראה סעיף 3.1) [לפני הגיבוי].",
)
_TEXT_LINES_2 = ("יש להריץ את העבודה WKBKUP02 מתוך PROD.JCLLIB.MONTHLY ולחכות לסיומה.",)


def _text_doc(directory: Path, stem: str, lines: tuple[str, ...], suffix: str = ".md") -> Path:
    path = directory / f"{stem}{suffix}"
    path.write_bytes(("\n\n".join([f"# {_TEXT_TITLE}", "## שלבי הגיבוי", *lines]) + "\n").encode("utf-8"))
    return path


def _pdf_library_sees_only_pdfs(monkeypatch) -> None:
    """PyMuPDF opens a text file as a document of its own, so a text document sent down the
    PDF path would still publish: every file handed to the library must be a PDF."""
    real = pymupdf.open

    def guarded(*args, **kwargs):
        if args and isinstance(args[0], (str, Path)) and Path(args[0]).is_file():
            assert Path(args[0]).read_bytes()[:5] == b"%PDF-", "a text document reached the PDF library"
        return real(*args, **kwargs)

    monkeypatch.setattr(pymupdf, "open", guarded)


def _stored_lines(fake: PublishFake, doc_id: str) -> set[str]:
    return {
        line
        for p in fake.alias_target_points(ALIAS)
        if p.payload["doc_id"] == doc_id
        for line in p.payload["text"].split("\n")
    }


def test_a_changed_text_document_replaces_its_revision_in_an_ordinary_run(tmp_path, monkeypatch):
    from rosetta.ingest.inventory import load_inventory

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    path = _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    assert _live_doc_ids(fake) == {TEXT_DOC}
    assert {(p.payload["title"], p.payload["page_label"]) for p in fake.alias_target_points(ALIAS)} == {(_TEXT_TITLE, "")}
    assert set(_TEXT_LINES_1) <= _stored_lines(fake, TEXT_DOC)
    rev_1 = load_inventory(progress)[str(path)].source_rev
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_1, "an unchanged text document is steady state"

    _text_doc(corpus, TEXT_DOC, _TEXT_LINES_2)
    _next_ordinary_run_cuts_over(monkeypatch, fake, corpus, progress, path, rev_1, live_1)
    stored = _stored_lines(fake, TEXT_DOC)
    assert set(_TEXT_LINES_2) <= stored and not set(_TEXT_LINES_1) & stored


def _returned_lines(capsys) -> tuple[list[dict], dict]:
    """The `retired_document_returned` lines (field names, values and level) and the publish
    line of the run since the last call ({} when it published nothing)."""
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    publish = [line for line in lines if line["action"] == "publish"]
    returned = [line for line in lines if line["action"] == "retired_document_returned"]
    return [{k: v for k, v in line.items() if k not in ("ts", "logger")} for line in returned], (publish or [{}])[-1]


@pytest.mark.parametrize("retired, lines, back", [
    ("whole", _TEXT_LINES_2, "."),  # new bytes at the same path
    ("revision", _TEXT_LINES_1, "restored"),  # the retired revision itself, at another path
])
def test_a_removed_text_document_needs_the_retirement_path_and_leaves_the_pdf_alone(
    tmp_path, monkeypatch, capsys, retired, lines, back,
):
    from rosetta.ingest.inventory import load_inventory
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    path = _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _returned_lines(capsys)[0] == [], "a document never retired is no return"
    gen1 = fake.aliases[ALIAS]
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}
    pdf_points = _doc_points(fake, gen1, DOC_A)
    rev_1 = load_inventory(progress)[str(path)].source_rev

    path.unlink()
    with pytest.raises(RuntimeError, match="^refused_before_embedding: "):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == gen1 and _live_doc_ids(fake) == {DOC_A, TEXT_DOC}

    # Documented path through: retire explicitly; the refusal left no build to abandon.
    assert not publish_state_path(progress, ALIAS).exists()
    capsys.readouterr()
    flag = TEXT_DOC if retired == "whole" else f"{TEXT_DOC}@{rev_1}"
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", flag) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and _live_doc_ids(fake) == {DOC_A}
    assert _doc_points(fake, gen2, DOC_A) == pdf_points
    assert _doc_markers(fake, gen2, TEXT_DOC) == []
    assert _returned_lines(capsys)[0] == [], "the retiring run returns nothing"
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2, "the next ordinary run after the retirement is steady state"
    capsys.readouterr()

    (corpus / back).mkdir(exist_ok=True)
    back_path = _text_doc(corpus / back, TEXT_DOC, lines)
    assert _run_main(monkeypatch, corpus, progress, "--dry-run") == 0
    assert _returned_lines(capsys) == ([], {}), "a dry run makes nothing live"
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}, "a retired text document may return"
    assert set(lines) <= _stored_lines(fake, TEXT_DOC)
    assert _doc_points(fake, fake.aliases[ALIAS], DOC_A) == pdf_points
    returned, publish = _returned_lines(capsys)
    assert returned == [{"path": str(back_path), "doc_id": TEXT_DOC, "alias": ALIAS,
                         "physical": fake.aliases[ALIAS], "action": "retired_document_returned",
                         "level": "WARNING"}]
    assert publish["physical"] == fake.aliases[ALIAS] and publish["retired_returned"] == "1"

    # The next generation still serves it: not a return. The refresh builds and switches one.
    _text_doc(corpus / back, TEXT_DOC, _TEXT_LINES_1 if lines == _TEXT_LINES_2 else _TEXT_LINES_2)
    assert _run_main(monkeypatch, corpus, progress) == 0
    returned, publish = _returned_lines(capsys)
    assert returned == [] and publish["staging_mode"] and "retired_returned" not in publish, (
        "said once, by the generation that serves it again")


@pytest.mark.parametrize("after", [False, True], ids=["switch_fails", "stops_after_switch"])
def test_the_run_that_makes_returned_documents_live_says_so(tmp_path, monkeypatch, capsys, after):
    """A run that ingests returned documents and stops before its publication ends says nothing;
    the run that switches the alias, or finishes a switch made before a stop, names each one."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    docs = {TEXT_DOC: _TEXT_LINES_1, TEXT_DOC + "-B": _TEXT_LINES_2}
    for stem, lines in docs.items():
        _text_doc(corpus, stem, lines)
    assert _run_main(monkeypatch, corpus, progress) == 0
    for stem in docs:
        (corpus / f"{stem}.md").unlink()
    assert _run_main(monkeypatch, corpus, progress, *(f for stem in docs for f in ("--retire-doc", stem))) == 0
    retired_gen = fake.aliases[ALIAS]
    for stem, lines in docs.items():
        _text_doc(corpus, stem, lines)
    _build_doc_with_id(corpus, "doc_b", DOC_B)  # added in the same run, never retired: no return
    capsys.readouterr()

    _crash_at_cutover(monkeypatch, run_ingest, after=after)
    with pytest.raises(RuntimeError, match="interrupted cutover"):
        _run_main(monkeypatch, corpus, progress)
    assert (fake.aliases[ALIAS] != retired_gen) is after
    assert _returned_lines(capsys)[0] == [], "the stopped run's publication did not end"
    assert _run_main(monkeypatch, corpus, progress) == 0
    returned, publish = _returned_lines(capsys)
    assert [(line["doc_id"], line["physical"], line["level"]) for line in returned] == [
        (doc_id, fake.aliases[ALIAS], "WARNING") for doc_id in sorted(docs)]
    assert str(publish["retired_returned"]) == "2"
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _returned_lines(capsys)[0] == [], "once per generation going live"


@pytest.mark.parametrize("where", ["beside", "elsewhere"])
def test_a_text_document_and_a_pdf_with_one_stem_are_refused_before_any_write(tmp_path, monkeypatch, where):
    """The PDF here carries its own form number, so only the stems are equal."""
    from rosetta.ingest.run_ingest import TextPdfSameStemError

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    pdf_dir = corpus if where == "beside" else corpus / "converted"
    pdf_dir.mkdir(exist_ok=True)
    pdf = _build_doc_with_id(pdf_dir, TEXT_DOC, DOC_A)
    pdf_rel = pdf.relative_to(corpus).as_posix()
    message = (
        "text_pdf_same_stem: a text document (.md or .txt) and a PDF (.pdf) share a file stem "
        "(refusing before any delete/upsert):\n"
        f"  {TEXT_DOC}.md and {pdf_rel}.\n"
        "The stem is the text document's id, and a PDF converted from that text is the same "
        "document. Keep one of the two in the corpus: move the .md or .txt file out of the "
        "corpus to keep the PDF. To keep the text document, remove the .pdf and retire the "
        "PDF's document id in that run; when that id is the stem, the text file stays out of "
        "the corpus for that run and is placed again in a later one."
    )
    for extra in ((), ("--dry-run",), ("--reingest",)):
        with pytest.raises(TextPdfSameStemError) as refused:
            _run_main(monkeypatch, corpus, progress, *extra)
        assert str(refused.value) == message
        assert _nothing_written(fake, progress)

    pdf.unlink()
    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]
    assert _live_doc_ids(fake) == {TEXT_DOC}
    points = [(p.id, dict(p.payload or {})) for p in fake.collections[live]]
    _build_doc_with_id(pdf_dir, TEXT_DOC, DOC_A)
    with pytest.raises(TextPdfSameStemError):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == live
    assert [(p.id, dict(p.payload or {})) for p in fake.collections[live]] == points


def test_a_markdown_source_beside_its_published_pdf_is_refused_and_either_remedy_runs(tmp_path, monkeypatch):
    """The upgrade case: a PDF converted from a Markdown file and published under the file
    stem, with the source placed beside it. Each remedy the refusal names is followed by an
    ordinary run that publishes, and by a steady run after it. Keeping the text document
    under the PDF's id takes two runs: the id is retired with both files out of the corpus,
    then the text file is placed again."""
    import hashlib

    from scripts.make_synthetic_pdf import build_plain

    from rosetta.ingest.run_ingest import TextPdfSameStemError

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    pdf = build_plain(corpus / f"{TEXT_DOC}.pdf")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}, "a PDF without a form number is published under its stem"
    other_points = _doc_points(fake, fake.aliases[ALIAS], DOC_A)
    pdf_points = _doc_points(fake, fake.aliases[ALIAS], TEXT_DOC)
    outside = tmp_path / "sources"
    outside.mkdir()

    source = _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    with pytest.raises(TextPdfSameStemError):
        _run_main(monkeypatch, corpus, progress)
    source.rename(outside / source.name)  # keep the PDF
    live = fake.aliases[ALIAS]
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live and _doc_points(fake, live, TEXT_DOC) == pdf_points

    pdf.unlink()  # keep the text document: retire the id with both files out, then place it
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", TEXT_DOC) == 0
    assert _live_doc_ids(fake) == {DOC_A}
    (outside / source.name).rename(source)
    assert _run_main(monkeypatch, corpus, progress) == 0
    live = fake.aliases[ALIAS]
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}
    assert set(_TEXT_LINES_1) <= _stored_lines(fake, TEXT_DOC)
    text_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    assert {p["payload"]["sha256"] for p in _doc_points(fake, live, TEXT_DOC)} == {text_sha}
    assert _doc_points(fake, live, DOC_A) == other_points
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live


def test_two_text_documents_claiming_one_id_follow_the_revision_rules(tmp_path, monkeypatch):
    """Different bytes under one stem are the existing revision collision; equal bytes under
    two stems are two ids for one source revision. Both are refused before any write. Equal
    bytes under one stem collapse onto one document, like copies of a PDF."""
    from rosetta.ingest.identity import RevisionCollisionError
    from rosetta.ingest.run_ingest import TextSameBytesError

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    monkeypatch.setenv("INGEST_TEXT_TXT_ENABLED", "true")
    (corpus / "old").mkdir()
    _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    other = _text_doc(corpus / "old", TEXT_DOC, _TEXT_LINES_2)
    with pytest.raises(RevisionCollisionError):
        _run_main(monkeypatch, corpus, progress)
    assert _nothing_written(fake, progress)
    other.unlink()
    plain = _text_doc(corpus, TEXT_DOC, _TEXT_LINES_2, suffix=".txt")
    with pytest.raises(RevisionCollisionError):
        _run_main(monkeypatch, corpus, progress)
    assert _nothing_written(fake, progress)
    plain.unlink()
    renamed = _text_doc(corpus / "old", "SITE-NOHAL-GIBUY-1-COPY", _TEXT_LINES_1)
    with pytest.raises(TextSameBytesError) as refused:
        _run_main(monkeypatch, corpus, progress)
    assert str(refused.value) == (
        "text_same_bytes: text documents with different names hold the same bytes "
        "(refusing before any delete/upsert):\n"
        f"  {TEXT_DOC}.md and old/SITE-NOHAL-GIBUY-1-COPY.md.\n"
        "Each name is a document id and equal bytes can be stored once. Keep one of the "
        "files in the corpus."
    )
    assert _nothing_written(fake, progress)
    renamed.unlink()
    _text_doc(corpus / "old", TEXT_DOC, _TEXT_LINES_1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {TEXT_DOC}
    assert len(fake.alias_target_points(ALIAS)) == len({p.id for p in fake.alias_target_points(ALIAS)})


def test_which_text_files_join_a_pdf_corpus_is_the_operators_setting(tmp_path, monkeypatch, capsys):
    """Off: a PDF corpus with text files beside it runs as a PDF corpus. The default takes
    Markdown only, and a Markdown file whose name cannot be a document id refuses the run
    before it embeds or writes: the live generation stays, and the operator moves or renames
    the file, with no build to abandon. A note whose name can
    be a document id is not refused: it is published and citable like any document."""
    from rosetta.ingest.inventory import load_inventory
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    stray = corpus / "README.md"
    stray.write_text("# About this folder\n\nSTRAY-BODY-TOKEN\n", encoding="utf-8")
    _text_doc(corpus, "SITE-LISTING-1", _TEXT_LINES_2, suffix=".txt")
    monkeypatch.setenv("INGEST_TEXT_MD_ENABLED", "false")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    assert _live_doc_ids(fake) == {DOC_A}
    assert [Path(p).name for p in load_inventory(progress)] == ["doc_a.pdf"]
    pdf_points = _doc_points(fake, gen1, DOC_A)

    monkeypatch.delenv("INGEST_TEXT_MD_ENABLED")
    volume = _work_volume(progress)
    [line] = _early_refusal(monkeypatch, capsys, corpus, progress)  # plain text is not walked by default
    assert (line["path"], line["error_type"]) == (str(stray), "TextDocIdRefused")
    assert line["error"].startswith("text_doc_id_refused: ") and "STRAY-BODY-TOKEN" not in json.dumps(line)
    assert fake.aliases[ALIAS] == gen1 and _live_doc_ids(fake) == {DOC_A}
    assert _work_volume(progress) == volume and not publish_state_path(progress, ALIAS).exists()

    stray.unlink()
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen1, "the corpus is the published one again"
    _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}
    assert _doc_points(fake, fake.aliases[ALIAS], DOC_A) == pdf_points

    notes = corpus / "meeting-notes.md"
    notes.write_text("# Notes\n\nNOTE-BODY-TOKEN\n", encoding="utf-8")
    shouted = corpus / "NOTES-OLD.MD"  # the suffix in any letter case
    shouted.write_text("# Old\n\nOLD-BODY-TOKEN\n", encoding="utf-8")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC, "meeting-notes", "NOTES-OLD"}
    assert "NOTE-BODY-TOKEN" in _stored_lines(fake, "meeting-notes")
    assert "OLD-BODY-TOKEN" in _stored_lines(fake, "NOTES-OLD")
    notes.unlink()
    shouted.unlink()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", "meeting-notes", "--retire-doc", "NOTES-OLD") == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC}

    monkeypatch.setenv("INGEST_TEXT_TXT_ENABLED", "true")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, TEXT_DOC, "SITE-LISTING-1"}
    assert {(p.payload["title"], p.payload["heading_path"], p.payload["page_start"])
            for p in fake.alias_target_points(ALIAS) if p.payload["doc_id"] == "SITE-LISTING-1"} == {
        ("SITE-LISTING-1", "SITE-LISTING-1", 0)
    }


def test_the_retirement_check_reads_a_walked_text_document_by_its_own_reader(tmp_path, monkeypatch):
    """Retiring a text document that is still walked is refused; retiring the PDF beside it
    succeeds, and the check never hands the text file to the PDF library."""
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    pdf = _build_doc_with_id(corpus, "doc_a", DOC_A)
    _text_doc(corpus, TEXT_DOC, _TEXT_LINES_1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    text_points = _doc_points(fake, gen1, TEXT_DOC)
    with pytest.raises(RuntimeError, match="still present in the walked corpus"):
        _run_main(monkeypatch, corpus, progress, "--retire-doc", TEXT_DOC)
    assert fake.aliases[ALIAS] == gen1 and _live_doc_ids(fake) == {DOC_A, TEXT_DOC}

    pdf.unlink()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", DOC_A) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and _live_doc_ids(fake) == {TEXT_DOC}
    assert _doc_points(fake, gen2, TEXT_DOC) == text_points
    _assert_carried(fake, gen2, TEXT_DOC, gen1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2



# ------------------------------------- header block fields of a text document

_HDR_FIELDS = ("header_kind", "header_area", "header_audience", "header_owner", "header_status",
               "header_reviewed", "header_review_by", "header_source",
               "header_source_file", "header_source_sha256", "header_migrated", "text_kind")
_HDR_KEPT = "SITE-NOHAL-SHIKUM-2"


def _unified_doc(stem: str, *, owner: str, status: str, reviewed: str) -> bytes:
    """A document in the Word migration tool's unified form (its documented header block),
    several sections long."""
    lines = [
        f"# {_TEXT_TITLE}",
        f"Document: {stem}   Kind: procedure   Area: storage",
        f"Audience: operators   Owner: {owner}   Status: {status}",
        f"Reviewed: {reviewed}   Review by: 2027-05-30   Source: gibuy.docx, sha256 {'ab' * 32}, migrated 2026-12-08",
        "English title: Weekly backup",
        "English summary: Back up the orders database.",
        "",
    ]
    for n, line in enumerate((*_TEXT_LINES_1, *_TEXT_LINES_2), 1):
        lines += [f"## שלב {n}", "", line, ""]
    return ("\n".join(lines)).encode("utf-8")


def _hdr_expected(owner: str, status: str, reviewed: str) -> dict[str, str]:
    return dict(zip(_HDR_FIELDS, ("procedure", "storage", "operators", owner, status, reviewed, "2027-05-30",
                                  f"gibuy.docx, sha256 {'ab' * 32}, migrated 2026-12-08",
                                  "gibuy.docx", "ab" * 32, "2026-12-08", "markdown"), strict=True))


def _live_fields(fake: PublishFake, doc_id: str) -> list[dict]:
    return [{k: p.payload.get(k, "ABSENT") for k in _HDR_FIELDS}
            for p in fake.alias_target_points(ALIAS) if p.payload["doc_id"] == doc_id]


def test_a_changed_header_is_on_every_stored_chunk_after_the_next_run_and_retire_removes_it(
    tmp_path, monkeypatch, capfd
):
    marker = "MARKER-HDR-OWNER-4QZ"
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _pdf_library_sees_only_pdfs(monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    changed = corpus / f"{TEXT_DOC}.md"
    changed.write_bytes(_unified_doc(TEXT_DOC, owner=marker, status="current", reviewed="2026-11-30"))
    (corpus / f"{_HDR_KEPT}.md").write_bytes(_unified_doc(_HDR_KEPT, owner="day shift", status="current",
                                                          reviewed="2026-10-01"))
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_1 = fake.aliases[ALIAS]
    first = _live_fields(fake, TEXT_DOC)
    assert len(first) >= 3 and first == [_hdr_expected(marker, "current", "2026-11-30")] * len(first)
    kept = _live_fields(fake, _HDR_KEPT)
    assert len(kept) >= 3 and kept == [_hdr_expected("day shift", "current", "2026-10-01")] * len(kept)
    kept_points = _doc_points(fake, live_1, _HDR_KEPT)
    pdf_points = _doc_points(fake, live_1, DOC_A)
    assert pdf_points and not [k for p in pdf_points for k in p["payload"] if k.startswith(("header_", "text_kind"))]

    # The owner re-reviews the document: new status and review date, the same body.
    changed.write_bytes(_unified_doc(TEXT_DOC, owner=marker, status="superseded", reviewed="2026-12-08"))
    assert _run_main(monkeypatch, corpus, progress) == 0
    live_2 = fake.aliases[ALIAS]
    assert live_2 != live_1
    second = _live_fields(fake, TEXT_DOC)
    assert len(second) == len(first)
    assert second == [_hdr_expected(marker, "superseded", "2026-12-08")] * len(second), "no point keeps the old values"
    assert {(p.payload.get("header_english_title"), p.payload.get("header_english_summary"))
            for p in fake.alias_target_points(ALIAS) if p.payload["doc_id"] == TEXT_DOC} == {
        ("Weekly backup", "Back up the orders database.")}
    stored_lines = _stored_lines(fake, TEXT_DOC)
    assert f"Audience: operators   Owner: {marker}   Status: superseded" in stored_lines
    assert not [line for line in stored_lines if "Status: current" in line]
    assert _doc_points(fake, live_2, _HDR_KEPT) == kept_points
    assert _doc_points(fake, live_2, DOC_A) == pdf_points
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_2, "a second run is a no-op"

    changed.unlink()
    assert _run_main(monkeypatch, corpus, progress, "--retire-doc", TEXT_DOC) == 0
    live_3 = fake.aliases[ALIAS]
    assert _live_fields(fake, TEXT_DOC) == []
    assert not [p for p in fake.alias_target_points(ALIAS) if p.payload.get("header_owner") == marker]
    assert _doc_points(fake, live_3, _HDR_KEPT) == kept_points
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == live_3, "the next ordinary run after the retirement is a no-op"

    # No log line, printed line, inventory or state file carries a header value. The ingest
    # log handler writes JSON lines to standard error, which this captures.
    printed = capfd.readouterr()
    assert '"logger": "ingest"' in printed.err or '"logger":"ingest"' in printed.err, "the log lines were captured"
    assert marker not in printed.out + printed.err
    written = [f for f in tmp_path.rglob("*") if f.is_file() and corpus not in f.parents]
    assert [f.name for f in written if TEXT_DOC.encode() in f.read_bytes()], "the scan reads what the runs wrote"
    assert not [f.name for f in written if marker.encode() in f.read_bytes()]



# ------------------------------------------------- dense quantization of a new generation
_INT8 = models.ScalarQuantization(scalar=models.ScalarQuantizationConfig(
    type=models.ScalarType.INT8, quantile=0.99, always_ram=True))
_BITS4 = models.TurboQuantization(turbo=models.TurboQuantQuantizationConfig(
    bits=models.TurboQuantBitSize.BITS4, always_ram=True))


class _QuantizationFake(PublishFake):
    """Reports each collection's dense quantization as it was created, as the server does,
    and records every update_collection call (none may re-quantize a collection)."""

    def __init__(self):
        super().__init__()
        self.quantization: dict[str, object] = {}
        self.updates: list[dict] = []

    def create_collection(self, name, **kwargs):
        self.quantization[name] = kwargs["vectors_config"]["dense"].quantization_config
        return super().create_collection(name, **kwargs)

    def get_collection(self, name):
        info = super().get_collection(name)
        info.config.params.vectors["dense"].quantization_config = self.quantization.get(self._physical(name))
        return info

    def update_collection(self, name, **k):
        self.updates.append({"collection": name, **k})
        return super().update_collection(name, **k)


def _quantization_lines(capsys) -> list[dict]:
    """The run's dense_quantization log lines since the last read, without the stamp fields."""
    rows = []
    for line in capsys.readouterr().err.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("action") == "dense_quantization":
            rows.append({k: v for k, v in row.items() if k not in ("ts", "level", "logger")})
    return rows


@pytest.mark.parametrize("form,expected", [("scalar_int8", _INT8), ("turboquant_bits4", _BITS4)])
def test_clone_creates_the_copy_in_the_given_dense_quantization(form, expected):
    """Whatever the source's form: the copy gets the one it is given, with the same points."""
    from rosetta.ingest.qdrant_io import clone_collection

    fake = _RecordingTopologyFake(1, 1)
    live = _seed_live_pair(fake)
    before = _point_records(fake, live)
    clone_collection(fake, _settings(), live, "mainframe_manuals__genNEW", quantization=form)
    assert fake.created["mainframe_manuals__genNEW"]["vectors_config"]["dense"].quantization_config == expected
    assert _point_records(fake, "mainframe_manuals__genNEW") == before
    clone_collection(fake, _settings(), live, "mainframe_manuals__genCTL")
    assert fake.created["mainframe_manuals__genCTL"]["vectors_config"]["dense"].quantization_config == _INT8


def test_a_steady_run_builds_the_selected_dense_quantization_by_clone_and_carry(tmp_path, monkeypatch, capsys):
    """The key is read when a generation is created. An unchanged corpus whose live
    generation has the other form gets a new generation in the selected form, carried from
    live with nothing parsed or embedded, and live itself is never re-quantized; the next
    run is steady again, and setting the key back goes back the same way."""
    monkeypatch.delenv("DENSE_QUANTIZATION", raising=False)
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch, store=_QuantizationFake)
    gen1 = fake.aliases[ALIAS]
    assert fake.quantization[gen1] == _INT8 and fake.quantization[gen1 + "__completions"] == _INT8
    parsed = _capture_parses(monkeypatch)
    points1 = {d: _doc_points(fake, gen1, d) for d in (DOC_A, DOC_B)}

    _quantization_lines(capsys)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen1, "the default key against an INT8 live is the steady path, as on main"
    assert _quantization_lines(capsys) == [{"action": "dense_quantization", "alias": ALIAS, "live": gen1,
                                            "live_form": "scalar_int8", "selected": "scalar_int8"}]

    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == []
    assert fake.quantization[gen2] == _BITS4 and fake.quantization[gen2 + "__completions"] == _INT8
    assert fake.quantization[gen1] == _INT8 and gen1 in fake.collections
    assert not any("vectors_config" in update or "quantization_config" in update for update in fake.updates)
    for doc in (DOC_A, DOC_B):
        assert _doc_points(fake, gen2, doc) == points1[doc]
        _assert_carried(fake, gen2, doc, gen1)
    assert _quantization_lines(capsys) == [
        {"action": "dense_quantization", "alias": ALIAS, "live": gen1, "live_form": "scalar_int8",
         "selected": "turboquant_bits4"},
        {"action": "dense_quantization", "alias": ALIAS, "published": gen2, "form": "turboquant_bits4",
         "selected": "turboquant_bits4"},
    ]

    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2 and parsed == []

    monkeypatch.setenv("DENSE_QUANTIZATION", "scalar_int8")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, gen2) and parsed == [] and fake.quantization[gen3] == _INT8
    for doc in (DOC_A, DOC_B):
        assert _doc_points(fake, gen3, doc) == points1[doc]
        _assert_carried(fake, gen3, doc, gen2)


def test_an_unknown_live_form_never_starts_a_build(tmp_path, monkeypatch, capsys):
    """A live config that reports no recognised form (here: none at all) keeps the steady
    path under any key; only a known, different form builds."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    parsed = _capture_parses(monkeypatch)
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    _quantization_lines(capsys)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen1 and parsed == [] and _gen_collections(fake) == [gen1]
    assert _quantization_lines(capsys) == [{"action": "dense_quantization", "alias": ALIAS, "live": gen1,
                                            "live_form": "unknown", "selected": "turboquant_bits4"}]



def test_with_carry_off_a_key_only_build_re_embeds_every_document(tmp_path, monkeypatch):
    """Carry has its own conditions (a sealed live, among others). When one fails, the build the
    key starts parses and embeds every document."""
    from rosetta.ingest import run_ingest

    monkeypatch.delenv("DENSE_QUANTIZATION", raising=False)
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch, store=_QuantizationFake)
    gen1 = fake.aliases[ALIAS]
    parsed = _capture_parses(monkeypatch)
    monkeypatch.setattr(run_ingest, "sealed_content", lambda *a, **k: None)
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and fake.quantization[gen2] == _BITS4
    assert sorted(parsed) == ["doc_a", "doc_b"]
    assert all(m.get("carried_from") is None for d in (DOC_A, DOC_B) for m in _doc_markers(fake, gen2, d))


def test_a_recorded_build_finishes_in_its_own_form_and_the_next_run_builds_the_key(tmp_path, monkeypatch, capsys):
    """The key changes while a build is recorded but not yet swapped: the resumed build keeps
    the form it was created with and says so; the next run builds the selected form."""
    monkeypatch.delenv("DENSE_QUANTIZATION", raising=False)
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch, store=_QuantizationFake)
    gen1 = fake.aliases[ALIAS]
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    fake.fail_swap = "raise"
    with pytest.raises(RuntimeError, match="injected swap failure"):
        _run_main(monkeypatch, corpus, progress)
    assert fake.aliases[ALIAS] == gen1
    fake.fail_swap = None
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    _quantization_lines(capsys)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and fake.quantization[gen2] == _INT8
    assert _quantization_lines(capsys)[-1] == {"action": "dense_quantization", "alias": ALIAS, "published": gen2,
                                              "form": "scalar_int8", "selected": "turboquant_bits4"}
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, gen2) and fake.quantization[gen3] == _BITS4 and parsed == []



# ----------------------- what a publish run builds: the extraction rules, the forced record, the key
# docs/ingest.md, "What a publish run builds": a recorded build first, then a spent --reingest,
# then a live of other inputs (extraction rules among them), and only over a live of these inputs
# the dense quantization key.

_OLD_RULES = "0123456789abcdef"
# The vectors of every collection a run creates with the key unset, as the pinned client sends
# them: the INT8 request from before the key existed. A literal, so the default cannot drift.
_INT8_VECTORS_256 = (
    '{"vectors":{"dense":{"size":256,"distance":"Cosine","hnsw_config":{"m":16,"ef_construct":128},'
    '"quantization_config":{"scalar":{"type":"int8","quantile":0.99,"always_ram":true}},"on_disk":true}},'
    '"sparse_vectors":{"bm25":{"index":{"on_disk":true},"modifier":"idf"},'
    '"bm25_headings":{"index":{"on_disk":true},"modifier":"idf"}}}'
)


class _CreateRecordingFake(_QuantizationFake):
    def __init__(self):
        super().__init__()
        self.creates: list[tuple[str, dict]] = []

    def create_collection(self, name, **kwargs):
        self.creates.append((name, kwargs))
        return super().create_collection(name, **kwargs)


def _vectors_body(kwargs: dict) -> str:
    from qdrant_client.http.api.collections_api import jsonable_encoder

    return jsonable_encoder(models.CreateCollection(
        vectors=kwargs["vectors_config"], sparse_vectors=kwargs["sparse_vectors_config"]))


def _rules(monkeypatch, version: str | None) -> None:
    """None: this tree's extraction rules; a value: an earlier release's, as its builds record."""
    from rosetta.ingest import qdrant_io, rules_version, run_ingest

    current = rules_version.extraction_rules_version
    monkeypatch.setattr(run_ingest, "extraction_rules_version", current if version is None else (lambda: version))
    monkeypatch.setattr(qdrant_io, "extraction_rules_version", current if version is None else (lambda: version))


def _published_under_old_rules(tmp_path, monkeypatch):
    """An INT8 generation an earlier release built under other extraction rules, serving."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch, store=_QuantizationFake, rules=_OLD_RULES)
    gen_a = fake.aliases[ALIAS]
    assert fake.quantization[gen_a] == _INT8
    return fake, corpus, progress, gen_a


_WRITES = ("create_collection", "delete_collection", "upsert", "delete", "set_payload", "overwrite_payload",
           "delete_payload", "create_payload_index", "delete_payload_index", "update_collection",
           "update_collection_aliases", "create_snapshot", "delete_snapshot", "recover_snapshot",
           "batch_update_points", "update_vectors")


def _counting_writes(monkeypatch, fake) -> list[str]:
    """Every write call the store receives from now on, by method name."""
    calls: list[str] = []
    for name in _WRITES:
        method = getattr(fake, name, None)
        if method is None:
            continue

        def counted(*args, _name=name, _method=method, **kwargs):
            calls.append(_name)
            return _method(*args, **kwargs)

        monkeypatch.setattr(fake, name, counted)
    return calls


def _store_state(fake) -> dict:
    """Everything the store holds: each collection's points, the aliases, the forms."""
    return {"collections": {n: repr(v) for n, v in sorted(fake.collections.items())},
            "aliases": dict(sorted(fake.aliases.items())),
            "forms": repr(sorted((getattr(fake, "quantization", None) or {}).items()))}


def _work_volume(progress: Path) -> dict[str, bytes]:
    """Every file beside the inventory (the ingest-work volume): inventory, publish state,
    forced record, locks."""
    return {p.name: p.read_bytes() for p in sorted(progress.parent.iterdir()) if p.is_file()}


def _all_markers(fake: PublishFake, physical: str) -> list[dict]:
    return [m for d in (DOC_A, DOC_B, DOC_C) for m in _doc_markers(fake, physical, d)]


def test_with_the_key_unset_every_collection_a_run_creates_is_the_int8_one(tmp_path, monkeypatch):
    """A first build, the clone a changed corpus starts, a --reingest repair clone and a held
    build with its short step: each create request carries the INT8 vectors it carried before
    the key existed, control collections included."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch, store=_CreateRecordingFake)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert _run_main(monkeypatch, corpus, progress) == 0
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    data = [name for name, _ in fake.creates if "__gen" in name and not name.endswith("__completions")]
    assert len(data) == 4, "a first build and three clones"
    assert len(fake.creates) == 8
    assert [_vectors_body(kwargs) for _, kwargs in fake.creates] == [_INT8_VECTORS_256] * 8


@pytest.mark.parametrize("key", ["scalar_int8", "turboquant_bits4"])
def test_over_a_live_of_other_extraction_rules_the_key_starts_no_build_and_carries_nothing(
        tmp_path, monkeypatch, capsys, key):
    """The extraction-rules decision comes before the key, and before any write: a live generation an earlier
    release built is never live of this release's inputs, so a key that differs from its form
    starts nothing there. The ordinary run is refused exactly as with the key unset, with
    nothing parsed and the alias where it was; --reingest then builds ONE generation, in the
    key's form, re-embedding every document and carrying nothing from the other rules'
    generation; the runs after it build nothing."""
    from rosetta.ingest.rules_version import extraction_rules_version

    refusals = []
    for name, selected in (("unset", None), ("key", key)):
        fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path / name, monkeypatch)
        if selected is None:
            monkeypatch.delenv("DENSE_QUANTIZATION", raising=False)
        else:
            monkeypatch.setenv("DENSE_QUANTIZATION", selected)
        parsed = _capture_parses(monkeypatch)
        _quantization_lines(capsys)
        before, writes = _store_state(fake), _counting_writes(monkeypatch, fake)
        with pytest.raises(RuntimeError, match="extraction-rules mismatch") as refused:
            _run_main(monkeypatch, corpus, progress)
        refusals.append(str(refused.value))
        # The rules decision is made before any write, key or no key: no clone at all, no
        # publish state, and the key's form is never even read.
        assert parsed == [] and writes == [] and _store_state(fake) == before
        assert _gen_collections(fake) == [gen_a] and _quantization_lines(capsys) == []
    assert refusals[0] == refusals[1] == (
        f"extraction-rules mismatch: collection {ALIAS!r} holds payloads extracted under rules "
        f"{_OLD_RULES!r}, this tree computes {extraction_rules_version()!r}. Re-ingest required: "
        "re-run with --reingest to re-extract every doc (never serve mixed-rule payloads).")

    builds = _counting_builds(monkeypatch)
    updated = len(fake.updates)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    gen_b = fake.aliases[ALIAS]
    assert gen_b != gen_a and builds == [gen_b]
    assert fake.quantization[gen_b] == (_BITS4 if key == "turboquant_bits4" else _INT8)
    assert sorted(parsed) == ["doc_a", "doc_b"]
    assert [m.get("carried_from") for m in _all_markers(fake, gen_b)] == [None, None]
    # Live is never changed in place: the only collection updates are the new build's own.
    assert fake.quantization[gen_a] == _INT8 and {u["collection"] for u in fake.updates[updated:]} == {gen_b}
    names = sorted(fake.collections)
    for extra in (("--reingest",), ()):
        assert _run_main(monkeypatch, corpus, progress, *extra) == 0
        assert fake.aliases[ALIAS] == gen_b and builds == [gen_b] and sorted(fake.collections) == names
    assert _gen_collections(fake) == sorted([gen_a, gen_b])


def test_a_refused_run_over_other_rules_leaves_store_and_work_volume_as_found(tmp_path, monkeypatch):
    """An ordinary run of this release over the earlier release's generation is refused
    before any write: the store and the ingest-work volume are byte for byte as they were,
    so the earlier release's own ordinary ingest runs afterwards and publishes as usual."""
    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    store, volume = _store_state(fake), _work_volume(progress)
    writes = _counting_writes(monkeypatch, fake)
    with pytest.raises(RuntimeError, match="extraction-rules mismatch"):
        _run_main(monkeypatch, corpus, progress)
    assert writes == [] and _store_state(fake) == store and _work_volume(progress) == volume

    _rules(monkeypatch, _OLD_RULES)
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen_a2 = fake.aliases[ALIAS]
    assert gen_a2 != gen_a and parsed == ["doc_c"]
    assert _live_doc_ids(fake) == {DOC_A, DOC_B, DOC_C}


def test_a_copy_left_by_an_earlier_refused_run_becomes_the_upgrades_generation(tmp_path, monkeypatch):
    """A site's ingest-work may hold what an ordinary run refused AFTER its writes left (a
    publish state naming a copy of live, built before the refusal moved ahead of them): the
    upgrade's own --reingest resumes that recorded copy, re-embeds into it and publishes it,
    with no other collection created and the state cleared."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    real = run_ingest.stored_rules_version
    # The earlier order: the live generation's rules were not read before the copy.
    monkeypatch.setattr(run_ingest, "stored_rules_version",
                        lambda client, s: None if s.qdrant_collection == gen_a else real(client, s))
    with pytest.raises(RuntimeError, match="extraction-rules mismatch"):
        _run_main(monkeypatch, corpus, progress)
    monkeypatch.setattr(run_ingest, "stored_rules_version", real)
    state = json.loads(publish_state_path(progress, ALIAS).read_text())
    left = state["staging"]
    assert _gen_collections(fake) == sorted([gen_a, left])

    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] == left and sorted(parsed) == ["doc_a", "doc_b"]
    assert _gen_collections(fake) == sorted([gen_a, left])
    assert not publish_state_path(progress, ALIAS).exists()


def _points_written(monkeypatch, fake) -> dict[str, int]:
    """Points each collection receives through upsert from now on, by physical name."""
    written: dict[str, int] = {}
    real = fake.upsert

    def upsert(collection, *, points, wait=True):
        name = fake._physical(collection)
        written[name] = written.get(name, 0) + len(points)
        return real(collection, points=points, wait=wait)

    monkeypatch.setattr(fake, "upsert", upsert)
    return written


def _rebuild_copy_lines(err: str) -> list[dict]:
    records = [json.loads(line) for line in err.splitlines() if line.startswith("{")]
    return [{k: v for k, v in r.items() if k not in ("ts", "level", "logger")}
            for r in records if r.get("action") == "rebuild_copy"]


def test_a_rebuild_over_other_extraction_rules_writes_only_its_own_points(tmp_path, monkeypatch, capsys):
    """A --reingest over a generation built under other extraction rules re-embeds every
    document, so it copies none of live's points: the staging receives each of its points once,
    the copy stage and one line say so, live stays as it was, and the next ordinary run writes
    nothing."""
    from rosetta.ingest.rules_version import extraction_rules_version

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    served = repr(fake.collections[gen_a])
    written = _points_written(monkeypatch, fake)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    err = capsys.readouterr().err
    gen_b = fake.aliases[ALIAS]
    assert gen_b != gen_a and repr(fake.collections[gen_a]) == served
    assert written[gen_b] == len(fake.collections[gen_b]) == len(fake.collections[gen_a])
    assert {p.payload["rules_v"] for p in fake.collections[gen_b]} == {extraction_rules_version()}
    [copy] = [stage for stage in _stage_lines(err)[0] if stage["stage"] == "copy"]
    assert copy["mode"] == "uncopied"
    assert _rebuild_copy_lines(err) == [
        {"action": "rebuild_copy", "staging": gen_b, "live": gen_a, "result": "skipped",
         "points": len(fake.collections[gen_a])}]

    calls = _counting_writes(monkeypatch, fake)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert calls == [] and fake.aliases[ALIAS] == gen_b


@pytest.mark.parametrize("case", ["in_one_run", "after_a_run_stopped_with_the_staging_empty",
                                  "its_marker_bound_to_another_generation", "moved_to_another_folder", "retired"])
def test_a_rebuild_over_other_rules_publishes_without_a_served_document_only_when_it_is_retired(
        tmp_path, monkeypatch, capsys, case):
    """Live serves two documents and the corpus holds one, or holds the other in a folder that
    gives it other labels: the rebuild refuses before it embeds or writes, run after run, also
    when an earlier attempt died with its staging still empty and when live's marker of the
    missing document names another generation, and live keeps serving both. The check at the end
    refuses the same runs. With the missing document retired the rebuild publishes without it,
    and with the moved one's old entry retired it publishes the moved one."""
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    if case == "its_marker_bound_to_another_generation":
        for marker in fake.collections[f"{gen_a}__completions"]:
            if (marker.payload or {}).get("doc_id") == DOC_B:
                marker.payload["target_collection"] = f"{ALIAS}__gen_earlier"
    served = repr(fake.collections[gen_a])
    if case == "moved_to_another_folder":
        moved = corpus / "ibm" / "zos" / "3.0" / "doc_b.pdf"
        moved.parent.mkdir(parents=True)
        (corpus / "doc_b.pdf").rename(moved)
    else:
        (corpus / "doc_b.pdf").unlink()
    if case == "retired":
        assert _run_main(monkeypatch, corpus, progress, "--reingest", "--retire-doc", DOC_B) == 0
        assert fake.aliases[ALIAS] != gen_a and _live_doc_ids(fake) == {DOC_A}
        return
    if case == "after_a_run_stopped_with_the_staging_empty":
        with monkeypatch.context() as patched:
            _end_checks_only(patched)
            _crash_in_copy(patched, fake, kind="data", keep="none")
            with pytest.raises(KeyboardInterrupt):
                _run_main(monkeypatch, corpus, progress, "--reingest")
    store, volume = _store_state(fake), _work_volume(progress)
    [line] = _early_refusal(monkeypatch, capsys, corpus, progress, "--reingest")
    assert _store_state(fake) == store and _work_volume(progress) == volume
    if case == "moved_to_another_folder":
        assert (line["reason"], line["path"]) == ("other_labels", str(moved))
        named = line["do"].partition("INGEST_RETIRE_DOCS=")[2].strip("'")
        assert _run_main(monkeypatch, corpus, progress, "--reingest", "--retire-doc", named) == 0
        assert _live_doc_ids(fake) == {DOC_A, DOC_B}
        assert {p.payload["version"] for p in fake.alias_target_points(ALIAS)
                if p.payload["doc_id"] == DOC_B} == {"3.0"}
        return
    assert (line["reason"], line["doc_id"]) == ("not_in_folder", DOC_B)
    with monkeypatch.context() as patched:
        _end_checks_only(patched)
        for _ in range(2):
            with pytest.raises(RuntimeError, match=r"1 completion marker\(s\) remain under another contract"):
                _run_main(patched, corpus, progress, "--reingest")
            assert fake.aliases[ALIAS] == gen_a and repr(fake.collections[gen_a]) == served
    # Resumed, with the first document already replaced in the staging: still said at the start.
    assert publish_state_path(progress, ALIAS).exists()
    [line] = _early_refusal(monkeypatch, capsys, corpus, progress, "--reingest")
    assert (line["reason"], line["doc_id"]) == ("not_in_folder", DOC_B)


def test_a_run_that_could_never_be_published_names_every_reason_at_once(tmp_path, monkeypatch, capsys):
    """One refused run is enough to correct all: served documents that are gone, a file that
    does not open, one over a bound and a peer list too short for the replicas are each named,
    nothing is written, and once they are corrected the same command publishes. The library's
    own text about the file stays out of the log. With most served documents gone, the folder's
    mount comes before anything else."""
    from rosetta.ingest.early_refusal import many_missing
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    served = {corpus / name: (corpus / name).read_bytes() for name in ("doc_a.pdf", "doc_b.pdf")}
    for path in served:
        path.unlink()
    (corpus / "broken.pdf").write_bytes(b"%PDF-1.4 not a document")
    large = _build_doc_with_id(corpus, "doc_c", DOC_C)
    monkeypatch.setenv("INGEST_MAX_DOC_PAGES", "1")
    policy = {"QDRANT_SHARD_NUMBER": "6", "QDRANT_REPLICATION_FACTOR": "3", "QDRANT_WRITE_CONSISTENCY_FACTOR": "2",
              "QDRANT_PEER_URLS": "http://q0:6333,http://q1:6333"}
    for key, value in policy.items():
        monkeypatch.setenv(key, value)
    store, volume = _store_state(fake), _work_volume(progress)
    lines = _early_refusal(monkeypatch, capsys, corpus, progress)
    assert [(line["reason"], line.get("path") or line.get("doc_id"), line.get("error_type")) for line in lines] == [
        ("settings", None, None),
        ("file_refused", str(corpus / "broken.pdf"), "FileDataError"),
        ("file_refused", str(large), "DocumentTooLarge"),
        ("not_in_folder", DOC_A, None),
        ("not_in_folder", DOC_B, None),
    ]
    assert lines[1] == {
        "reason": "file_refused", "path": str(corpus / "broken.pdf"), "error_type": "FileDataError",
        "do": "run the same ingest again first; if it names this file again, replace the file, or take the file out "
              "of the folder (and retire its document if it is served)"}
    assert all(line["do"].startswith("first check that the document folder is mounted and complete; then put the "
                                     "stored file back, or retire ") for line in lines[3:])
    assert [many_missing(*case) for case in ((1, 2), (2, 3), (9, 700), (10, 700))] == [False, True, False, True]
    assert lines[0]["error"] == "QDRANT_PEER_URLS names 2 peer(s) and replication_factor is 3"
    assert lines[2]["error"].startswith("document exceeds ingest bound: pages ")
    assert _store_state(fake) == store and _work_volume(progress) == volume
    assert not publish_state_path(progress, ALIAS).exists()

    for key in (*policy, "INGEST_MAX_DOC_PAGES"):
        monkeypatch.delenv(key)
    (corpus / "broken.pdf").unlink()
    for path, data in served.items():
        path.write_bytes(data)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, DOC_B, DOC_C}


def test_a_retirement_the_ingest_command_would_refuse_is_not_printed():
    """A label can hold what INGEST_RETIRE_DOCS cannot carry. The line then names no such value but
    the way that works: the revision from Check S, the whole document, or only the file."""
    from rosetta.ingest.early_refusal import _retirement
    from rosetta.ingest.identity import source_rev_key

    def said(product: str, doc_id: str = DOC_B) -> list[str]:
        text = _retirement(doc_id, source_rev_key("ibm", product, "2.5", "b" * 64), approved=True)
        return re.findall(r"INGEST_RETIRE_DOCS=(\S+)", text)

    assert said("zos") == [f"'{DOC_B}@ibm|zos|2.5|{'b' * 64}'"]
    assert said("prüfung") == ["'<document"]
    assert [said(label) for label in ("a, b", "a|b", "a*", "what?", "o'neil")] == [[f"'{DOC_B}'"]] * 5
    assert [said("zos", doc_id) for doc_id in ("A,B", "A@B", "A__B__C")] == [[]] * 3


def test_a_resumed_build_is_judged_by_what_its_staging_still_holds(tmp_path, monkeypatch):
    """A path took over another path's old bytes and then changed: the first attempt deletes
    that revision from the staging and dies. The records name it under both paths then, so no
    lineage covers it any more, but the staging does not hold it: the resumed run is not
    refused and publishes."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    first = corpus / "doc_a.pdf"
    _make_manual(first, doc_id=DOC_A, title="First Edition")
    old_bytes = first.read_bytes()
    assert _run_main(monkeypatch, corpus, progress) == 0
    second = corpus / "doc_z.pdf"
    second.write_bytes(old_bytes)
    _make_manual(first, doc_id=DOC_B, title="Second Edition")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, DOC_B}

    _make_manual(second, doc_id=DOC_A, title="Third Edition")
    with monkeypatch.context() as patched:
        _crash_before(patched, run_ingest, "verify_staging_distribution")
        with pytest.raises(KeyboardInterrupt):
            _run_main(patched, corpus, progress)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, DOC_B}
    assert "First Edition" not in {p.payload["title"] for p in fake.alias_target_points(ALIAS)}


@pytest.mark.parametrize(("damage", "reason", "refusal"), [
    ("unmarked_point", "unmarked_point", "unmarked residue"),
    ("unmarked_revision_of_a_marked_document", "unmarked_point", "unmarked residue"),
    ("unmarked_point_past_the_first_page_read", "unmarked_point", "unmarked residue"),
    ("point_without_revision", "point_without_revision", None),
    ("point_without_rules_version", "point_without_rules_version", "predates extraction-rules versioning"),
])
def test_a_rebuild_over_other_rules_copies_a_live_generation_it_cannot_account_for(
        tmp_path, monkeypatch, capsys, damage, reason, refusal):
    """A live point the rebuild would not replace by itself (no marker for its document and
    revision, also when its document has a marker for another revision and wherever in the
    read of live the point comes; no revision; no rules version) is copied with the rest as
    before, one line naming why, and the build refuses it as it did: nothing is published."""
    import uuid as uuid_mod

    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    points = fake.collections[gen_a]
    first = points[0]
    if damage.startswith("unmarked_"):
        if damage == "unmarked_point_past_the_first_page_read":
            monkeypatch.setenv("INGEST_SCAN_PAGE_SIZE", "100")
            assert len(points) < 100
            points.extend(models.PointStruct(id=str(uuid_mod.UUID(int=1000 + n)), vector=first.vector,
                                             payload=dict(first.payload)) for n in range(100))
        stray = "SA99-0000-00" if damage != "unmarked_revision_of_a_marked_document" else first.payload["doc_id"]
        points.append(models.PointStruct(
            id=str(uuid_mod.UUID(int=7)), vector=first.vector,
            payload={**first.payload, "doc_id": stray, "sha256": "f" * 64,
                     "source_rev": "ibm|zos|9|" + "f" * 64}))
    elif damage == "point_without_revision":
        points.append(models.PointStruct(
            id=str(uuid_mod.UUID(int=8)), vector=first.vector,
            payload={k: v for k, v in first.payload.items() if k != "source_rev"}))
    else:
        del first.payload["rules_v"]
    served = len(points)
    written = _points_written(monkeypatch, fake)
    capsys.readouterr()
    if refusal is None:
        assert _run_main(monkeypatch, corpus, progress, "--reingest") == 1
    else:
        with pytest.raises(RuntimeError, match=refusal):
            _run_main(monkeypatch, corpus, progress, "--reingest")
    [line] = _rebuild_copy_lines(capsys.readouterr().err)
    assert (line["result"], line["reason"]) == ("copied", reason)
    assert fake.aliases[ALIAS] == gen_a and written[line["staging"]] >= served
    record = json.loads(publish_state_path(progress, ALIAS).read_text())
    # A copied staging is never recorded as uncopied; its version follows the record's other
    # guard field alone (the optimizer value, while the staging's optimizers are off).
    assert "uncopied" not in record and record["version"] == (3 if "deferred_optimizers" in record else 2)


@pytest.mark.parametrize("stopped", ["in_its_first_write", "between_its_seal_and_the_record"])
def test_a_rebuild_that_copies_nothing_says_so_in_its_record_from_before_the_staging_until_the_seal(
        tmp_path, monkeypatch, stopped):
    """An earlier release takes every staging for a copy of live, so the record of a staging
    created without one is written in the version that release refuses before the staging
    exists, and every rewrite keeps it, also in the run after one that died. Sealed, the
    candidate is complete and no release rewrites it: the record is the ordinary one again
    while the candidate is held, also when the run that sealed it died before saying so. The
    ordinary build after the switch is recorded as before."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    path = publish_state_path(progress, ALIAS)

    def marks() -> tuple[int, object]:
        record = json.loads(path.read_text())
        return record["version"], record.get("uncopied")

    at_creation: dict[str, tuple[int, object]] = {}
    real = fake.create_collection

    def create_collection(name, **kwargs):
        at_creation[name] = marks()
        return real(name, **kwargs)

    monkeypatch.setattr(fake, "create_collection", create_collection)
    with monkeypatch.context() as patched:
        if stopped == "in_its_first_write":
            _crash_in_copy(patched, fake, kind="data", keep="none")
        else:
            _crash_before(patched, run_ingest, "verify_publication_receipt")
        with pytest.raises(KeyboardInterrupt):
            _run_main(monkeypatch, corpus, progress, "--reingest")
    staging = json.loads(path.read_text())["staging"]
    assert at_creation == {staging: (3, True), f"{staging}__completions": (3, True)}
    assert marks() == (3, True)

    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    if stopped == "in_its_first_write":
        with monkeypatch.context() as patched:
            _crash_before(patched, run_ingest, "write_publication_metadata")
            with pytest.raises(KeyboardInterrupt):
                _run_main(monkeypatch, corpus, progress, "--reingest")
        assert marks() == (3, True), "a resumed run keeps the field until it seals"
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] == gen_a and marks() == (2, None)
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] == staging and not path.exists()

    at_creation.clear()
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    # Never `uncopied` again; the version is 3 only while the record holds the optimizer value.
    assert at_creation and {uncopied for _, uncopied in at_creation.values()} == {None}
    assert at_creation[fake.aliases[ALIAS]] == (2, None)


@pytest.mark.parametrize("copied", [False, True], ids=["uncopied", "copied"])
def test_a_rebuild_over_other_rules_publishes_a_revision_live_holds_under_another_document_id(
        tmp_path, monkeypatch, copied):
    """The earlier rules read another document id from the same bytes, and cut a chunk this
    build no longer makes: the rebuild replaces that revision under every id it was stored
    under, so neither the marker nor the chunk left there holds the publication back after
    every document was embedded, whether or not the staging started as a copy of live."""
    from rosetta.ingest import publish

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    for record in [*fake.collections[gen_a], *fake.collections[f"{gen_a}__completions"]]:
        if (record.payload or {}).get("doc_id") == DOC_B:
            record.payload["doc_id"] = "SA22-9999-01"
    old = next(p for p in fake.collections[gen_a] if p.payload["doc_id"] == "SA22-9999-01")
    fake.collections[gen_a].append(models.PointStruct(
        id="00000000-0000-0000-0000-000000000009", vector=old.vector, payload=dict(old.payload)))
    if copied:
        monkeypatch.setattr(publish.RebuildCopy, "needed", lambda self: True)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] != gen_a and _live_doc_ids(fake) == {DOC_A, DOC_B}


def test_with_the_server_side_copy_key_a_rebuild_over_other_rules_asks_no_peer_for_a_copy(tmp_path, monkeypatch):
    """The server-side copy replaces the copy of live's points; a rebuild that copies none
    sends no recover call and leaves no mark."""
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    cluster = _copy_cluster(monkeypatch, fake, progress)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert cluster.calls == [] and fake.aliases[ALIAS] != gen_a
    assert not publish_state_path(progress, ALIAS).exists()


def test_a_marked_server_side_copy_an_earlier_release_left_is_proven_then_rebuilt_like_a_clean_rebuild(
        tmp_path, monkeypatch):
    """An earlier release copied live's points before it re-embedded, here by the server-side
    copy, and died in a recover call; it did so with fewer shards than peers too. This release's
    --reingest repeats and proves the marked copy before it touches the staging, then publishes the
    content a rebuild that copied nothing publishes."""
    from rosetta.ingest import publish

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    reference = _run_on_a_copy(tmp_path, monkeypatch, fake, corpus, progress, "--reingest")
    assert reference["outcome"] == 0
    cluster = _copy_cluster(monkeypatch, fake, progress)
    cluster.fault = lambda peer, shard: "kill" if (peer, shard) == (2, 1) else None
    with monkeypatch.context() as patched:
        patched.setattr(publish.RebuildCopy, "needed", lambda self: True)  # the earlier release always copied
        with pytest.raises(KeyboardInterrupt):
            _run_main(monkeypatch, corpus, progress, "--reingest")
    staging = json.loads(cluster.state_path.read_text())["staging"]
    assert cluster.mark() == "started" and len(fake.collections[staging]) == len(fake.collections[gen_a])
    cluster.fault = lambda peer, shard: None
    cluster.calls.clear()
    cluster.SHARDS = 2

    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert sorted(cluster.pairs()) == cluster.every_pair()
    assert fake.aliases[ALIAS] == staging and _published_content(fake) == reference["content"]


def test_going_back_a_refused_run_then_forward_leaves_no_dead_end(tmp_path, monkeypatch):
    """A publishes; this release re-embeds (--reingest) into B; the alias goes back to A; an
    ordinary run of this release is refused and writes nothing; the alias goes forward to B;
    B's next ordinary ingest with one added document embeds that one document and publishes."""
    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    gen_b = fake.aliases[ALIAS]
    assert gen_b != gen_a

    fake.aliases[ALIAS] = gen_a
    store, volume = _store_state(fake), _work_volume(progress)
    with pytest.raises(RuntimeError, match="extraction-rules mismatch"):
        _run_main(monkeypatch, corpus, progress)
    assert _store_state(fake) == store and _work_volume(progress) == volume

    fake.aliases[ALIAS] = gen_b
    parsed = _capture_parses(monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen_b2 = fake.aliases[ALIAS]
    assert gen_b2 not in (gen_a, gen_b) and parsed == ["doc_c"]
    assert _live_doc_ids(fake) == {DOC_A, DOC_B, DOC_C}
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, gen_b2, doc, gen_b)


@pytest.mark.parametrize("hold", [False, True], ids=["one_command", "held_then_short_step"])
def test_an_upgrade_with_the_key_set_builds_one_generation_in_the_keys_form(tmp_path, monkeypatch, capsys, hold):
    """A site that set turboquant_bits4 before the upgrade: the re-embed creates the new
    generation 4-bit, and nothing builds a second generation for the form. Held, the candidate
    is 4-bit (and the hold says so); the short step switches to it and builds nothing more."""
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    builds = _counting_builds(monkeypatch)
    parsed = _capture_parses(monkeypatch)
    if hold:
        monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
        _quantization_lines(capsys)
        assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
        candidate = json.loads(publish_state_path(progress, ALIAS).read_text())["staging"]
        assert fake.aliases[ALIAS] == gen_a and fake.quantization[candidate] == _BITS4
        assert _quantization_lines(capsys)[-1] == {
            "action": "dense_quantization", "alias": ALIAS, "candidate": candidate,
            "form": "turboquant_bits4", "selected": "turboquant_bits4"}
        monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    gen_b = fake.aliases[ALIAS]
    assert gen_b != gen_a and builds == [gen_b]
    if hold:
        assert gen_b == candidate
    assert fake.quantization[gen_b] == _BITS4
    assert sorted(parsed) == ["doc_a", "doc_b"], "one re-embed"
    names = sorted(fake.collections)
    for extra in (("--reingest",), (), ()):
        assert _run_main(monkeypatch, corpus, progress, *extra) == 0
        assert fake.aliases[ALIAS] == gen_b and builds == [gen_b] and sorted(fake.collections) == names
    assert sorted(parsed) == ["doc_a", "doc_b"]
    assert _gen_collections(fake) == sorted([gen_a, gen_b])


@pytest.mark.parametrize("killed", [None, "at_the_swap", "before_the_record", "before_the_sidecar_cleanup"])
def test_a_key_change_with_the_forced_flag_still_set_builds_by_clone_and_carry(tmp_path, monkeypatch, capsys, killed):
    """INGEST_REINGEST still set after its re-embed published, and the key changed: the record
    does not hide the key change, and the key change is not read as a request to re-embed. The
    run builds the key's form by clone and carry, embedding nothing, and the record moves with
    it, so the flag's next rerun builds nothing; the first ordinary run ends the record, and a
    --reingest after it is a deliberate re-embed. A kill at the swap, or after it before the
    record moved or before the sidecar went, changes none of that."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import read_forced_record

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch, store=_QuantizationFake)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    forced = fake.aliases[ALIAS]
    assert read_forced_record(progress, ALIAS)["physical"] == forced
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    parsed = _capture_parses(monkeypatch)
    if killed == "at_the_swap":
        fake.fail_swap = "raise"
        with pytest.raises(RuntimeError, match="injected swap failure"):
            _run_main(monkeypatch, corpus, progress, "--reingest")
        fake.fail_swap = None
    elif killed is not None:
        target = "write_forced_record" if killed == "before_the_record" else "clear_publish_state"
        real = getattr(run_ingest, target)

        def killed_once(*args, **kwargs):
            monkeypatch.setattr(run_ingest, target, real)
            raise RuntimeError("injected kill after the switch")

        monkeypatch.setattr(run_ingest, target, killed_once)
        with pytest.raises(RuntimeError, match="injected kill"):
            _run_main(monkeypatch, corpus, progress, "--reingest")
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    keyed = fake.aliases[ALIAS]
    assert keyed != forced and fake.quantization[keyed] == _BITS4
    actions = [json.loads(line).get("action") for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    if killed in (None, "at_the_swap"):
        assert "reingest_spent" in actions and "reingest_already_published" not in actions
    assert parsed == [], "a key change is not a request to re-embed"
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, keyed, doc, forced)
    assert read_forced_record(progress, ALIAS)["physical"] == keyed
    names = sorted(fake.collections)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] == keyed and sorted(fake.collections) == names and parsed == []
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == keyed and read_forced_record(progress, ALIAS) is None
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] not in (forced, keyed) and sorted(parsed) == ["doc_a", "doc_b"]


def test_a_held_candidate_the_key_no_longer_asks_for_switches_and_says_so(tmp_path, monkeypatch, capsys):
    """The key changes while a candidate is held: the short step switches to the held
    candidate in the form it was built in, and says so before the switch; the next run builds
    the key's form by clone and carry, embedding nothing (a third generation)."""
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch, store=_QuantizationFake)
    gen1 = fake.aliases[ALIAS]
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    candidate = json.loads(publish_state_path(progress, ALIAS).read_text())["staging"]
    assert fake.aliases[ALIAS] == gen1 and fake.quantization[candidate] == _BITS4

    monkeypatch.setenv("DENSE_QUANTIZATION", "scalar_int8")
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    parsed = _capture_parses(monkeypatch)
    _quantization_lines(capsys)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] == candidate and fake.quantization[candidate] == _BITS4 and parsed == []
    assert _quantization_lines(capsys)[-2:] == [
        {"action": "dense_quantization", "alias": ALIAS, "candidate": candidate,
         "form": "turboquant_bits4", "selected": "scalar_int8"},
        {"action": "dense_quantization", "alias": ALIAS, "published": candidate,
         "form": "turboquant_bits4", "selected": "scalar_int8"},
    ]
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, candidate) and fake.quantization[gen3] == _INT8 and parsed == []
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, gen3, doc, candidate)
    names = sorted(fake.collections)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen3 and sorted(fake.collections) == names


def test_after_a_hand_re_point_to_the_other_form_the_key_decides_the_next_run(tmp_path, monkeypatch):
    """docs/deploy.md#dense-quantization: the alias re-pointed by hand to the retained
    generation of the other form, and the key left as it was, the next ordinary run builds and
    publishes the key's form again (clone and carry); with the key set back to that
    generation's form first, the run is steady and writes nothing."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch, store=_QuantizationFake)
    gen1 = fake.aliases[ALIAS]
    monkeypatch.setenv("DENSE_QUANTIZATION", "turboquant_bits4")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert fake.quantization[gen2] == _BITS4
    parsed = _capture_parses(monkeypatch)

    fake.aliases[ALIAS] = gen1
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, gen2) and fake.quantization[gen3] == _BITS4 and parsed == []
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, gen3, doc, gen1)

    fake.aliases[ALIAS] = gen1
    monkeypatch.setenv("DENSE_QUANTIZATION", "scalar_int8")
    names = sorted(fake.collections)
    points = {name: [(p.id, dict(p.payload or {})) for p in fake.collections[name]] for name in names}
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen1 and sorted(fake.collections) == names and parsed == []
    assert {name: [(p.id, dict(p.payload or {})) for p in fake.collections[name]] for name in names} == points


# ------------------------------------------------ full-text phrase index of a generation
class _TextIndexFake(PublishFake):
    """Holds each collection's payload index schema as the server reports it."""

    def __init__(self):
        super().__init__()
        self.schema: dict[str, dict[str, object]] = {}

    def create_payload_index(self, collection, *, field_name, field_schema):
        self.schema.setdefault(self._physical(collection), {})[field_name] = field_schema
        return SimpleNamespace()

    def get_collection(self, name):
        info = super().get_collection(name)
        info.payload_schema = {
            field: models.PayloadIndexInfo(
                data_type=schema.type if isinstance(schema, models.TextIndexParams) else schema,
                params=schema if isinstance(schema, models.TextIndexParams) else None, points=0)
            for field, schema in self.schema.get(self._physical(name), {}).items()
        }
        return info


def test_the_phrase_index_key_builds_a_carried_generation_once_and_unset_never_drops_it(tmp_path, monkeypatch):
    """INGEST_TEXT_PHRASE_INDEX_ENABLED: a live generation without the full-text phrase index
    gets a carried one with it (nothing parsed, live never indexed in place); the next run
    is steady; unsetting the key builds nothing, and a later build keeps the index's
    tokenizer and phrase setting from the generation it clones."""
    from rosetta.ingest.qdrant_io import TEXT_PHRASE_INDEX

    monkeypatch.delenv("INGEST_TEXT_PHRASE_INDEX_ENABLED", raising=False)
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch, store=_TextIndexFake)
    gen1 = fake.aliases[ALIAS]
    assert "text" not in fake.schema[gen1]
    parsed = _capture_parses(monkeypatch)

    monkeypatch.setenv("INGEST_TEXT_PHRASE_INDEX_ENABLED", "true")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == []
    assert fake.schema[gen2]["text"] == TEXT_PHRASE_INDEX and "text" not in fake.schema[gen1]
    for doc in (DOC_A, DOC_B):
        _assert_carried(fake, gen2, doc, gen1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2

    monkeypatch.delenv("INGEST_TEXT_PHRASE_INDEX_ENABLED")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen3 = fake.aliases[ALIAS]
    assert gen3 not in (gen1, gen2) and fake.schema[gen3]["text"] == TEXT_PHRASE_INDEX


def test_an_unreadable_index_schema_never_starts_a_build(tmp_path, monkeypatch):
    """A live whose server config reports no payload schema (as local mode, or an unreadable
    config) keeps the steady path with the phrase index key on; only a readable schema
    without the index builds."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    gen1 = fake.aliases[ALIAS]
    parsed = _capture_parses(monkeypatch)
    monkeypatch.setenv("INGEST_TEXT_PHRASE_INDEX_ENABLED", "true")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen1 and parsed == [] and _gen_collections(fake) == [gen1]


# ---------------------------------------------------------------- access label per document
def _labelled_corpus(tmp_path, monkeypatch, text: str):
    """doc_a in `first`, doc_b in `first/inner`, doc_c beside them, and the labels file."""
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    (corpus / "first" / "inner").mkdir(parents=True)
    _build_doc_with_id(corpus / "first", "doc_a", DOC_A)
    _build_doc_with_id(corpus / "first" / "inner", "doc_b", DOC_B)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    (corpus / "access-labels.conf").write_text(text)
    return fake, corpus, progress


def _labels(fake: PublishFake, physical: str) -> dict[str, str]:
    """The one label of each document; every chunk must have it."""
    found: dict[str, set] = {}
    for p in fake.collections[physical]:
        found.setdefault(p.payload["doc_id"], set()).add(p.payload["access_label"])
    assert all(len(labels) == 1 for labels in found.values()), found
    return {doc: labels.pop() for doc, labels in found.items()}


def test_a_changed_access_label_builds_a_carried_generation_that_differs_in_the_label_only(tmp_path, monkeypatch):
    """The deepest listed folder decides and the rest is `everyone`. A label changed in the file
    alone publishes a generation with the same ids, vectors and other fields, nothing parsed and
    live untouched; the next run is steady."""
    fake, corpus, progress = _labelled_corpus(
        tmp_path, monkeypatch, "[team-a]\nfirst\n\n# open again\n[everyone]\nfirst/inner/\n")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    assert _labels(fake, gen1) == {DOC_A: "team-a", DOC_B: "everyone", DOC_C: "everyone"}

    def content(physical, *, label=True):
        rows = [p.model_dump() for p in sorted(fake.collections[physical], key=lambda p: str(p.id))]
        return rows if label else [
            {**r, "payload": {k: v for k, v in r["payload"].items() if k != "access_label"}} for r in rows]

    before = content(gen1)
    parsed = _capture_parses(monkeypatch)
    (corpus / "access-labels.conf").write_text("[team-b]\nfirst\n")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == []
    assert _labels(fake, gen2) == {DOC_A: "team-b", DOC_B: "team-b", DOC_C: "everyone"}
    assert content(gen1) == before and content(gen2, label=False) == content(gen1, label=False)
    for doc in (DOC_A, DOC_B, DOC_C):
        _assert_carried(fake, gen2, doc, gen1)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert fake.aliases[ALIAS] == gen2


@pytest.mark.parametrize("before_the_field", [False, True])
def test_a_relabelled_document_is_carried_only_while_the_rest_of_it_is_what_live_sealed(
        tmp_path, monkeypatch, before_the_field):
    """The proof of a carried document puts back the label live holds, or none where live was written
    before labels: the label is all that may differ."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import sealed_content
    from rosetta.ingest.seal import data_seal

    fake, corpus, progress = _labelled_corpus(tmp_path, monkeypatch, "[everyone]\nfirst\n")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    if before_the_field:
        for point in fake.collections[gen1]:
            del point.payload["access_label"]
        (build_id, alias, physical, gen_fp, corpus_fp), seal = sealed_content(fake, gen1)
        seal["data"] = data_seal(fake, gen1, build_id=build_id, alias=alias, physical=physical, gen_fp=gen_fp,
                                 corpus_fp=corpus_fp)
        _seal(fake, gen1).update(seal)
    parsed = _capture_parses(monkeypatch)
    (corpus / "access-labels.conf").write_text("[team-b]\nfirst\n")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert parsed == [] and _labels(fake, gen2) == {DOC_A: "team-b", DOC_B: "team-b", DOC_C: "everyone"}
    for doc in (DOC_A, DOC_B, DOC_C):
        _assert_carried(fake, gen2, doc, gen1)
    (corpus / "access-labels.conf").write_text("[team-c]\nfirst\n")
    _then(monkeypatch, run_ingest, "ensure_staging", lambda: parsed or _spoil(
        fake.collections[_recorded(progress)["staging"]], DOC_A, "sparse"))
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert parsed == ["doc_a"], "the damaged copy is refused with its new label too"
    assert _labels(fake, fake.aliases[ALIAS]) == {DOC_A: "team-c", DOC_B: "team-c", DOC_C: "everyone"}


def test_a_lost_labels_file_refuses_and_an_empty_one_opens_every_document(tmp_path, monkeypatch):
    """A corpus without the file never turns labelled documents into `everyone` in silence."""
    fake, corpus, progress = _labelled_corpus(tmp_path, monkeypatch, "[team-a]\nfirst\n")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1, names = fake.aliases[ALIAS], sorted(fake.collections)
    (corpus / "access-labels.conf").unlink()
    writes = _counting_writes(monkeypatch, fake)
    for extra in ((), ("--reingest",)):
        with pytest.raises(RuntimeError, match="is missing from the corpus root"):
            _run_main(monkeypatch, corpus, progress, *extra)
    assert writes == [] and fake.aliases[ALIAS] == gen1 and sorted(fake.collections) == names

    (corpus / "access-labels.conf").write_text("")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert set(_labels(fake, fake.aliases[ALIAS]).values()) == {"everyone"}


def test_a_build_stopped_while_labelling_publishes_on_the_rerun_with_nothing_parsed(tmp_path, monkeypatch):
    fake, corpus, progress = _labelled_corpus(
        tmp_path, monkeypatch, "[team-a]\nfirst\n[team-b]\nfirst/inner\n")
    real, calls = fake.set_payload, []

    def stops_at_the_second(*args, **kwargs):
        calls.append(kwargs["payload"])
        if len(calls) == 2:
            raise RuntimeError("injected stop")
        return real(*args, **kwargs)

    monkeypatch.setattr(fake, "set_payload", stops_at_the_second)
    with pytest.raises(RuntimeError, match="injected stop"):
        _run_main(monkeypatch, corpus, progress)
    assert ALIAS not in fake.aliases
    parsed = _capture_parses(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert parsed == [] and len(calls) == 3
    assert _labels(fake, fake.aliases[ALIAS]) == {DOC_A: "team-a", DOC_B: "team-b", DOC_C: "everyone"}


def _label_lines(capsys) -> list[dict]:
    return [row for row in (json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{"))
            if row.get("action") == "access_labels"]


def test_a_listed_folder_whose_documents_moved_away_refuses_before_any_write(tmp_path, monkeypatch, capsys):
    """Its documents would become `everyone` in silence. An outer folder is not empty while a
    document lies below it, whoever's line takes it; a dry run of a prefix cannot tell; and the
    count line names every label of the file."""
    fake, corpus, progress = _labelled_corpus(
        tmp_path, monkeypatch, "[team-a]\nfirst\n[team-b]\nfirst/inner\n[team-c]\n")
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--dry-run", "--limit", "1") == 0
    assert [row["documents"] for row in _label_lines(capsys)] == [
        {"everyone": 1, "team-a": 0, "team-b": 0, "team-c": 0}]
    (corpus / "first" / "doc_a.pdf").rename(corpus / "doc_a.pdf")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert [row["documents"] for row in _label_lines(capsys)] == [
        {"everyone": 2, "team-a": 0, "team-b": 1, "team-c": 0}]
    live = fake.aliases[ALIAS]

    (corpus / "first" / "inner" / "doc_b.pdf").rename(corpus / "doc_b.pdf")
    writes = _counting_writes(monkeypatch, fake)
    for extra in ((), ("--reingest",), ("--dry-run",)):
        with pytest.raises(RuntimeError, match="line 2: folder first holds no document"):
            _run_main(monkeypatch, corpus, progress, *extra)
    assert writes == [] and fake.aliases[ALIAS] == live


@pytest.mark.parametrize("after", ["the label step", "the seal"])
def test_a_label_that_breaks_after_it_was_set_is_not_published(tmp_path, monkeypatch, after):
    """One passage of a restricted document falls back to `everyone`. The run ends without a switch, and the
    same command sets the label, embeds nothing and publishes."""
    from rosetta.ingest import access_labels, run_ingest

    fake, corpus, progress = _labelled_corpus(tmp_path, monkeypatch, "[everyone]\nfirst\n")
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen1 = fake.aliases[ALIAS]
    (corpus / "access-labels.conf").write_text("[team-b]\nfirst\n")
    parsed = _capture_parses(monkeypatch)

    def fall_back():
        stored = fake.collections[_recorded(progress)["staging"]]
        next(p for p in stored if p.payload["doc_id"] == DOC_A).payload["access_label"] = "everyone"

    with monkeypatch.context() as broken:
        _then(broken, *((access_labels, "apply") if after == "the label step" else (run_ingest, "data_seal")), fall_back)
        with pytest.raises(RuntimeError, match="an access label did not read back from .*; run again"):
            _run_main(broken, corpus, progress)
    assert fake.aliases[ALIAS] == gen1
    assert _run_main(monkeypatch, corpus, progress) == 0
    gen2 = fake.aliases[ALIAS]
    assert gen2 != gen1 and parsed == []
    assert _labels(fake, gen2) == {DOC_A: "team-b", DOC_B: "team-b", DOC_C: "everyone"}


def test_a_rerun_that_only_finishes_a_switch_says_its_labels_are_outdated(tmp_path, monkeypatch, capsys):
    """Stopped after the switch, the file edited, run again: that run changes no label, so it
    says so, and the next one builds the file's labels by carry."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _labelled_corpus(tmp_path, monkeypatch, "[team-a]\nfirst\n")

    def stop(*args, **kwargs):
        raise RuntimeError("injected stop")

    with monkeypatch.context() as stopped:
        stopped.setattr(run_ingest, "clear_publish_state", stop)
        with pytest.raises(RuntimeError, match="injected stop"):
            _run_main(stopped, corpus, progress)
    live = fake.aliases[ALIAS]
    (corpus / "access-labels.conf").write_text("[team-b]\nfirst\n")
    parsed = _capture_parses(monkeypatch)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    [_, said] = _label_lines(capsys)
    assert (said["live"], said["result"], said["level"]) == (live, "outdated", "WARNING")
    assert "next ordinary run" in said["note"]
    assert fake.aliases[ALIAS] == live and _labels(fake, live)[DOC_A] == "team-a"
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _labels(fake, fake.aliases[ALIAS])[DOC_A] == "team-b" and parsed == []


def test_a_held_candidate_switches_with_the_labels_it_was_sealed_with_and_says_so(tmp_path, monkeypatch, capsys):
    """Nothing rewrites a sealed candidate; the next run builds the file's labels by carry."""
    fake, corpus, progress = _labelled_corpus(tmp_path, monkeypatch, "[team-a]\nfirst\n")
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert ALIAS not in fake.aliases
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    (corpus / "access-labels.conf").write_text("[team-b]\nfirst\n")
    parsed = _capture_parses(monkeypatch)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert '"result":"outdated"' in capsys.readouterr().err.replace(" ", "")
    assert _labels(fake, fake.aliases[ALIAS])[DOC_A] == "team-a"
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _labels(fake, fake.aliases[ALIAS])[DOC_A] == "team-b" and parsed == []


# ---------------------------------------------------------------- dense reuse, report mode
def _dense_reuse_lines(capsys) -> list[dict]:
    """The run's dense reuse log lines since the last read, without the stamp fields."""
    rows = []
    for line in capsys.readouterr().err.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and str(row.get("action", "")).startswith("dense_reuse"):
            rows.append({k: v for k, v in row.items() if k not in ("ts", "level", "logger")})
    return rows


def _generation_content(fake: PublishFake) -> dict:
    """The serving generation's name, its points (ids, payloads, both vectors) and its control
    points (markers, manifest, receipt), without what differs between any two builds: the time a
    marker records, the receipt's random build id and the content seal bound to that id (the
    points it digests are compared whole)."""
    live = fake.aliases[ALIAS]
    points = sorted((p.model_dump() for p in fake.collections[live]), key=lambda d: str(d["id"]))
    controls = sorted(
        ({k: v for k, v in (p.payload or {}).items() if k not in ("finished_at", "build_id", "content_seal")}
         for p in fake.collections[live + "__completions"]),
        key=lambda d: json.dumps(d, sort_keys=True, default=str))
    return {"name": live, "points": points, "controls": controls}


def _vector_reads(monkeypatch, fake, collection: str) -> list[int]:
    """Each read of stored vectors from `collection` from now on, by the number of ids asked for."""
    reads: list[int] = []
    real = fake.retrieve

    def counted(name, ids, **kwargs):
        if fake._physical(name) == collection and kwargs.get("with_vectors"):
            reads.append(len(ids))
        return real(name, ids, **kwargs)

    monkeypatch.setattr(fake, "retrieve", counted)
    return reads


def test_a_report_build_stores_what_a_fresh_build_stores_and_logs_what_reuse_would_take(
        tmp_path, monkeypatch, capsys):
    """Across a rules change, a --reingest build with INGEST_DENSE_REUSE=report writes the same
    generation, under the same name, as one with the key at fresh from the same store and work
    volume: every point, payload and vector, every marker and the manifest. It logs the guard
    and, since only the rules changed, a hit for every chunk with a fresh vector equal to the
    stored one. The next ordinary run builds nothing."""
    import copy

    from rosetta.ingest import run_ingest

    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path / "report", monkeypatch)
    fresh_fake = copy.deepcopy(fake)
    fresh_progress = tmp_path / "fresh" / progress.name
    shutil.copytree(progress.parent, fresh_progress.parent, ignore=shutil.ignore_patterns("corpus"))
    contents = {}
    for key, store, work in (("fresh", fresh_fake, fresh_progress), ("report", fake, progress)):
        monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings, store=store: store)
        monkeypatch.setenv("INGEST_DENSE_REUSE", key)
        capsys.readouterr()
        assert _run_main(monkeypatch, corpus, work, "--reingest") == 0
        contents[key] = _generation_content(store)
        lines = _dense_reuse_lines(capsys)
        if key == "fresh":
            assert lines == []
            continue
        chunks = len(store.collections[store.aliases[ALIAS]])
        start, *docs, done = lines
        assert start == {"action": "dense_reuse", "mode": "report", "live": gen_a, "result": "report",
                         "reason": "guard_unusable",
                         "guard": {"sampled": chunks, "admitted": chunks, "median": 1.0, "minimum": 1.0}}
        assert sorted(d["doc_id"] for d in docs) == [DOC_A, DOC_B]
        assert all(d["action"] == "dense_reuse_doc" and d["hits"] == d["chunks"] for d in docs)
        assert done["action"] == "dense_reuse_done" and done["errors"] == 0
        assert (done["documents"], done["chunks"], done["hits"], done["hit_rate"]) == (2, chunks, chunks, 1.0)
        assert done["cosine"]["min"] == 1.0 and done["cosine"]["median"] == 1.0
        # The next ordinary run is steady: nothing parsed, nothing built, alias unchanged.
        parsed, before = _capture_parses(monkeypatch), _store_state(store)
        assert _run_main(monkeypatch, corpus, work) == 0
        assert parsed == [] and _store_state(store) == before
        assert _dense_reuse_lines(capsys) == []
    assert contents["report"] == contents["fresh"]


def test_report_over_a_live_of_the_same_rules_names_its_reason_and_reads_no_stored_vector(
        tmp_path, monkeypatch, capsys):
    """A --reingest repair on unchanged rules never looks anything up: one line names the
    reason, and live's vectors are never read."""
    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    live = fake.aliases[ALIAS]
    monkeypatch.setenv("INGEST_DENSE_REUSE", "report")
    reads = _vector_reads(monkeypatch, fake, live)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert reads == []
    assert _dense_reuse_lines(capsys) == [{"action": "dense_reuse", "mode": "report", "live": live,
                                           "result": "fresh", "reason": "rules_equal", "guard": None}]


def test_a_failed_read_of_live_in_report_mode_never_fails_a_document(tmp_path, monkeypatch, capsys):
    """Report mode only observes: a lookup that cannot read live counts an error and the
    document is written and published as with the key unset."""
    fake, corpus, progress, gen_a = _published_under_old_rules(tmp_path, monkeypatch)
    monkeypatch.setenv("INGEST_DENSE_REUSE", "report")
    real = fake.retrieve

    def failing(name, ids, **kwargs):
        if fake._physical(name) == gen_a and kwargs.get("with_payload") == ["dense_input_sha256"]:
            raise RuntimeError("injected read failure")
        return real(name, ids, **kwargs)

    monkeypatch.setattr(fake, "retrieve", failing)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert fake.aliases[ALIAS] != gen_a
    lines = _dense_reuse_lines(capsys)
    errors = [d for d in lines if d["action"] == "dense_reuse_doc"]
    assert sorted(d["doc_id"] for d in errors) == [DOC_A, DOC_B]
    assert all(d["result"] == "error" and d["error_type"] == "RuntimeError" for d in errors)
    assert lines[-1]["action"] == "dense_reuse_done" and lines[-1]["errors"] == 2 and lines[-1]["hits"] == 0


# Expected text written from the required behaviour, not copied from the implementation.
_PEERS_REFUSAL = (
    "ingest refuses to start: the collection distribution policy is not the one-node 1/1/1 "
    "and QDRANT_PEER_URLS names no direct Qdrant peer endpoint, so publication could never "
    "certify replica placement. Set QDRANT_PEER_URLS to every Qdrant peer's direct REST URL, "
    "comma-separated (docs/deploy.md#collection-policy). Nothing was parsed, embedded or written."
)
_POLICY_KEYS = ("QDRANT_SHARD_NUMBER", "QDRANT_REPLICATION_FACTOR", "QDRANT_WRITE_CONSISTENCY_FACTOR")


def _work_files(root: Path) -> dict[str, bytes | None]:
    return {
        str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None)
        for p in sorted(root.rglob("*"))
    }


@pytest.mark.parametrize(
    ("policy", "peers"),
    [
        (("6", "3", "2"), None),  # the production preset with the key unset
        (("6", "1", "1"), " , \t"),  # no replication, and a list holding only blanks
    ],
)
def test_a_distributed_policy_without_peer_endpoints_refuses_before_any_parse_embed_or_write(
    tmp_path, monkeypatch, policy, peers
):
    """A run that publication's placement check would refuse after embedding everything
    refuses first: no Qdrant client, no parse, no embedder, no work-file or store change.
    The next ordinary run (no policy selected) publishes the waiting document."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress = _published_one(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_b", DOC_B)
    files_before = _work_files(tmp_path)
    store_before = (
        dict(fake.aliases),
        {name: [p.id for p in points] for name, points in fake.collections.items()},
        fake.upserts,
        fake.deletes,
        list(fake.created_collections),
        len(fake.alias_calls),
    )
    calls = {"qdrant": 0, "parse": 0, "embedder": 0}
    real_parse, real_embedder = run_ingest._parse_one, run_ingest.build_embedder

    def _qdrant(settings):
        calls["qdrant"] += 1
        return fake

    def _parse(*args, **kwargs):
        calls["parse"] += 1
        return real_parse(*args, **kwargs)

    def _embedder(*args, **kwargs):
        calls["embedder"] += 1
        return real_embedder(*args, **kwargs)

    monkeypatch.setattr(run_ingest, "_get_qdrant", _qdrant)
    monkeypatch.setattr(run_ingest, "_parse_one", _parse)
    monkeypatch.setattr(run_ingest, "build_embedder", _embedder)
    # The first run left its embedder cached in this process: every embedder use builds anew.
    monkeypatch.setattr(run_ingest, "_worker_embedder", None)
    for key, value in zip(_POLICY_KEYS, policy, strict=True):
        monkeypatch.setenv(key, value)
    if peers is None:
        monkeypatch.delenv("QDRANT_PEER_URLS", raising=False)
    else:
        monkeypatch.setenv("QDRANT_PEER_URLS", peers)

    with pytest.raises(RuntimeError) as refused:
        _run_main(monkeypatch, corpus, progress)

    assert str(refused.value) == _PEERS_REFUSAL
    assert calls == {"qdrant": 0, "parse": 0, "embedder": 0}
    assert _work_files(tmp_path) == files_before
    assert store_before == (
        dict(fake.aliases),
        {name: [p.id for p in points] for name, points in fake.collections.items()},
        fake.upserts,
        fake.deletes,
        list(fake.created_collections),
        len(fake.alias_calls),
    )

    for key in (*_POLICY_KEYS, "QDRANT_PEER_URLS"):
        monkeypatch.delenv(key, raising=False)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert _live_doc_ids(fake) == {DOC_A, DOC_B}
    assert calls["parse"] == 1 and calls["embedder"] >= 1


def test_a_dry_run_with_a_distributed_policy_and_no_peer_endpoints_still_plans(tmp_path, monkeypatch):
    """A dry run publishes nothing, so it needs no peer endpoints: unchanged."""
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_a", DOC_A)
    for key, value in zip(_POLICY_KEYS, ("6", "3", "2"), strict=True):
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("QDRANT_PEER_URLS", raising=False)
    assert _run_main(monkeypatch, corpus, progress, "--dry-run") == 0
    assert fake.aliases == {}


def _stage_lines(err: str) -> tuple[list[dict], dict]:
    """The run's per-stage lines and its one summary, from the ingest log."""
    records = [json.loads(line) for line in err.splitlines() if line.startswith("{")]
    stages = [r for r in records if r.get("action") == "stage"]
    [summary] = [r for r in records if r.get("action") == "stages"]
    return stages, summary


def test_every_publish_logs_each_stage_and_a_summary_that_adds_up(tmp_path, monkeypatch, capsys):
    """A full ingest, an additive publish and a rerun each log one line per stage that ran, in
    order, and a summary naming the same stages whose seconds plus the unattributed rest make
    the run's total; the counts are the corpus's own and the document stage splits its time
    into summed worker and upsert-stream seconds."""
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
    _two_doc_corpus(corpus)
    build = ["scan", "identity", "resolve", "copy", "carry_seal", "preflight", "plan"]
    publish = ["access_labels", "index_build", "seal", "gates", "verify", "catalog", "receipt"]
    expected = {
        "full_ingest": [*build, "documents", "migration", *publish, "swap"],
        "publish_add_one": [*build, "carry_markers", "documents", *publish, "snapshot", "swap"],
        "rerun": ["scan", "identity", "resolve", "gates", "verify", "seal_verify"],
    }
    seen = {}
    for scenario, names in expected.items():
        if scenario == "publish_add_one":
            _build_doc_with_id(corpus, "doc_c", DOC_C)
        live_before = fake.aliases.get(ALIAS)
        capsys.readouterr()
        assert _run_main(monkeypatch, corpus, progress) == 0
        err = capsys.readouterr().err
        stages, summary = _stage_lines(err)
        assert [s["stage"] for s in stages] == names, scenario
        assert _stage_starts(err) == names
        assert [s["stage"] for s in summary["stages"]] == names
        assert [s["seconds"] for s in summary["stages"]] == [s["seconds"] for s in stages]
        assert summary["result"] == "ok" and "failed_stage" not in summary
        assert all(s["seconds"] >= 0 for s in stages) and summary["unattributed_seconds"] >= 0
        covered = sum(s["seconds"] for s in stages) + summary["unattributed_seconds"]
        assert abs(covered - summary["total_seconds"]) < 0.002 * (len(stages) + 2)
        seen[scenario] = ({s["stage"]: s for s in stages}, live_before)

    full, _ = seen["full_ingest"]
    staged = fake.collections[fake.aliases[ALIAS]]
    assert full["scan"]["documents"] == 2 and full["copy"]["mode"] == "fresh"
    docs = full["documents"]
    assert (docs["documents"], docs["workers"], docs["dense_requests"]) == (2, 1, 0)
    first_points = [p for p in fake.collections[seen["publish_add_one"][1]]]
    assert docs["chunks"] == len(first_points) and full["seal"]["points"] == len(first_points)
    assert set(docs["worker_seconds"]) == {"parse", "dense", "sparse"}
    assert set(docs["stream_seconds"]) == {"lock_wait", "check", "delete", "upsert", "verify", "marker"}
    assert docs["worker_seconds"]["parse"] > 0

    add, live = seen["publish_add_one"]
    assert (add["copy"]["mode"], add["copy"]["points"], add["copy"]["control_points"]) == (
        "cloned", len(fake.collections[live]), len(fake.collections[live + "__completions"]))
    assert add["carry_seal"]["carry"] is True and add["carry_markers"]["markers"] == 2
    assert add["documents"]["documents"] == 1 and add["seal"]["points"] == len(staged)
    assert seen["rerun"][0]["seal_verify"]["points"] == len(staged)


def _blank_pdf(path: Path) -> None:
    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.save(path)


@pytest.mark.parametrize("failure", ["raised", "document"])
def test_a_failed_publish_still_logs_its_summary(tmp_path, monkeypatch, capsys, failure):
    """A run that raises names the stage it failed in, by name only (never the exception's
    text); a run that ends with a failed document reports a failed result with no stage."""
    if failure == "raised":
        fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
        fake.fail_snapshot = True
        _build_doc_with_id(corpus, "doc_c", DOC_C)
        capsys.readouterr()
        with pytest.raises(RuntimeError, match="injected snapshot failure"):
            _run_main(monkeypatch, corpus, progress)
    else:
        fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch)
        _build_doc_with_id(corpus, "doc_a", DOC_A)
        _blank_pdf(corpus / "blank.pdf")  # only its parse shows that it holds no text
        capsys.readouterr()
        assert _run_main(monkeypatch, corpus, progress) == 1
    err = capsys.readouterr().err
    stages, summary = _stage_lines(err)
    assert summary["result"] == "failed" and summary["level"] == "WARNING"
    if failure == "raised":
        assert summary["failed_stage"] == "snapshot" == summary["stages"][-1]["stage"]
        assert summary["stages"][-1]["failed"] is True and stages[-1]["failed"] is True
        assert "injected" not in json.dumps([*stages, summary])
    else:
        assert "failed_stage" not in summary and summary["stages"][-1]["stage"] == "documents"


def _stage_starts(err: str) -> list[str]:
    return [r["stage"] for r in (json.loads(line) for line in err.splitlines() if line.startswith("{"))
            if r.get("action") == "stage_start"]


@pytest.mark.parametrize("branch", ["serial", "pipelined", "fanned"])
def test_the_copy_line_splits_its_seconds_into_reads_and_writes(tmp_path, monkeypatch, capsys, branch):
    """Each copy path (serial on a 1/1/1 policy, pipelined otherwise, fanned out over copy
    streams) reports the summed seconds and the count of its reads of the live collections and
    its writes to the staging ones, both copies together: a slow read lands in read_seconds and
    a slower write in write_seconds, each request counted once. A slow request puts the clock of
    its own thread forward; nothing sleeps."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    from rosetta.ingest import page_workers, qdrant_io

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    copying: dict[str, str] = {}  # the src and dst of the copy in progress
    real_clone = qdrant_io.clone_collection

    def clone(client, settings, src, dst, **kwargs):
        if branch == "serial":  # the copy alone sees a 1/1/1 policy; the run's gates do not
            settings = settings.model_copy(update={
                "qdrant_shard_number": 1, "qdrant_replication_factor": 1,
                "qdrant_write_consistency_factor": 1})
        copying.update(src=src, dst=dst)
        try:
            return real_clone(client, settings, src, dst, **kwargs)
        finally:
            copying.clear()

    monkeypatch.setattr(qdrant_io, "clone_collection", clone)
    if branch == "fanned":
        # One thread: the fake store is not thread-safe; production workers are processes.
        monkeypatch.setattr(page_workers, "_new_pool", lambda workers: ThreadPoolExecutor(1))
        monkeypatch.setattr(page_workers, "worker_client", lambda: fake)
        monkeypatch.setenv("INGEST_COPY_STREAMS", "2")
    read_delay, write_delay = 100.0, 1000.0
    calls = {"read": 0, "write": 0}  # requests to the copy's src and its dst
    real, own = time.monotonic, threading.local()
    monkeypatch.setattr(time, "monotonic", lambda: real() + getattr(own, "delay", 0.0))

    def slowed(method, kind, delay):
        def call(collection, *args, **kwargs):
            if collection == copying.get("src" if kind == "read" else "dst"):
                calls[kind] += 1
                own.delay = getattr(own, "delay", 0.0) + delay
            return method(collection, *args, **kwargs)
        return call

    fake.scroll = slowed(fake.scroll, "read", read_delay)
    fake.retrieve = slowed(fake.retrieve, "read", read_delay)
    fake.upsert = slowed(fake.upsert, "write", write_delay)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    stages, _ = _stage_lines(capsys.readouterr().err)
    [copy] = [s for s in stages if s["stage"] == "copy"]
    assert (copy["read_requests"], copy["write_requests"]) == (calls["read"], calls["write"])
    assert calls["read"] >= 2 and calls["write"] >= 2
    for kind, delay in (("read", read_delay), ("write", write_delay)):
        assert delay * calls[kind] - 0.002 <= copy[f"{kind}_seconds"] < delay * calls[kind] + 50, kind
    if branch == "serial":  # one request at a time: the summed calls fit in the stage
        assert copy["read_seconds"] + copy["write_seconds"] <= copy["seconds"] + 0.002


_INJECTED_DELAY = 1000.0  # seconds on the run's clock; nothing sleeps


def test_an_injected_delay_lands_in_the_stage_that_names_it_and_nowhere_else(
    tmp_path, monkeypatch, capsys
):
    """A delay put into the snapshot, into the alias swap and into a parse worker's parse step
    shows in those two stages and that worker step, and in no other stage, worker step or
    upsert-stream step (the document stage, which waits for the worker, holds it too). Parse
    workers are threads here; tests/test_run_ingest.py carries a spawned worker's seconds."""
    import time

    from rosetta.ingest import run_ingest

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    real, added = time.monotonic, [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: real() + added[0])

    def delayed(method):
        def call(*args, **kwargs):
            added[0] += _INJECTED_DELAY
            return method(*args, **kwargs)
        return call

    fake.create_snapshot = delayed(fake.create_snapshot)
    fake.update_collection_aliases = delayed(fake.update_collection_aliases)
    monkeypatch.setattr(run_ingest, "_load_worker_settings", delayed(run_ingest._load_worker_settings))
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    stages, summary = _stage_lines(capsys.readouterr().err)
    by_name = {s["stage"]: s for s in stages}
    assert len(by_name) == len(stages)
    delayed_stages = {"snapshot", "swap", "documents"}
    assert all(by_name[name]["seconds"] >= _INJECTED_DELAY for name in delayed_stages)
    assert {n: s["seconds"] for n, s in by_name.items() if n not in delayed_stages and s["seconds"] >= _INJECTED_DELAY} == {}
    docs = by_name["documents"]
    assert docs["worker_seconds"]["parse"] >= _INJECTED_DELAY
    others = {**{k: v for k, v in docs["worker_seconds"].items() if k != "parse"}, **docs["stream_seconds"]}
    assert others and all(seconds < _INJECTED_DELAY for seconds in others.values()), others
    assert summary["unattributed_seconds"] < _INJECTED_DELAY


def test_a_killed_run_leaves_the_start_line_of_the_stage_it_was_in(tmp_path, monkeypatch, capsys):
    """A run killed mid-stage leaves what it had logged when that stage's work started, and here
    SIGTERM has no handler that could add to it: no summary and no line for the stage's end. Its
    last stage line is the {"action": "stage_start"} of the stage it was in, with nothing but the
    stage's name. tests/test_run_ingest.py kills a real run."""
    import signal

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    left = []

    def killed(*args, **kwargs):
        left.append((signal.getsignal(signal.SIGTERM), capsys.readouterr().err))
        raise KeyboardInterrupt

    fake.create_snapshot = killed
    capsys.readouterr()
    before = signal.signal(signal.SIGTERM, signal.SIG_DFL)  # as in a process of its own
    try:
        with pytest.raises(KeyboardInterrupt):
            _run_main(monkeypatch, corpus, progress)
    finally:
        signal.signal(signal.SIGTERM, before)
    [(handler, err)] = left
    assert handler == signal.SIG_DFL
    records = [json.loads(line) for line in err.splitlines() if line.startswith("{")]
    stage_lines = [r for r in records if r.get("action") in ("stage", "stage_start", "stages")]
    starts = [r["stage"] for r in stage_lines if r["action"] == "stage_start"]
    ends = [r["stage"] for r in stage_lines if r["action"] == "stage"]
    assert starts[:-1] == ends and starts[-1] == "snapshot"
    last = stage_lines[-1]
    assert {k: v for k, v in last.items() if k not in ("ts", "level", "logger")} == {
        "action": "stage_start", "stage": "snapshot"}


def test_an_error_inside_the_timing_code_never_fails_or_alters_the_run(tmp_path, monkeypatch, capsys):
    """A stage field that cannot be encoded loses that stage's line to one fixed line and
    nothing else: the run publishes as it would, its summary still names every stage. Inside a
    failing stage the run's own exception passes on unchanged; an embedder whose request count
    cannot be read still returns its vectors, and every other attribute passes through."""
    from rosetta.ingest import stage_timing

    fake, corpus, progress = _published_pair(tmp_path, monkeypatch)
    _build_doc_with_id(corpus, "doc_c", DOC_C)
    real_snapshot = fake.create_snapshot

    def snapshot(*args, **kwargs):
        stage_timing.count(unencodable=object())
        return real_snapshot(*args, **kwargs)

    fake.create_snapshot = snapshot
    live_before = fake.aliases[ALIAS]
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    err = capsys.readouterr().err
    assert fake.aliases[ALIAS] != live_before
    _assert_carried(fake, fake.aliases[ALIAS], DOC_A, live_before)
    stages, summary = _stage_lines(err)
    failures = [line for line in err.splitlines() if "stage_timing_failed" in line]
    assert len(failures) == 1
    assert {k: v for k, v in json.loads(failures[0]).items() if k not in ("ts", "level", "logger")} == {
        "action": "stage_timing_failed"}
    assert "snapshot" not in [s["stage"] for s in stages]
    assert [s["stage"] for s in summary["stages"]][-2:] == ["snapshot", "swap"]
    assert summary["result"] == "ok"

    with pytest.raises(KeyError, match="the run's own"), stage_timing.stage("direct", bad=object()):
        raise KeyError("the run's own")

    class _Inner:
        requests = "not a number"
        model = "inner-model"

        def dense(self, texts):
            return [[1.0] for _ in texts]

        def dense_query(self, queries):
            return ["q" for _ in queries]

    clock = stage_timing.StepClock()
    timed = stage_timing.TimedEmbedder(_Inner(), clock)
    assert timed.dense(["a", "b"]) == [[1.0], [1.0]]
    assert (timed.model, timed.dense_query(["x"]), timed.requests) == ("inner-model", ["q"], "not a number")
    with pytest.raises(AttributeError):
        _ = timed.missing


# ------------------------------------------------- dense reuse (INGEST_DENSE_REUSE=reuse)
_REUSE_DOCS = ("SITE-REUSE-1", "SITE-REUSE-2")


def _reuse_corpus(directory: Path, *, changed: str | None = None) -> None:
    """Two text documents of about a hundred chunks each (the guard needs 150 admitted
    samples); `changed` rewrites one document, a new source revision."""
    directory.mkdir(parents=True, exist_ok=True)
    for stem in _REUSE_DOCS:
        sections = [f"## Step {k}\n\nRun job QZR{k:03d} after window {k}. " + "Check the log. " * (k % 23)
                    for k in range(100)]
        tail = "\n\n## Changed\n\nA later revision.\n" if stem == changed else ""
        (directory / f"{stem}.md").write_text(f"# Reuse notes {stem}\n\n" + "\n\n".join(sections) + tail + "\n")


@pytest.mark.parametrize("streams", [1, 4])
def test_a_burst_of_429_costs_waits_and_changes_nothing_that_is_stored(tmp_path, monkeypatch, capsys, streams):
    """The endpoint refuses eight requests in the middle of a run: the run publishes what an
    undisturbed one does, byte for byte, and its last lines say how long it waited."""
    import httpx2

    from rosetta.ingest import embed, embed_busy, run_ingest

    refuse = {"left": 0}
    lock = threading.Lock()

    def answer(request):
        inputs = json.loads(request.content)["input"]
        with lock:
            refuse["left"] -= 1
            if 0 <= refuse["left"] < 8:
                return httpx2.Response(429, headers={"Retry-After": "20"})
        return httpx2.Response(200, json={"data": [
            {"index": i, "embedding": v} for i, v in enumerate(embed.hash_dense_embed(inputs))]})

    class Served(embed.VllmEmbedder):
        def sparse(self, texts):
            return embed.hash_sparse_embed(texts)

    now = [0.0]

    def instant(changed, seconds):
        if seconds > embed_busy.LONGEST_WAIT_S:  # no pause, but a wait for the request that asks first: its answer ends it
            changed.wait(10)
            return
        now[0] += seconds
        changed.wait(0)

    monkeypatch.setattr(embed, "EndpointBusy", lambda: embed_busy.EndpointBusy(clock=lambda: now[0], wait=instant))
    monkeypatch.setattr(run_ingest, "build_embedder", lambda settings: Served(
        settings.model_copy(update={"embed_mode": "vllm", "embed_base_url": "http://mock/v1", "embed_model": "m",
                                    "embed_request_max_inputs": 1, "embed_request_streams": streams}),
        client=httpx2.Client(transport=httpx2.MockTransport(answer))))
    contents, sums = [], []
    _fake, corpus, _progress = _fresh_publish(tmp_path, monkeypatch)
    _reuse_corpus(corpus)
    _rules(monkeypatch, _OLD_RULES)
    for burst in (0, 11):  # each on an empty store, over the same files
        fake, progress = _QuantizationFake(), tmp_path / str(burst) / "inv.jsonl"
        progress.parent.mkdir()
        monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings, store=fake: store)
        monkeypatch.setattr(run_ingest, "_worker_embedder", None)
        refuse["left"] = burst
        capsys.readouterr()
        assert _run_main(monkeypatch, corpus, progress) == 0
        lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
        sums.append([line for line in lines if line.get("action") == "embed_waits"])
        assert lines[-1].get("action") != "embed_waits"
        contents.append(_published_content(fake))
    assert contents[0] == contents[1] and contents[0]["data"]
    [total] = sums[1]
    assert sums[0] == [] and total["gave_up"] == 0
    assert total["waits"] >= 2 and total["worker_seconds"] >= 40.0
    # The sample that decides about dense reuse waits too: a burst there would embed it all again.
    _rules(monkeypatch, None)
    monkeypatch.setenv("INGEST_DENSE_REUSE", "reuse")
    refuse["left"] = 9
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    assert [line["result"] for line in lines if line.get("action") == "dense_reuse"] == ["reuse"]
    assert [line["gave_up"] for line in lines if line.get("action") == "embed_waits"] == [0]


class _CountingEmbedder:
    """The hash embedder, counting every dense string sent (worker and guard alike); `drift`
    turns each vector a little, as another server of one model would answer."""

    def __init__(self, drift: float = 0.0):
        from rosetta.ingest.embed import HashEmbedder

        self._hash, self.drift, self.sent = HashEmbedder(), drift, []

    def dense(self, texts):
        import math

        self.sent.extend(texts)
        out = []
        for vec in self._hash.dense(texts):
            if self.drift:
                vec = [v + self.drift * (1.0 if k % 2 else -1.0) / math.sqrt(len(vec)) for k, v in enumerate(vec)]
                norm = math.sqrt(sum(v * v for v in vec))
                vec = [v / norm for v in vec]
            out.append(vec)
        return out

    def sparse(self, texts):
        return self._hash.sparse(texts)


def _use_embedder(monkeypatch, embedder=None, guard=None) -> _CountingEmbedder:
    """Workers embed through `embedder`, the guard through `guard` (default: the same one)."""
    from rosetta.ingest import run_ingest

    embedder = embedder or _CountingEmbedder()
    monkeypatch.setattr(run_ingest, "_get_embedder", lambda settings: embedder)
    monkeypatch.setattr(run_ingest, "build_embedder", lambda settings: guard or embedder)
    return embedder


def _reuse_scene(tmp_path, monkeypatch):
    """A generation built under other extraction rules, serving: every third chunk of each
    document stored another text (same point id, another dense input), as a rules change does."""
    from dataclasses import replace

    from rosetta.ingest import run_ingest

    tmp_path.mkdir(parents=True, exist_ok=True)
    fake, corpus, progress = _fresh_publish(tmp_path, monkeypatch, store=_QuantizationFake())
    _reuse_corpus(corpus)
    real = run_ingest.make_chunks
    monkeypatch.setattr(run_ingest, "make_chunks", lambda *a: [
        replace(c, text=c.text + " (older rules)") if i % 3 == 0 else c
        for i, c in enumerate(real(*a))])
    _rules(monkeypatch, _OLD_RULES)
    assert _run_main(monkeypatch, corpus, progress) == 0
    _rules(monkeypatch, None)
    monkeypatch.setattr(run_ingest, "make_chunks", real)
    return fake, corpus, progress, fake.aliases[ALIAS]


def _expected_take(fake, live: str) -> tuple[set[str], set[str]]:
    """Independently of the code under test: the serving generation's point ids whose id and
    stored digest live holds (reusable), and the others (misses)."""
    stored = {str(p.id): p.payload["dense_input_sha256"] for p in fake.collections[live]}
    built = {str(p.id): p.payload["dense_input_sha256"] for p in fake.collections[fake.aliases[ALIAS]]}
    hits = {pid for pid, digest in built.items() if stored.get(pid) == digest}
    return hits, set(built) - hits


def _marked_docs(fake, staging: str) -> set[str]:
    """The documents with a completion marker bound to `staging`."""
    return {p.payload["doc_id"] for p in fake.collections.get(staging + "__completions", [])
            if "record_type" not in (p.payload or {}) and (p.payload or {}).get("target_collection") == staging}


def _receipt(fake, physical: str) -> dict:
    from rosetta.ingest.publish import read_publication_record

    return read_publication_record(fake, physical + "__completions")


def _arms(tmp_path, monkeypatch, fake, progress):
    """A copy of the store and work volume, for a fresh build of the same inputs."""
    import copy
    fresh_progress = tmp_path / "fresh" / progress.name
    shutil.copytree(progress.parent, fresh_progress.parent, ignore=shutil.ignore_patterns("corpus"))
    return copy.deepcopy(fake), fresh_progress


def _without_reuse_object(content: dict) -> dict:
    return {**content, "controls": [{k: v for k, v in c.items() if k != "dense_reuse"} for c in content["controls"]]}


def _use_store(monkeypatch, store) -> None:
    from rosetta.ingest import run_ingest

    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: store)


def test_a_reuse_build_stores_what_a_fresh_build_stores_and_embeds_only_the_misses(tmp_path, monkeypatch, capsys):
    """Across a rules change, with one document also changed between builds, a --reingest
    build with INGEST_DENSE_REUSE=reuse stores what a fresh build stores (every point id,
    payload, dense and sparse vector, marker and the manifest) and sends only the misses' dense
    strings plus the guard's 200. Its receipt records the reuse; the next ordinary run is
    steady; a carried build inherits the record and a forced full embed has none."""
    fake, corpus, progress, gen_a = _reuse_scene(tmp_path / "reuse", monkeypatch)
    _reuse_corpus(corpus, changed="SITE-REUSE-2")
    fresh_fake, fresh_progress = _arms(tmp_path, monkeypatch, fake, progress)
    contents, sent, stages = {}, {}, {}
    for key, store, work in (("fresh", fresh_fake, fresh_progress), ("reuse", fake, progress)):
        _use_store(monkeypatch, store)
        embedder = _use_embedder(monkeypatch)
        monkeypatch.setenv("INGEST_DENSE_REUSE", key)
        capsys.readouterr()
        assert _run_main(monkeypatch, corpus, work, "--reingest") == 0
        contents[key], sent[key] = _generation_content(store), len(embedder.sent)
        err = capsys.readouterr().err
        lines = _dense_reuse_lines(SimpleNamespace(readouterr=lambda err=err: SimpleNamespace(err=err)))
        assert (lines == []) == (key == "fresh")
        stages[key] = {s["stage"]: s for s in _stage_lines(err)[0]}
    hits, misses = _expected_take(fake, gen_a)
    built = fake.aliases[ALIAS]
    assert len(hits) >= 50 and len(misses) >= 50
    assert sent["reuse"] == len(misses) + 200 and sent["fresh"] == len(hits) + len(misses)
    assert _without_reuse_object(contents["reuse"]) == contents["fresh"]
    live_dense = {str(p.id): p.vector["dense"] for p in fake.collections[gen_a]}
    assert all(p.vector["dense"] == live_dense[str(p.id)] for p in fake.collections[built] if str(p.id) in hits)
    start, *docs, done = lines
    assert (start["result"], start["reason"], start["guard"]["admitted"]) == ("reuse", None, 200)
    assert sorted((d["doc_id"], d["reused"] + d["embedded"]) for d in docs) == sorted(
        (doc, sum(1 for p in fake.collections[built] if p.payload["doc_id"] == doc)) for doc in _REUSE_DOCS)
    assert (done["reused"], done["embedded"], done["errors"]) == (len(hits), len(misses), 0)
    # Stage timing: the decision is the reuse build's own stage, before the copy; its documents
    # keep their worker steps (docs/ingest.md#stage-timing).
    fresh_stages = list(stages["fresh"])
    assert list(stages["reuse"]) == [*fresh_stages[:3], "dense_reuse", *fresh_stages[3:]]
    assert fresh_stages[2:4] == ["resolve", "copy"]
    assert set(stages["reuse"]["documents"]["worker_seconds"]) == {"parse", "dense", "sparse"}
    record = _receipt(fake, built)["dense_reuse"]
    assert record == {"source": gen_a, "source_build": _receipt(fake, gen_a)["build_id"], "documents": 2,
                      "reused": len(hits), "embedded": len(misses), "guard": start["guard"], "chain": 1}
    assert "dense_reuse" not in _receipt(fresh_fake, fresh_fake.aliases[ALIAS])
    # The next ordinary run is steady; a carried build keeps the record; a forced full embed drops it.
    parsed, before = _capture_parses(monkeypatch), _store_state(fake)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert parsed == [] and _store_state(fake) == before
    (corpus / "SITE-REUSE-3.md").write_text("# Added\n\n## One\n\nA new document.\n")
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert parsed == ["SITE-REUSE-3"] and _receipt(fake, fake.aliases[ALIAS])["dense_reuse"] == record
    monkeypatch.setenv("INGEST_DENSE_REUSE", "fresh")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert "dense_reuse" not in _receipt(fake, fake.aliases[ALIAS])


@pytest.mark.parametrize("failure", ["guard", "lookup"])
def test_a_failed_precondition_embeds_the_run_or_the_document_and_says_why_once(
        tmp_path, monkeypatch, capsys, failure):
    """A drifted endpoint fails the guard: the whole run embeds and one WARNING names the
    reason. A failed read of live for one document embeds that document whole and names it;
    the other document still takes its vectors."""
    fake, corpus, progress, gen_a = _reuse_scene(tmp_path, monkeypatch)
    embedder = _use_embedder(monkeypatch, guard=_CountingEmbedder(drift=0.08) if failure == "guard" else None)
    if failure == "lookup":
        real = fake.retrieve

        def failing(name, ids, **kwargs):
            if fake._physical(name) == gen_a and kwargs.get("with_payload") == ["dense_input_sha256"] and any(
                    str(i) in {str(p.id) for p in fake.collections[gen_a] if p.payload["doc_id"] == "SITE-REUSE-1"}
                    for i in ids):
                raise RuntimeError("injected read failure")
            return real(name, ids, **kwargs)

        monkeypatch.setattr(fake, "retrieve", failing)
    monkeypatch.setenv("INGEST_DENSE_REUSE", "reuse")
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    built = fake.aliases[ALIAS]
    hits, misses = _expected_take(fake, gen_a)
    lines = _dense_reuse_lines(capsys)
    if failure == "guard":
        chunks = len(fake.collections[built])
        assert lines == [{"action": "dense_reuse", "mode": "reuse", "live": gen_a, "result": "fresh",
                          "reason": "guard_failed", "guard": lines[0]["guard"]},
                         {"action": "dense_reuse_done", "mode": "reuse", "documents": 2, "chunks": chunks,
                          "reused": 0, "embedded": chunks, "errors": 0}]
        assert len(embedder.sent) == len(hits) + len(misses)
        assert "dense_reuse" not in _receipt(fake, built)
        return
    start, *docs, done = lines
    assert start["result"] == "reuse"
    failed = [d for d in docs if d.get("result") == "fresh"]
    assert failed == [{"action": "dense_reuse_doc", "doc_id": "SITE-REUSE-1", "result": "fresh",
                       "reason": "lookup_error", "error_type": "RuntimeError"}]
    doc1 = {str(p.id) for p in fake.collections[built] if p.payload["doc_id"] == "SITE-REUSE-1"}
    assert len(embedder.sent) == 200 + len(doc1) + len(misses - doc1)
    assert (done["reused"], done["errors"]) == (len(hits - doc1), 1)
    assert _receipt(fake, built)["dense_reuse"]["reused"] == len(hits - doc1)


def _interrupt(monkeypatch):
    """Make the next attempt fail when its second document is upserted."""
    from rosetta.ingest import run_ingest

    real_upsert = run_ingest._upsert_one
    seen: list[str] = []

    def failing_second(parsed, *args, **kwargs):
        seen.append(parsed.doc_id)
        if len(seen) == 2:
            raise RuntimeError("injected stop at the second document")
        return real_upsert(parsed, *args, **kwargs)

    monkeypatch.setattr(run_ingest, "_upsert_one", failing_second)


def test_a_resumed_reuse_build_keeps_taking_vectors_and_counts_each_document_once(
        tmp_path, monkeypatch, capsys):
    """A build stopped after its first document resumes: the rerun takes the same vectors,
    embeds only what is left, and its receipt counts every
    document once, as an uninterrupted build's would. A rerun between the two that is refused,
    because its sample check gets no answer or because it lacks --reingest, drops nothing."""
    from rosetta.ingest import run_ingest
    from rosetta.ingest.publish import read_publish_state

    fake, corpus, progress, gen_a = _reuse_scene(tmp_path, monkeypatch)
    monkeypatch.setenv("INGEST_DENSE_REUSE", "reuse")
    real_upsert = run_ingest._upsert_one
    _interrupt(monkeypatch)
    _use_embedder(monkeypatch)
    assert _run_main(monkeypatch, corpus, progress, "--reingest") != 0
    assert fake.aliases[ALIAS] == gen_a
    done_first = _marked_docs(fake, read_publish_state(progress, ALIAS).staging)
    assert len(done_first) == 1
    monkeypatch.setattr(run_ingest, "_upsert_one", real_upsert)

    class Away(_CountingEmbedder):
        def dense(self, texts):
            raise ConnectionError("injected")

    for guard, flags, refusal in ((Away(), ("--reingest",), r"could not run \(ConnectionError\); nothing"),
                                  (None, (), "re-run with --reingest")):
        _use_embedder(monkeypatch, guard=guard)
        with pytest.raises(RuntimeError, match=refusal):
            _run_main(monkeypatch, corpus, progress, *flags)
        state = read_publish_state(progress, ALIAS)
        assert state.dense_reuse == "on" and _marked_docs(fake, state.staging) == done_first
    second = _use_embedder(monkeypatch)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    built = fake.aliases[ALIAS]
    hits, misses = _expected_take(fake, gen_a)
    assert _dense_reuse_lines(capsys)[0]["result"] == "reuse"
    assert _receipt(fake, built)["dense_reuse"]["reused"] == len(hits)
    assert _receipt(fake, built)["dense_reuse"]["embedded"] == len(misses)
    left = {str(p.id) for p in fake.collections[built] if p.payload["doc_id"] not in done_first}
    assert len(second.sent) == 200 + len(misses & left)
    live_dense = {str(p.id): p.vector["dense"] for p in fake.collections[gen_a]}
    assert all(p.vector["dense"] == live_dense[str(p.id)] for p in fake.collections[built] if str(p.id) in hits)


@pytest.mark.parametrize("trigger", ["written", "guard", "key"])
def test_a_revoked_reuse_build_drops_its_markers_and_embeds_every_document(tmp_path, monkeypatch, capsys, trigger):
    """A reused vector that reads back differently from the staging ends the attempt and
    revokes the build's reuse; so do a guard failure and the key turned off at a later
    attempt. The next attempt drops every marker the build wrote and embeds every chunk;
    the published generation equals a fresh build's and records no reuse."""
    from rosetta.ingest import dense_reuse, run_ingest
    from rosetta.ingest.publish import read_publish_state

    fake, corpus, progress, gen_a = _reuse_scene(tmp_path / "reuse", monkeypatch)
    fresh_fake, fresh_progress = _arms(tmp_path, monkeypatch, fake, progress)
    _use_store(monkeypatch, fresh_fake)
    _use_embedder(monkeypatch)
    monkeypatch.setenv("INGEST_DENSE_REUSE", "fresh")
    assert _run_main(monkeypatch, corpus, fresh_progress, "--reingest") == 0
    _use_store(monkeypatch, fake)
    monkeypatch.setenv("INGEST_DENSE_REUSE", "reuse")
    if trigger == "written":
        real_upsert = fake.upsert

        def perturbing(name, **kwargs):
            if fake._physical(name) != gen_a and not name.endswith("__completions"):
                for p in kwargs["points"]:
                    if isinstance(p.vector, dict) and isinstance(p.vector.get("dense"), list):
                        p.vector["dense"] = [p.vector["dense"][0] + 0.5, *p.vector["dense"][1:]]
            return real_upsert(name, **kwargs)

        monkeypatch.setattr(fake, "upsert", perturbing)
        with pytest.raises(dense_reuse.Revoked):
            _run_main(monkeypatch, corpus, progress, "--reingest")
        monkeypatch.setattr(fake, "upsert", real_upsert)
    else:
        real_upsert = run_ingest._upsert_one
        _interrupt(monkeypatch)
        assert _run_main(monkeypatch, corpus, progress, "--reingest") != 0
        monkeypatch.setattr(run_ingest, "_upsert_one", real_upsert)
    state = read_publish_state(progress, ALIAS)
    assert state.dense_reuse == ("revoking" if trigger == "written" else "on")
    staging = state.staging
    assert len(_marked_docs(fake, staging)) == (0 if trigger == "written" else 1)
    if trigger == "key":
        monkeypatch.setenv("INGEST_DENSE_REUSE", "fresh")
    embedder = _use_embedder(monkeypatch, guard=_CountingEmbedder(drift=0.08) if trigger == "guard" else None)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    lines = _dense_reuse_lines(capsys)
    kinds = [line["action"] for line in lines]
    assert kinds[-1] == "dense_reuse_markers_dropped" or "dense_reuse_markers_dropped" in kinds
    if trigger != "written":
        assert {"action": "dense_reuse_revoked", "staging": staging,
                "reason": {"guard": "guard_failed", "key": "key"}[trigger]} in lines
    hits, misses = _expected_take(fake, gen_a)
    assert len(embedder.sent) == len(hits) + len(misses)
    assert _generation_content(fake) == _generation_content(fresh_fake)
    assert "dense_reuse" not in _receipt(fake, fake.aliases[ALIAS])


def test_a_held_reuse_candidate_ignores_the_key_until_abandoned_then_a_fresh_build_embeds_all(
        tmp_path, monkeypatch, capsys):
    """The key reaches a build not yet sealed only: a held reuse candidate rerun with the key at
    fresh and the hold kept stays held, embeds nothing and keeps the vectors it took. The generations
    command gives it up whole: the next --reingest build with fresh takes its name again, embeds
    every chunk and publishes no reuse record."""
    from rosetta.ingest import generations
    from rosetta.ingest.publish import publish_state_path

    fake, corpus, progress, gen_a = _reuse_scene(tmp_path, monkeypatch)
    _use_embedder(monkeypatch)
    monkeypatch.setenv("INGEST_DENSE_REUSE", "reuse")
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    held = json.loads(publish_state_path(progress, ALIAS).read_text())["staging"]
    taken = _receipt(fake, held)["dense_reuse"]
    assert fake.aliases[ALIAS] == gen_a and taken["reused"] > 0

    monkeypatch.setenv("INGEST_DENSE_REUSE", "fresh")
    embedder = _use_embedder(monkeypatch)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    actions = [json.loads(line).get("action") for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    assert "publish_held" in actions and embedder.sent == [] and fake.aliases[ALIAS] == gen_a
    assert _receipt(fake, held)["dense_reuse"] == taken

    # The guide's abandon step, over the fake as the one peer.
    peer = as_peer(fake)
    command = ["dispose-unpublished", "--progress", str(progress), "--collection", held]
    plan: list[str] = []
    assert generations.main(command, connect=lambda url: peer, out=plan.append) == 0
    digest = next(line for line in plan if line.startswith("PLAN DIGEST")).split()[-1]
    assert held in fake.collections and publish_state_path(progress, ALIAS).exists()
    assert generations.main([*command, "--execute", "--plan-digest", digest], connect=lambda url: peer) == 0
    assert not [name for name in fake.collections if name.startswith(held)]
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    embedder = _use_embedder(monkeypatch)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    serving = fake.aliases[ALIAS]
    assert serving == held and len(embedder.sent) == len(fake.collections[serving])
    assert "dense_reuse" not in _receipt(fake, serving)
    assert not [line for line in _dense_reuse_lines(capsys) if line.get("result") == "reuse"]


def test_an_ineligible_live_embeds_the_whole_run_and_says_why(tmp_path, monkeypatch, capsys):
    """Over a live generation stored before the digest the run embeds every chunk, sends no
    guard input, logs one WARNING with the reason and records no reuse."""
    fake, corpus, progress, gen_a = _reuse_scene(tmp_path, monkeypatch)
    for p in fake.collections[gen_a]:
        p.payload.pop("dense_input_sha256")
    guard = _CountingEmbedder()
    worker = _use_embedder(monkeypatch, guard=guard)
    monkeypatch.setenv("INGEST_DENSE_REUSE", "reuse")
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    built = fake.aliases[ALIAS]
    start, done = _dense_reuse_lines(capsys)
    assert {k: start[k] for k in ("action", "mode", "live", "result", "reason")} == {
        "action": "dense_reuse", "mode": "reuse", "live": gen_a, "result": "fresh", "reason": "no_digest"}
    assert (done["action"], done["reused"], done["embedded"]) == ("dense_reuse_done", 0, len(fake.collections[built]))
    assert guard.sent == [] and len(worker.sent) == len(fake.collections[built])
    assert "dense_reuse" not in _receipt(fake, built)


def _fail_once(monkeypatch, module, name: str) -> None:
    real = getattr(module, name)

    def failing(*args, **kwargs):
        monkeypatch.setattr(module, name, real)
        raise RuntimeError(f"injected stop at {name}")

    monkeypatch.setattr(module, name, failing)


@pytest.mark.parametrize("at", ["swap_alias_to", "clear_publish_state"])
def test_a_reuse_build_stopped_at_the_switch_finishes_as_built(tmp_path, monkeypatch, capsys, at):
    """Stopped after its seal (before the switch) or after the switch (before its state is
    cleared), a reuse build's rerun with the key at fresh takes the recorded build: it embeds
    nothing, revokes nothing and publishes the receipt it sealed. The next ordinary run is
    steady."""
    from rosetta.ingest import run_ingest

    fake, corpus, progress, gen_a = _reuse_scene(tmp_path, monkeypatch)
    _use_embedder(monkeypatch)
    monkeypatch.setenv("INGEST_DENSE_REUSE", "reuse")
    _fail_once(monkeypatch, run_ingest, at)
    with pytest.raises(RuntimeError, match="injected stop"):
        _run_main(monkeypatch, corpus, progress, "--reingest")
    monkeypatch.setenv("INGEST_DENSE_REUSE", "fresh")
    rerun = _use_embedder(monkeypatch)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    built = fake.aliases[ALIAS]
    assert built != gen_a and rerun.sent == []
    assert not [line for line in _dense_reuse_lines(capsys)
                if line["action"] in ("dense_reuse_revoked", "dense_reuse_markers_dropped")]
    hits, misses = _expected_take(fake, gen_a)
    record = _receipt(fake, built)["dense_reuse"]
    assert (record["source"], record["reused"], record["embedded"], record["chain"]) == (
        gen_a, len(hits), len(misses), 1)
    live_dense = {str(p.id): p.vector["dense"] for p in fake.collections[gen_a]}
    assert all(p.vector["dense"] == live_dense[str(p.id)] for p in fake.collections[built] if str(p.id) in hits)
    parsed, before = _capture_parses(monkeypatch), _store_state(fake)
    assert _run_main(monkeypatch, corpus, progress) == 0
    assert parsed == [] and _store_state(fake) == before


def test_after_going_back_a_forced_fresh_build_holds_under_the_previous_release(tmp_path, monkeypatch, capsys):
    """After the alias goes back from a reuse-built generation to the previous release's, an
    ordinary run of this release refuses, while a --reingest build with the key at fresh and
    the hold embeds every chunk into a new generation of this release's rules, seals and
    stops, the previous generation serving; the same run without the hold switches it without
    embedding, to a generation the previous release's rules refuse to serve."""
    from rosetta.ingest.qdrant_io import swap_alias_to
    from rosetta.ingest.representation import build_manifest, compare_manifests, read_manifest
    from rosetta.ingest.rules_version import extraction_rules_version

    fake, corpus, progress, gen_a = _reuse_scene(tmp_path, monkeypatch)
    _use_embedder(monkeypatch)
    monkeypatch.setenv("INGEST_DENSE_REUSE", "reuse")
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    gen_b = fake.aliases[ALIAS]
    assert "dense_reuse" in _receipt(fake, gen_b)
    swap_alias_to(fake, _settings(), gen_a, gen_b)
    assert fake.aliases[ALIAS] == gen_a
    state = _store_state(fake)
    with pytest.raises(RuntimeError, match="Re-ingest required"):
        _run_main(monkeypatch, corpus, progress)
    assert _store_state(fake) == state

    monkeypatch.setenv("INGEST_DENSE_REUSE", "fresh")
    monkeypatch.setenv("INGEST_HOLD_BEFORE_SWITCH", "true")
    embedder = _use_embedder(monkeypatch)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    rows = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    chunks = len(embedder.sent)
    held = next(r for r in rows if r.get("action") == "publish_held")
    assert fake.aliases[ALIAS] == gen_a and held["live"] == gen_a
    assert held["staging"] not in (gen_a, gen_b) and len(fake.collections[held["staging"]]) == chunks
    monkeypatch.delenv("INGEST_HOLD_BEFORE_SWITCH")
    embedder = _use_embedder(monkeypatch)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress, "--reingest") == 0
    assert embedder.sent == []
    rows = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    published = next(r for r in rows if r.get("action") == "publish")
    serving = fake.aliases[ALIAS]
    assert serving not in (gen_a, gen_b) and published["previous"] == gen_a
    assert published["staging_mode"] == "sealed"
    assert len(fake.collections[serving]) == chunks and "dense_reuse" not in _receipt(fake, serving)
    assert not [r for r in rows if str(r.get("action", "")).startswith("dense_reuse")]
    stored = read_manifest(fake, serving + "__completions")
    assert compare_manifests(stored, build_manifest(_settings(), _OLD_RULES))[0] == "reembed_required"
    assert compare_manifests(stored, build_manifest(_settings(), extraction_rules_version()))[0] == "compatible"
    # The next ordinary run (INGEST_REINGEST removed) ends the forced request and embeds nothing.
    after = _use_embedder(monkeypatch)
    capsys.readouterr()
    assert _run_main(monkeypatch, corpus, progress) == 0
    actions = {json.loads(line).get("action") for line in capsys.readouterr().err.splitlines() if line.startswith("{")}
    assert after.sent == [] and fake.aliases[ALIAS] == serving
    assert {"forced_record_cleared"} <= actions

