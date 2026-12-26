"""Trace conformance of the real ingest CLI on the storage double against the per-document
completion model (tests/specs/completion_conformance.py): every stored state of one tracked
document is one the model allows and reruns after a fault end where it predicts. Each mutant
changes one real step, in its test only, and must fail on a named event."""

from __future__ import annotations

import json
import threading

import fitz
import httpx
import pytest
from qdrant_client.http.exceptions import UnexpectedResponse

from tests.helpers_publication_lifecycle import TEXTS, _write_source
from tests.specs.completion_conformance import Conformance, Disagreement, recording
from tests.test_ingest_publish import ALIAS, PublishFake, _parse_in_threads  # noqa: F401  (autouse)

TRACKED = "alpha.pdf"
WORDS = ("amber", "reactor", "cooling", "channel", "valve", "pressure", "turbine", "coolant", "pump", "sensor")


def write_tracked(corpus, revision: int, parts: int = 20) -> None:
    """One page, a chunk per part: two upsert batches at BATCH_SIZE=16, so the model's u3 and u4 are distinct."""
    text = "\n".join(
        f"Part {p}\nEdition {revision}. " + " ".join(f"{WORDS[(revision + p + i) % len(WORDS)]}{p}x{i}" for i in range(6))
        for p in range(parts))
    with fitz.open() as pdf:
        pdf.new_page().insert_textbox(fitz.Rect(72, 72, 520, 760), text, fontsize=8)
        pdf.set_toc([[1, f"Part {p}", 1] for p in range(parts)])
        pdf.save(corpus / TRACKED, no_new_id=True)  # the same bytes in each process: the ids of the points follow from them


class World:
    c: Conformance  # set by the fixture once recording starts

    def __init__(self, tmp_path, monkeypatch, client=None, alias: str = ALIAS):
        from rosetta.ingest import run_ingest

        self.client = client if client is not None else PublishFake()
        self.alias = alias
        self.corpus = tmp_path / "corpus"
        self.corpus.mkdir()
        self.progress = tmp_path / "inventory.jsonl"
        self.monkeypatch = monkeypatch
        for key, value in (("EMBED_MODE", "hash"), ("ALLOW_HASH_MODE", "true"),
                           ("QDRANT_COLLECTION", alias), ("DENSE_DIM", "256"), ("EMBED_MODEL_REVISION", ""),
                           ("BATCH_SIZE", "16")):
            monkeypatch.setenv(key, value)
        if client is None:
            monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: self.client)
        write_tracked(self.corpus, 0)
        _write_source(self.corpus, "beta", TEXTS["beta"])

    def run(self, *extra: str):
        from rosetta.ingest import run_ingest

        try:
            return run_ingest.main(["--src", str(self.corpus), "--progress", str(self.progress), "--workers", "1",
                                    *extra])
        except RuntimeError as exc:
            return "refused: residue" if "unmarked residue" in str(exc) else f"raised: {exc}"[:200]

    def edit(self, revision: int) -> None:
        write_tracked(self.corpus, revision)
        self.c.environment("edit")

    def restore(self, data: bytes) -> None:
        (self.corpus / TRACKED).write_bytes(data)
        self.c.environment("revert")

    def change_other(self, text: str, name: str = "beta") -> None:
        _write_source(self.corpus, name, text)
        self.c.environment("another document changes")

    def serving(self) -> set[int]:
        """The tracked revisions the alias serves (independent of the projection's slot levels)."""
        shas = self.c.storage.shas
        return {shas.index(p["sha256"]) for p in self.c.storage._scroll(self.target()) if p.get("sha256") in shas}

    def target(self) -> str:
        return {a.alias_name: a.collection_name for a in self.client.get_aliases().aliases}[self.alias]


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    with recording(monkeypatch, w.client, ALIAS, w.progress, w.corpus, TRACKED) as conformance:
        w.c = conformance
        assert w.run() == 0  # the first publication is the model's initial state
        conformance.start()
        yield w
    print("\n".join(conformance.trace))


def test_edits_carries_and_reverts_conform(world):
    original = (world.corpus / TRACKED).read_bytes()
    world.edit(1)
    assert world.run() == 0
    assert world.c.converged() and world.serving() == {1}
    world.change_other("The blue reactor now uses the eastern cooling channel during regular operation.")
    assert world.run() == 0  # the tracked document is carried
    assert world.c.converged() and world.serving() == {1}
    world.restore(original)
    assert world.run() == 0
    assert world.c.converged() and world.serving() == {0}
    assert world.run() == 0  # the steady rerun writes nothing the model sees


