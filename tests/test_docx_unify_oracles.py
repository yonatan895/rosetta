"""docx_unify against model-level oracles: 48 generated documents (8 style families x 6
variants, English and Hebrew) and 12 hand-written packages with hand-written expectations.

Guarantees held here (each assertion names its own): the name travels with the step; order
and step numbers survive; no silent loss (every oracle phrase is in the rendered document,
nothing that must not appear is); an image is never silently dropped; the word check passes on
every document the tool renders."""

from __future__ import annotations

import collections
import hashlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from tests.helpers_docx_gen import HE_NUM, generate
from tests.helpers_docx_oracle import model_of, pack, run_pipeline, structure_score, text_presence

HANDWRITTEN = Path(__file__).parent / "fixtures" / "docx_unify" / "handwritten"
# A regression floor, not an unseen measure: the prototype's rules were tuned once on this set
# before the tool was written, and these are its scores then. A rule change may raise these
# floors; it must never lower them.
HAND_FLOOR = {"procs_found": 29, "steps_found": 118, "title_ok": 11}
Runs = tuple[dict[str, dict[str, Any]], dict[str, collections.Counter[str]]]


def _scored(documents: Iterable[tuple[Path, dict[str, Any]]], work: Path) -> Runs:
    """Each document's run with its oracle, and the scores by language. All in one folder: near-duplicates are looked
    for across it."""
    runs: dict[str, dict[str, Any]] = {}
    totals: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for docx, exp in documents:
        run = runs[docx.stem] = run_pipeline(docx, work, f"SITE-{docx.stem.removeprefix('SITE-').upper()}") | {"expect": exp}
        images, total = run["doc"]["counts"]["images"], totals[exp.get("language", "en")]
        total.update(structure_score(model_of(run["doc"], run["roles"]), exp))
        total.update(text_presence(run["markdown"], exp))
        total.update(docs=1, all_steps_exit_0=run["codes"] == [0, 0, 0, 0], word_check_pass=run["report"]["word_check"]["result"] == "pass",
                     images_ok=(images.get("total", 0), images.get("without_text", 0)) == (exp["images"]["total"], exp["images"]["without_any_text"]))
    return runs, totals


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory) -> Runs:
    return _scored(generate(tmp_path_factory.mktemp("generated")).items(), tmp_path_factory.mktemp("work"))


def test_generated_english_procedures_file_every_text_step_and_flag_every_image_only_step(generated: Runs) -> None:
    """The name travels with the step; an image is never silently dropped."""
    en = generated[1]["en"]
    assert en["docs"] == 36
    assert (en["procs_found"], en["extra_procs"]) == (en["procs"], 0) == (60, 0)
    assert (en["steps_found"] - en["img_only_flagged"], en["steps"] - en["img_only"]) == (518, 518)
    assert (en["img_only_flagged"], en["img_only"]) == (6, 6)
    assert en["labels_ok"] == en["steps"]  # the number Word printed, on every step
    assert (en["warnings_in_proc"], en["pre_in_proc"]) == (en["warnings"], en["pre"])


def test_generated_hebrew_families_meet_the_same_oracle(generated: Runs) -> None:
    """Every step number is the one Word prints, or is not printed and flagged: the generated
    Hebrew lists use hebrew1, which prints 1-11, 15, 16 and the round tens; the values whose letter
    order the standard does not settle (12-14, 17-19, the other combined values) are flagged,
    exactly as many as the generator wrote."""
    runs, he = generated[0], generated[1]["he"]
    assert he["docs"] == 12
    assert (he["procs_found"], he["extra_procs"], he["steps_found"]) == (he["procs"], 0, he["steps"])
    settled = {*range(1, 12), 15, 16, *range(20, 100, 10), 100, 200, 300, 400, 123}
    unsettled_labels = {label for n, label in HE_NUM.items() if n not in settled}
    unrendered = 0
    for stem, run in runs.items():
        flagged = [x["num_unrendered"] for x in run["doc"]["lines"] if x.get("num_unrendered")]
        assert flagged == ["hebrew1_out_of_range"] * len(flagged), stem
        assert not flagged or "unrendered_numbering" in run["report"]["needs_person_because"]
        assert len(flagged) == sum(step["label"] in unsettled_labels for proc in run["expect"]["procedures"] for step in proc["steps"]), stem
        unrendered += len(flagged)
    assert unrendered > 0 and he["labels_ok"] + unrendered == he["steps"]
    assert he["img_only_flagged"] == he["img_only"] == 2


def test_generated_documents_lose_and_add_no_word(generated: Runs) -> None:
    """No silent loss; the word check passes on every document."""
    for group in generated[1].values():
        assert {group[key] for key in ("all_steps_exit_0", "word_check_pass", "images_ok", "title_ok")} == {group["docs"]}
        assert (group["lost"], group["leaked"], group["decoys_as_heading"]) == (0, 0, 0)


def test_a_stale_copy_is_reported_as_a_near_duplicate_of_its_current_copy(generated: Runs) -> None:
    for stem, run in generated[0].items():
        current = run["expect"]["near_duplicate_of"]
        assert [n["lines_file"] for n in run["report"]["near_duplicates"]] == ([f"{current}.lines.json"] if current else []), stem
        assert run["report"]["needs_person"] or not current


@pytest.fixture(scope="module")
def handwritten(tmp_path_factory: pytest.TempPathFactory) -> Runs:
    src = tmp_path_factory.mktemp("hand")
    return _scored(((pack(HANDWRITTEN / stem, src / f"{stem}.docx"), json.loads((HANDWRITTEN / f"{stem}.expect.json").read_text(encoding="utf-8")))
                    for stem in (f"doc{n:02d}" for n in range(1, 13))), tmp_path_factory.mktemp("hand-work"))


def test_handwritten_expectations_are_the_frozen_ones() -> None:
    sums = dict(line.split()[::-1] for line in (HANDWRITTEN / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.startswith("#"))
    for name in (f"doc{n:02d}.expect.json" for n in range(1, 13)):
        assert hashlib.sha256((HANDWRITTEN / name).read_bytes()).hexdigest() == sums[name], name


def test_handwritten_documents_lose_and_add_no_word_and_hold_the_first_run_floor(handwritten: Runs) -> None:
    """No silent loss on documents written by someone who never saw the reader."""
    total = sum(handwritten[1].values(), collections.Counter())
    assert total["docs"] == total["all_steps_exit_0"] == total["word_check_pass"] == total["images_ok"] == 12
    assert (total["phrases"], total["lost"], total["leaked"]) == (267, 0, 0)
    assert (total["img_only_flagged"], total["img_only"]) == (2, 2)
    assert (total["procs"], total["steps"]) == (32, 130)
    assert {key: total[key] for key, floor in HAND_FLOOR.items() if total[key] < floor} == {}
    assert total["decoys_as_heading"] <= 1


def test_handwritten_stale_copy_and_pending_changes_need_a_person(handwritten: Runs) -> None:
    reports = {stem: run["report"] for stem, run in handwritten[0].items()}
    assert [n["lines_file"] for n in reports["doc11"]["near_duplicates"]] == ["doc10.lines.json"]
    assert "pending_tracked_changes" in reports["doc06"]["needs_person_because"]
    assert reports["doc06"]["comments"] == 2
    assert reports["doc07"]["right_to_left_lines"] > 0
