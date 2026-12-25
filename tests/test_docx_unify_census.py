"""docx_unify against packages and expectations written apart from the tool, from the file
format and the independent review: no word of a Word document is lost or renumbered without the
tool saying so.

Two sets under tests/fixtures/docx_unify/: census/ (every construct that can hold document text:
carried, or counted under a named reason, with the hand-counted text elements and attribute values
per part) and
numbering/ (the label Word prints per ECMA-376 for each numbered item, and whether this tool may
print it or must flag it). Their README.txt files say how they were written. The expectations
were committed before the tool's fix ran on them; a disagreement found later goes back to the
spec, never to the tool's output."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from rosetta.tools.docx_unify import extract as ex
from tests.helpers_docx_oracle import pack, run_pipeline

FIXTURES = Path(__file__).parent / "fixtures" / "docx_unify"
CASES = sorted(p for d in ("census", "numbering") for p in (FIXTURES / d).glob("*.expect.json"))
BODY = ("body", "cell", "textbox", "footnote", "endnote")


def _units_by_part(docx: Path, unit: str) -> dict[str, int]:
    """The text elements ("text") or attribute values ("value") of each part that holds document text."""
    with zipfile.ZipFile(docx) as z:
        counted = {name: sum(kind == unit for _, kind in ex._units(ET.fromstring(z.read(name)))) for name in z.namelist()
                   if name.endswith(".xml") and not name.startswith(("docProps/", "customXml/", "[Content_Types]"))}
    return {name: count for name, count in counted.items() if count}


@pytest.mark.parametrize("expect_path", CASES, ids=lambda p: f"{p.parent.name}/{p.name.removesuffix('.expect.json')}")
def test_every_word_is_carried_or_counted_and_every_number_is_words_or_flagged(expect_path: Path, tmp_path: Path) -> None:
    """The census balances, nothing carried that must not be, every flagged
    reason is reported, and every label is what Word prints or is not printed and flagged."""
    expect, stem = json.loads(expect_path.read_text(encoding="utf-8")), expect_path.name.removesuffix(".expect.json")
    docx = pack(expect_path.parent / stem, tmp_path / f"{stem}.docx")
    run = run_pipeline(docx, tmp_path / "work", "SITE-" + stem.upper().replace("_", "-"))
    assert run["codes"] == [0, 0, 0, 0]
    lines, counts = run["doc"]["lines"], run["doc"]["counts"]
    body = [x for x in lines if x["where"] in BODY]
    text = "\n".join("\n".join([x["text"]] if x["kind"] == "p" else [c for row in x["rows"] for c in row]) for x in body)
    margins = [x["text"] for x in lines if x["where"] in ("header", "footer")]
    end = 0
    for phrase in expect["carried_in_order"]:
        assert phrase in text[end:], phrase
        end = text.index(phrase, end) + len(phrase)
    assert [phrase for phrase in expect["carried_header_footer"] if not any(phrase in m for m in margins)] == []
    assert [phrase for phrase in expect["must_not_appear"] if phrase in "\n".join([text, *margins, run["markdown"]])] == []
    assert sum(len(x["images"]) for x in body) == expect["image_markers"]
    for item in expect["labels"]:
        # A bullet prints no number (a list item, ""); "none" prints nothing (not a list item); a number the tool may not print is flagged.
        want = ("", True) if item["expect"] != "label" else (None if item["format"] == "none" else item["word_label"] or "", False)
        assert [(x["num_label"], bool(x["num_unrendered"])) for x in lines if x["kind"] == "p" and x["text"] == item["text"]] == [want], item
    census = counts["census"]
    also = {"unrendered_number_format": counts["unrendered_numbering"], "empty_numbered_items": counts["empty_numbered_items"]}
    assert {*census["flagged"], *(flag for flag, count in also.items() if count)} == {*expect["flags"]}
    assert run["report"].get("needs_person") or not expect["needs_person"]
    assert census["balanced"], (census["unaccounted"], census["counted_twice"])
    for unit, want in (("text", expect["census"]), ("value", expect.get("census_values", {}))):
        assert _units_by_part(docx, unit) == want and census[unit]["total"] == sum(want.values())


def test_both_sets_are_present() -> None:
    assert len([p for p in CASES if p.parent.name == "census"]) >= 30
    assert len([p for p in CASES if p.parent.name == "numbering"]) >= 22