# --- a crash right after each real step, then ordinary reruns ---------------------


def _tracked_batch(world, nth: int):
    """True on the nth upsert of tracked points into a data collection."""
    calls = []

    def when(collection, *args, points=(), **kwargs):
        if collection.endswith("__completions"):
            return False
        if any((p.payload or {}).get("sha256") == world.c.storage.shas[-1] for p in points):
            calls.append(collection)
            return len(calls) == nth
        return False
    return when


def _alpha_marker(*args, **kwargs):
    return kwargs.get("doc_id") == "alpha" and kwargs.get("carried_from") is None


def _carried(*args, **kwargs):
    return kwargs.get("carried_from") is not None


def _alpha_record(progress, record, *args, **kwargs):
    return record.path.endswith(TRACKED)


def _point(world, step: str):
    """Where step lives: (owner, attribute, predicate on the call)."""
    from rosetta.ingest import run_ingest

    return {
        "clone": (run_ingest, "ensure_staging", None),
        "u1": (run_ingest, "delete_revision_completions", None),
        "u2": (run_ingest, "delete_by_revision", None),
        "u3": (world.client, "upsert", _tracked_batch(world, 1)),
        "u4": (world.client, "upsert", _tracked_batch(world, 2)),
        "u5": (run_ingest, "write_completion", _alpha_marker),
        "append": (run_ingest, "append_record", _alpha_record),
        "cutover": (run_ingest, "clear_publish_state", None),
        "carry": (run_ingest, "write_completion", _carried),
        "carry2": (run_ingest, "delete_superseded_completions", None),
    }[step]


def _crash_after(patched, owner, name, when):
    real = getattr(owner, name)

    def crashed(*args, **kwargs):
        result = real(*args, **kwargs)
        if when is None or when(*args, **kwargs):
            raise KeyboardInterrupt  # the process dies right after this step
        return result
    patched.setattr(owner, name, crashed)


def _fail_at(patched, world, pc: str, owner, name, when):
    real = getattr(owner, name)

    def failing(*args, **kwargs):
        if when is None or when(*args, **kwargs):
            world.c.inject(pc)
            # The store's own error: the code decides by its type and status.
            raise UnexpectedResponse(500, f"injected failure at {pc}", b"", httpx.Headers())
        return real(*args, **kwargs)
    patched.setattr(owner, name, failing)


@pytest.mark.parametrize("step", ["clone", "u1", "u2", "u3", "u4", "u5", "append", "cutover"])
def test_a_crash_after_each_refresh_step_conforms_and_recovers(world, monkeypatch, step):
    world.edit(1)
    with monkeypatch.context() as patched:
        _crash_after(patched, *_point(world, step))
        with pytest.raises(KeyboardInterrupt):
            world.run()
    assert world.run() == 0
    assert world.c.converged() and world.serving() == {1}
    assert world.run() == 0


@pytest.mark.parametrize("step", ["carry", "carry2"])
def test_a_crash_inside_the_carry_conforms_and_recovers(world, monkeypatch, step):
    world.edit(1)
    assert world.run() == 0
    world.change_other("The blue reactor now uses the eastern cooling channel during regular operation.")
    with monkeypatch.context() as patched:
        _crash_after(patched, *_point(world, step))
        with pytest.raises(KeyboardInterrupt):
            world.run()
    assert world.run() == 0
    assert world.c.converged() and world.serving() == {1}


# --- an injected fault at each storage or worker call, then two reruns -----------

# A failure before the lineage delete leaves a failure record that names the
# new revision or none; lineage also reads the path's complete history, so the
# next run replaces the old revision. Every fault recovers on the rerun.
FAULTS = ("parse", "u0", "u1", "u2", "u3", "u4", "u5")


def _fault_point(world, pc: str):
    from rosetta.ingest import run_ingest

    return {
        "parse": (run_ingest, "embed_batch", None),
        "u0": (run_ingest, "is_doc_complete", None),
        "u1": (run_ingest, "delete_revision_completions", None),
        "u2": (run_ingest, "delete_by_revision", None),
        "u3": (world.client, "upsert", _tracked_batch(world, 1)),
        "u4": (world.client, "upsert", _tracked_batch(world, 2)),
        "u5": (run_ingest, "write_completion", _alpha_marker),
    }[pc]


@pytest.mark.parametrize("pc", FAULTS)
def test_a_fault_at_each_step_conforms_and_the_model_predicts_the_rerun(world, monkeypatch, pc):
    world.edit(1)
    with monkeypatch.context() as patched:
        _fail_at(patched, world, pc, *_fault_point(world, pc))
        assert world.run() == 1
    assert [world.run(), world.run()] == [0, 0] and world.serving() == {1}
    assert world.c.converged()


class _MeetingLock:
    """The checker's lock, telling when a thread waits for it or has moved the model past `judged`."""

    def __init__(self, checker):
        self.checker, self.lock, self.judged, self.met = checker, checker.lock, None, threading.Event()

    def __enter__(self):
        if not self.lock.acquire(blocking=False):
            self.met.set()
            self.lock.acquire()

    def __exit__(self, *exc):
        if self.judged is not None and self.checker.candidates is not self.judged:
            self.met.set()
        self.lock.release()


def test_another_changed_documents_failure_conforms_and_recovers(world, monkeypatch):
    # A changed other document fails beside the edit; the complete history keeps its lineage,
    # so the rerun replaces its old revision too: the model's other-document fault. The threads are
    # held so that the tracked document is written while the checker judges that fault, and is
    # recorded after it. The waits end at once; their 60 s only keep a broken run from hanging.
    from rosetta.ingest import run_ingest

    world.edit(1)
    world.change_other("The blue reactor now uses the eastern cooling channel during regular operation.")
    lock, judging, recorded, failing = _MeetingLock(world.c), threading.Event(), threading.Event(), []
    silent, invalidate = world.c._silent, run_ingest.delete_revision_completions
    write_marker, append = run_ingest.write_completion, run_ingest.append_record

    def fails(chunks, *args, **kwargs):
        if other := any("blue reactor" in c.text for c in chunks):
            failing.append(threading.get_ident())
        return other

    def judge():
        states = silent()
        if threading.get_ident() in failing:
            lock.judged = world.c.candidates
            judging.set()
            lock.met.wait(60)
        return states

    def first_write(*args, **kwargs):
        judging.wait(60)
        return invalidate(*args, **kwargs)

    def last_write(*args, **kwargs):
        recorded.wait(60)
        return write_marker(*args, **kwargs)

    def record_it(progress, record):
        append(progress, record)
        recorded.set()

    with monkeypatch.context() as patched:
        for owner, name, held in ((world.c, "lock", lock), (world.c, "_silent", judge),
                                  (run_ingest, "delete_revision_completions", first_write),
                                  (run_ingest, "write_completion", last_write), (run_ingest, "append_record", record_it)):
            patched.setattr(owner, name, held)
        _fail_at(patched, world, "other", run_ingest, "embed_batch", fails)
        assert world.run() == 1
    assert lock.met.is_set()
    rows = [json.loads(line) for line in world.progress.read_text().splitlines()[-2:]]
    assert [(row["path"].rpartition("/")[2], row["status"]) for row in rows] == [("beta.pdf", "error"), (TRACKED, "upserted")]
    assert world.run() == 0
    assert world.c.converged() and world.serving() == {1}


def _other_failure(world, monkeypatch):
    # A new document fails once beside the edit: it has no lineage to lose, so
    # its failure is the model's other-document fault and nothing more.
    from rosetta.ingest import run_ingest

    world.edit(1)
    world.change_other("The green reactor uses the upper cooling channel during regular operation.", "gamma")
    with monkeypatch.context() as patched:
        _fail_at(patched, world, "other", run_ingest, "embed_batch",
                 lambda chunks, *a, **k: any("green reactor" in c.text for c in chunks))
        assert world.run() == 1


def test_another_documents_failure_then_the_planner_skip_conforms(world, monkeypatch):
    _other_failure(world, monkeypatch)
    assert world.run() == 0  # resumes: the tracked document is skipped by the planner
    assert all(any(step.startswith("R: plan: record and marker of 1 verify: skip") for step in path)
               for path in world.c.candidates.values())
    assert world.c.converged() and world.serving() == {1}


# --- records that do not name the published revision: the history keeps lineage -----


def test_a_dry_run_then_ordinary_runs_conform_and_recover(world):
    world.edit(1)
    assert world.run("--dry-run") == 0
    assert [world.run(), world.run()] == [0, 0]
    assert world.c.converged() and world.serving() == {1}


def test_a_hand_rollback_then_ordinary_runs_conform_and_recover(world):
    from rosetta.config import Settings
    from rosetta.ingest.qdrant_io import swap_alias_to

    first = world.target()
    world.edit(1)
    assert world.run() == 0
    swap_alias_to(world.client, Settings(_env_file=None, qdrant_collection=ALIAS), first, world.target())
    assert world.serving() == {0}
    assert [world.run(), world.run()] == [0, 0]
    assert world.c.converged() and world.serving() == {1}


def test_an_empty_revision_then_a_fixed_file_conforms_and_recovers(world):
    from rosetta.ingest.publish import publish_state_path

    with fitz.open() as pdf:
        pdf.new_page()
        pdf.save(world.corpus / TRACKED, no_new_id=True)
    world.c.environment("edit to an empty document")
    assert world.run() == 1
    publish_state_path(world.progress, ALIAS).unlink()
    world.c.environment("operator removes the sidecar")
    world.edit(2)
    assert [world.run(), world.run()] == [0, 0]
    assert world.c.converged() and world.serving() == {2}


def test_a_lost_progress_file_conforms(world, monkeypatch):
    from rosetta.ingest import run_ingest

    world.edit(1)
    assert world.run() == 0
    world.progress.unlink()
    world.c.environment("operator loses the progress file")
    world.edit(2)
    # This run is refused before its first step, so it is no run of the model
    # (tests/test_ingest_publish.py); the refusal modelled is the one at the end.
    monkeypatch.setattr(run_ingest, "_refuse_before_embedding", lambda *a, **k: None)
    # Without lineage the refresh keeps the committed revision 1 beside 2
    # (it never overwrites a committed sibling): refused, and the model agrees
    # no ordinary run recovers (its lost-ledger configuration skips the goal:
    # the recovery is the operator's, docs/ingest.md).
    assert world.run() == "refused: residue"
    assert world.c.stuck() and world.serving() == {1}


# The event each mutant must fail on (the real step it changes in brackets).
NO_STEP = "the model has no step to the observed state"
MUTANT = {
    "clone": f"^delete: {NO_STEP}",  # the completions copy loses the tracked marker
    "plan": f"^append_record: {NO_STEP}",  # should_skip never skips: the re-parse records `skipped`
    "carry": f"^delete: {NO_STEP}",  # _write_carries drops the ancestor marker first
    "u0": f"^delete: {NO_STEP}",  # is_doc_complete never true: the refresh drops a valid marker
    "u1": f"^delete: {NO_STEP}",  # no delete_revision_completions: lineage points go under a marker
    "u2": f"^upsert: {NO_STEP}",  # no delete_by_revision: the new revision lands beside the old
    "u3": f"^upsert: {NO_STEP}",  # a lost batch, verification bypassed: a marker over partial points
    "u5": f"^append_record: {NO_STEP}",  # no write_completion: `upserted` recorded with no marker
    "append": "^run ended where the model cannot finish silently",  # no append_record
    "gate": f"^update_collection_aliases: {NO_STEP}",  # cutover over unmarked residue
}


# --- teeth: the real code with one step changed, in this test only ------------------


def test_a_clone_that_loses_the_tracked_marker_does_not_conform(world, monkeypatch):
    from qdrant_client import models

    from rosetta.ingest import publish

    transfer = publish._transfer_staging_metadata

    def lossy(client, settings, staging_settings, live):
        transfer(client, settings, staging_settings, live)
        control = staging_settings.qdrant_collection + "__completions"
        ids = [p.id for p in client.scroll(control, limit=256, with_payload=True)[0]
               if (p.payload or {}).get("doc_id") == "alpha"]
        client.delete(control, points_selector=models.PointIdsList(points=ids), wait=True)

    # Only another document changes: the tracked one must be carried. (Were it
    # edited, the lost marker would be indistinguishable from its refresh.)
    world.change_other("The blue reactor now uses the eastern cooling channel during regular operation.")
    monkeypatch.setattr(publish, "_transfer_staging_metadata", lossy)
    with pytest.raises(Disagreement, match=MUTANT["clone"]):
        world.run()


def test_a_planner_that_never_skips_does_not_conform(world, monkeypatch):
    from rosetta.ingest import run_ingest

    _other_failure(world, monkeypatch)
    monkeypatch.setattr(run_ingest, "should_skip", lambda *a, **k: False)
    with pytest.raises(Disagreement, match=MUTANT["plan"]):
        world.run()


def test_a_carry_that_drops_the_ancestor_marker_first_does_not_conform(world, monkeypatch):
    from rosetta.ingest import run_ingest

    def reversed_carries(client, settings, carries, *, ancestor, rules_v, src_labels, stats):
        for carry in carries:
            m = carry.marker
            generation = run_ingest.doc_generation_id(settings, m.sha256, rules_v, src_labels)
            run_ingest.delete_superseded_completions(client, settings, m.doc_id, m.source_rev, keep_id=(
                run_ingest.completion_point_id(settings.qdrant_collection, m.doc_id, m.source_rev, generation)))
            run_ingest.write_completion(
                client, settings, doc_id=m.doc_id, sha256=m.sha256, rules_v=rules_v, source_labels=src_labels,
                source_rev=m.source_rev, expected_chunks=m.expected_chunks, chunk_ids_digest=m.chunk_ids_digest,
                content_digest=m.content_digest, carried_from=ancestor)
            stats.files_ok += 1
            stats.carried += 1

    world.edit(1)
    assert world.run() == 0
    world.change_other("The blue reactor now uses the eastern cooling channel during regular operation.")
    monkeypatch.setattr(run_ingest, "_write_carries", reversed_carries)
    with pytest.raises(Disagreement, match=MUTANT["carry"]):
        world.run()


def test_an_upsert_stage_that_never_skips_does_not_conform(world, monkeypatch):
    from rosetta.ingest import run_ingest

    world.edit(1)
    with monkeypatch.context() as patched:
        _crash_after(patched, *_point(world, "u5"))  # marker written, no record
        with pytest.raises(KeyboardInterrupt):
            world.run()
    monkeypatch.setattr(run_ingest, "is_doc_complete", lambda *a, **k: False)
    with pytest.raises(Disagreement, match=MUTANT["u0"]):
        world.run()


def test_a_refresh_that_keeps_the_lineage_markers_does_not_conform(world, monkeypatch):
    from rosetta.ingest import run_ingest

    world.edit(1)
    monkeypatch.setattr(run_ingest, "delete_revision_completions", lambda *a, **k: None)
    with pytest.raises(Disagreement, match=MUTANT["u1"]):
        world.run()


def test_a_refresh_that_keeps_the_lineage_points_does_not_conform(world, monkeypatch):
    from rosetta.ingest import run_ingest

    world.edit(1)
    monkeypatch.setattr(run_ingest, "delete_by_revision", lambda *a, **k: None)
    with pytest.raises(Disagreement, match=MUTANT["u2"]):
        world.run()


def test_a_lost_batch_is_refused_by_the_read_back_and_does_not_conform_without_it(world, monkeypatch):
    from rosetta.ingest import run_ingest

    real, real_verify, lost = run_ingest.upsert_chunks, run_ingest.verify_doc_points, []

    def first_batch_only(client, settings, parsed, chunks, vectors, *args, **kwargs):
        real(client, settings, parsed, chunks[:16], vectors[:16], *args, **kwargs)
        lost.append(parsed.doc_id)
        return len(chunks)

    def read_back(*args, **kwargs):
        if lost:
            world.c.inject("u4")
        return real_verify(*args, **kwargs)

    world.edit(1)
    with monkeypatch.context() as patched:
        patched.setattr(run_ingest, "upsert_chunks", first_batch_only)
        patched.setattr(run_ingest, "verify_doc_points", read_back)
        assert world.run() == 1
    assert world.run() == 0
    assert world.c.converged() and world.serving() == {1}
    world.edit(2)
    monkeypatch.setattr(run_ingest, "upsert_chunks", first_batch_only)
    monkeypatch.setattr(run_ingest, "verify_doc_points", lambda *a, **k: True)
    with pytest.raises(Disagreement, match=MUTANT["u3"]):
        world.run()


def test_a_refresh_without_its_marker_does_not_conform(world, monkeypatch):
    from rosetta.ingest import run_ingest

    real = run_ingest.write_completion
    world.edit(1)
    monkeypatch.setattr(run_ingest, "write_completion",
                        lambda *a, **k: None if _alpha_marker(*a, **k) else real(*a, **k))
    with pytest.raises(Disagreement, match=MUTANT["u5"]):
        world.run()


def test_a_run_that_does_not_record_the_document_does_not_conform(world, monkeypatch):
    from rosetta.ingest import run_ingest

    real = run_ingest.append_record
    world.edit(1)
    monkeypatch.setattr(run_ingest, "append_record",
                        lambda progress, record: None if record.path.endswith(TRACKED) else real(progress, record))
    with pytest.raises(Disagreement, match=MUTANT["append"]):
        world.run()


def test_a_gate_without_its_residue_guards_does_not_conform(world, monkeypatch):
    # Two guards refuse unmarked points at the cutover: the residue audit of
    # the coverage gate and the source catalog's revision-to-marker match. (A third
    # refuses this run before it embeds; the two are the proof at the end.)
    # The residue: a lineage-less refresh after a lost progress file keeps the
    # committed revision 1 beside 2.
    from rosetta.ingest import catalog, publish, run_ingest

    monkeypatch.setattr(run_ingest, "_refuse_before_embedding", lambda *a, **k: None)
    world.edit(1)
    assert world.run() == 0
    world.progress.unlink()
    world.c.environment("operator loses the progress file")
    world.edit(2)
    finalize = catalog._finalize_source_catalog
    monkeypatch.setattr(publish, "audit_unmarked_residue", lambda *a, **k: [])
    monkeypatch.setattr(catalog, "_finalize_source_catalog",
                        lambda markers, acc: finalize(markers, {r: a for r, a in acc.items() if r in markers}))
    with pytest.raises(Disagreement, match=MUTANT["gate"]):
        world.run()


def test_ledger_projection_reads_raw_jsonl_independently(tmp_path, monkeypatch):
    import ast
    import inspect

    from rosetta.ingest import inventory
    from tests.specs import completion_conformance
    from tests.specs.completion_conformance import Storage

    tree = ast.parse(inspect.getsource(completion_conformance))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(not alias.name.startswith("rosetta.ingest.inventory") for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("rosetta.ingest.inventory")
            if mod == "rosetta.ingest":
                assert all(alias.name != "inventory" for alias in node.names)

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("conformance projection must not invoke product inventory parser")

    monkeypatch.setattr(inventory, "load_inventory", _forbidden)
    monkeypatch.setattr(inventory.InventoryRecord, "model_validate_json", _forbidden)

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    progress = tmp_path / "inventory.jsonl"
    sha0, sha1 = "a" * 64, "b" * 64
    rev0, rev1 = f"v|p|1|{sha0}", f"v|p|1|{sha1}"
    tracked_path = str(corpus / TRACKED)
    storage = Storage(client=None, alias=ALIAS, progress=progress, corpus=corpus, tracked=TRACKED, shas=[sha0, sha1])

    progress.write_text("\n".join(json.dumps(row) for row in (
        {"path": str(corpus / "beta.pdf"), "status": "upserted", "sha256": "c" * 64, "source_rev": "v|p|1|" + "c" * 64},
        {"path": tracked_path, "status": "upserted", "sha256": sha0, "source_rev": rev0},
        {"path": tracked_path, "status": "error", "sha256": "", "source_rev": None},
    )) + "\n", encoding="utf-8")
    assert storage._ledger() == (("error", None, None), frozenset({0}))

    with progress.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"path": tracked_path, "status": "upserted", "sha256": sha1, "source_rev": rev1}) + "\n")
    assert storage._ledger() == (("upserted", 1, 1), frozenset({0, 1}))

    valid = json.dumps({"path": tracked_path, "status": "upserted", "sha256": sha0, "source_rev": rev0})
    malformed_cases = (
        (f"{valid}\n{{truncated\n", "not valid JSON"),
        (f"{valid}\n[1, 2]\n", "not a JSON object"),
        (f"{valid}\n" + json.dumps({"status": "upserted", "sha256": sha0}) + "\n", "invalid path"),
        (f"{valid}\n" + json.dumps({"path": tracked_path, "sha256": sha0}) + "\n", "invalid status"),
        (f"{valid}\n" + json.dumps({"path": tracked_path, "status": "pending", "sha256": sha0}) + "\n", "invalid status"),
        (f"{valid}\n" + json.dumps({"path": tracked_path, "status": "upserted"}) + "\n", "invalid sha256"),
        (f"{valid}\n" + json.dumps({"path": tracked_path, "status": "upserted", "sha256": sha0, "source_rev": 123}) + "\n",
         "invalid source_rev"),
        (f"{valid}\n" + json.dumps({"path": f"/other/{TRACKED}", "status": "upserted", "sha256": sha1, "source_rev": rev1}) + "\n",
         "multiple paths"),
    )
    for payload, pattern in malformed_cases:
        progress.write_text(payload, encoding="utf-8")
        with pytest.raises(Disagreement, match=pattern):
            storage._ledger()
