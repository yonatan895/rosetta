"""Generic PDFs (no IBM form number, no outline) must still ingest."""

import random
import re
import time
from pathlib import Path
from typing import Any

import pymupdf
import pytest

from rosetta.ingest.chrome import strip_chrome
from rosetta.ingest.chunk import make_chunks
from rosetta.ingest.ibm_pdf import (
    extract_page_texts_counted,
    parse_pdf,
    resolve_doc_id,
    sha256_file,
)
from rosetta.ingest.payload import point_payload
from rosetta.ingest.walk import detect_vendor, infer_from_path


def test_plain_pdf_uses_filename_stem_and_chunks_without_outline(plain_pdf):
    import pymupdf

    parsed = parse_pdf(plain_pdf)
    assert parsed.doc_id == "widget-guide"
    assert parsed.vendor == "unknown"
    assert parsed.title
    assert parsed.toc == ()
    doc = pymupdf.open(plain_pdf)
    try:
        texts = [p.get_text() for p in doc]
        labels = [p.get_label() for p in doc]
    finally:
        doc.close()
    chunks = make_chunks(parsed, strip_chrome(texts), labels)
    assert chunks
    bodies = " ".join(c.text for c in chunks).lower()
    assert "widget" in bodies or "torque" in bodies
    assert all(len(c.chunk_id) == 36 for c in chunks)


def test_path_layout_vendor_product_version(tmp_path, plain_pdf):
    import shutil

    dest = tmp_path / "acme" / "widget" / "1.0" / "guide.pdf"
    dest.parent.mkdir(parents=True)
    shutil.copy(plain_pdf, dest)
    v, p, ver = infer_from_path(dest, tmp_path)
    assert (v, p, ver) == ("acme", "widget", "1.0")
    parsed = parse_pdf(dest, corpus_root=tmp_path)
    # The layout supplies product and version but not vendor (no marker below the root).
    assert parsed.vendor == "unknown"
    assert parsed.product == "widget"
    assert parsed.version == "1.0"



def test_path_layout_applies_only_at_exactly_four_levels(tmp_path, plain_pdf):
    # An IBM kit tree (kit/form/doc/pdf/x.pdf) must not have its folder names read as product/version.
    import shutil

    kit = ("zos_v22_pdfs", "zosv2r2kitpdfs", "c27843006", "SC27-8430-06", "pdf")
    for depth in (6, 5, 3, 2, 1):
        root = tmp_path / f"depth{depth}"
        dest = root.joinpath(*kit[: depth - 1], "guide.pdf")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(plain_pdf, dest)
        assert infer_from_path(dest, root) == ("unknown", "unknown", ""), depth
        parsed = parse_pdf(dest, corpus_root=root)
        assert (parsed.product, parsed.version) == (None, None), depth

def test_detect_vendor_reads_only_the_path_below_the_corpus_root(tmp_path):
    # Markers in the mount never decide the vendor; "/ca/" still matches a top-level directory.
    for mount in ("precisely", "bmc-share", "ca", "plain"):
        root = tmp_path / mount
        assert detect_vendor(root / "manual.pdf", root) == "unknown"
        assert detect_vendor(root / "IBM" / "zOS" / "2.5" / "x.pdf", root) == "IBM"
        assert detect_vendor(root / "ca" / "x.pdf", root) == "Broadcom"
        assert detect_vendor(root / "ca-7" / "ibm" / "x.pdf", root) == "Broadcom"
    assert detect_vendor(tmp_path / "elsewhere" / "ibm.pdf", tmp_path / "plain") == "unknown"
    assert detect_vendor(tmp_path / "precisely" / "x.pdf", None) == "unknown"
    assert detect_vendor(tmp_path / "plain" / "redhat-guide.pdf", None) == "Red Hat"


# The version pattern the first-pages scan used before it read a blank run once (its cost grew
# with the square of a run of blanks after "V" and digits). The scan must find exactly the same
# matches and groups for every text.
_VR_AS_BEFORE = re.compile(r"\bV(\d+)\s*\.?\s*R(\d+)\b")


def _vr_matches(pattern: re.Pattern[str], text: str) -> list[tuple[tuple[int, int], tuple[Any, ...]]]:
    return [(m.span(), m.groups()) for m in pattern.finditer(text)]


def test_the_version_pattern_matches_every_text_as_the_pattern_it_replaces():
    from itertools import product

    from rosetta.ingest.ibm_pdf import GENERIC_VR_RE

    alphabet = ("V", "v", "R", "1", "\N{ARABIC-INDIC DIGIT THREE}", " ", "\n", "\N{NO-BREAK SPACE}", ".", "x")
    checked = 0
    for length in range(7):
        for chars in product(alphabet, repeat=length):
            text = "".join(chars)
            assert _vr_matches(GENERIC_VR_RE, text) == _vr_matches(_VR_AS_BEFORE, text), repr(text)
            checked += 1
    assert checked == sum(len(alphabet) ** n for n in range(7))
    blanks = [chr(c) for c in range(0x3001) if chr(c).isspace()]
    pieces = ("V", "R", "V1", "R2", "12", ".", ". ", "x", "_", "z/OS ", *blanks)
    rng = random.Random(20261209)
    for _ in range(20_000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 30)))
        assert _vr_matches(GENERIC_VR_RE, text) == _vr_matches(_VR_AS_BEFORE, text), repr(text)


def test_a_long_blank_run_after_a_version_start_is_scanned_in_linear_time():
    """The replaced pattern took about five seconds on these runs; the scan now takes a few
    milliseconds."""
    from rosetta.ingest.ibm_pdf import GENERIC_VR_RE

    texts = ["V1" + " " * 100_000 + "x", "V1" + " " * 50_000 + "." + " " * 50_000 + "x"]
    started = time.perf_counter()
    assert [GENERIC_VR_RE.search(text) for text in texts] == [None, None]
    assert time.perf_counter() - started < 1.0


def _pdf(path: Path, pages: list[str], title: str = "", sections: list[int] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    for text in pages:
        doc.new_page().insert_text((72, 72), text, fontsize=9)
    doc.set_metadata({"title": title})
    doc.set_toc([[1, f"Section {page}", page] for page in sections or []])
    doc.save(path)
    doc.close()
    return path


@pytest.fixture
def payloads(monkeypatch):
    """What ingest stores for a PDF: the parse worker's document and chunks as point payloads."""
    from rosetta.config import Settings
    from rosetta.ingest import run_ingest

    monkeypatch.setattr(run_ingest, "_load_worker_settings", lambda: Settings(embed_mode="hash", _env_file=None))

    def read(path: Path, corpus_root: Path | None = None) -> list[dict[str, Any]]:
        root = str(corpus_root or path.parent)
        record, parsed, chunks, *_ = run_ingest._parse_one((str(path), None, None, None, root, sha256_file(path), False, None))
        assert record.status != "error" and chunks, record.error
        return [point_payload(parsed, c, "rules") for c in chunks]

    return read


_BODY = "The widget turns until the operator stops it."


@pytest.mark.parametrize(("name", "cover", "second", "expected"), [
    # The number of the edition it replaces stands as often, and sorts first.
    ("guide", "Widget Guide\nSC99-0002-02", "This edition replaces SC99-0002-00.", "SC99-0002-02"),
    ("guide", "Widget Guide\nSC99-0002-02", "Formerly SA99-0001-03.\nSee SA99-0001-03.", "SC99-0002-02"),
    # No usable number on the cover: the most frequent number, the lowest on a tie.
    ("guide", "Widget Guide", "SC99-0002-02\nThis edition replaces SC99-0002-00.", "SC99-0002-00"),
    ("guide", "Widget Guide\nSC99-0002-02\nSC99-0003-01", "SC99-0004-01\nSC99-0004-01", "SC99-0004-01"),
    ("guide", "News\nRead SC99-0002-02 first.", "SC99-0004-01\nSC99-0004-01", "SC99-0004-01"),
    ("guide", "Widget Guide", _BODY, "guide"),
    # A cover number without its edition: the full form of that number, not another number.
    ("guide", "Widget Guide\nSC99-0002", "SC99-0002-02\nSA99-0001-03\nSA99-0001-03", "SC99-0002-02"),
    ("guide", "Widget Guide\nSC99-0002", "SA99-0001-03\nSA99-0001-03", "SC99-0002"),
    ("SA99-0009-01_guide", "Widget Guide\nSC99-0002-02", _BODY, "SA99-0009-01"),
], ids=["replaced-edition", "older-book", "no-number", "two-numbers", "in-a-sentence", "none-anywhere",
        "edition-on-the-next-page", "no-edition-anywhere", "file-name"])
def test_a_document_goes_by_the_number_its_cover_states(tmp_path, name, cover, second, expected):
    """Planning and parsing read one number, so a collision is refused before any work."""
    path = _pdf(tmp_path / f"{name}.pdf", [cover, second])
    assert (parse_pdf(path).doc_id, resolve_doc_id(path)) == (expected, expected)


_NOTICE = "This edition applies to Version 2 Release 1 of z/OS (0000-ZOS) and to all subsequent releases."


@pytest.mark.parametrize(("title", "cover", "notice", "stored", "embedded"), [
    ("z/OS Widgets", "z/OS Widgets\nVersion 2 Release 1", f"Needs z/OS V1R13.\n{_NOTICE}", "2.1", "1.13"),
    ("Widgets V3R4", "Widgets\nVersion 3 Release 4", _BODY, "3.4", None),
    ("Widgets", "Widgets\nVersion 2 Release 1", "Needs z/OS V1R13.", None, "1.13"),
    ("Widgets V2R1", "Widgets\nVersion 2 Release 2", _NOTICE, None, None),
    ("Migrating from V1R1", "Migrating from V1R1 to V2R1", _NOTICE, None, "1.1"),
    ("Widgets for z/OS", "Widgets for z/OS\nMoving from z/OS V2R2\nVersion 3 Release 1",
     "This edition applies to Version 3 Release 1 of Widgets for z/OS.", None, "2.2"),
    # The pointed form, as covers print it, agrees with every other way to write the release.
    ("", "z/OS\n2.5\nWidgets", "This edition applies to Version 2 Release 5 of z/OS\N{REGISTERED SIGN} (0000-ZOS).", "2.5", "2.5"),
    ("", "z/OS\n3.1\nWidgets", "This edition applies to IBM\N{REGISTERED SIGN} z/OS\N{REGISTERED SIGN} 3.1 (0000-ZOS).", "3.1", "3.1"),
    ("Widget Server V5R6", "Widget Server\n5.6\nGuide", _BODY, "5.6", None),
    ("Widget Server Version 5.6", "Widget Server\nVersion 5.6.0", _BODY, "5.6", None),
    ("", "z/OS Widget Server\n3.1", "This edition applies to 3.1 of z/OS\N{REGISTERED SIGN} (0000-ZOS).", "3.1", None),
    # Pointed numbers that are no release of the document.
    ("Widget Server for z/OS 2.4", "Widget Server\nGuide",
     "This edition applies to Widget Server, which requires z/OS 2.4.", None, "2.4"),
    ("Widget Server", "Widget Server\nz/OS 2.4 or later", "This edition applies to Widget Server on z/VM and z/OS 2.4 or later.",
     None, "2.4"),
    ("Db2 12.1 Widgets", "Db2 12.1 Widgets", "This edition applies to Db2 12.1 Widgets.", None, None),
    ("Widgets Version 10.11", "Widgets\nVersion 10.11.2013", _BODY, None, None),
    ("Widgets Version 5.6", "Widgets\nSection 5.6", _BODY, None, None),
    ("Widgets Version 5.6", "Widgets\n5.6\n5.7", _BODY, None, None),
    ("", "Widgets for z/OS\n5.6", "This edition applies to Version 5 Release 6 of Widgets for z/OS.", None, "5.6"),
], ids=["a-requirement-came-first", "gained", "one-place", "the-cover-differs", "two-releases-tie", "another-products",
        "pointed-cover", "pointed-notice", "pointed-other-product", "pointed-version", "pointed-of-product",
        "a-requirement", "or-later", "a-level", "a-date", "a-section", "two-pointed-lines", "pointed-another-products"])
def test_a_release_is_stored_only_where_two_places_state_it(tmp_path, payloads, title, cover, notice, stored, embedded):
    """The stored release never moves what is embedded or the source revision (so no point id):
    both keep the version the first pages name first, which the payload names where it differs."""
    path = _pdf(tmp_path / "guide.pdf", [cover, notice], title)
    [payload, *_] = payloads(path)
    assert payload["version"] == stored
    assert payload["source_rev"].split("|")[2] == (embedded or "")
    assert payload.get("embedded_version", "absent") == ("absent" if stored == embedded else embedded or "")


def test_the_operators_folder_names_the_release_whatever_the_document_says(tmp_path, payloads):
    path = _pdf(tmp_path / "acme" / "widget" / "9.9" / "guide.pdf",
                ["Widgets\nVersion 2 Release 1", _NOTICE], "Widgets V2R1")
    [payload, *_] = payloads(path, tmp_path)
    assert payload["version"] == "9.9" and "embedded_version" not in payload


@pytest.mark.parametrize(("second", "expected"), [
    ("Ninth Edition (July 2013)\nThis edition replaces SC99-0002-00.", "Ninth Edition (July 2013)"),
    ("Changes made in the Eighth Edition.", None),
    ("Ninth Edition (July 2013)\nEighth Edition (May 2011)", None),
], ids=["one-line", "in-a-sentence", "two-editions"])
def test_the_edition_is_the_one_line_that_names_it(tmp_path, payloads, second, expected):
    [payload, *_] = payloads(_pdf(tmp_path / "guide.pdf", ["Widget Guide", second]))
    assert payload.get("edition") == expected


@pytest.mark.parametrize(("footers", "read", "sections", "stored", "cited"), [
    # Two unnumbered pages, then a folio beside a running foot, alternately before and after it;
    # the last section runs over two pages.
    (["", "", *[f"{n} Widget Guide" if n % 2 else f"Chapter 1. Widgets {n}" for n in range(1, 7)]],
     [None, None, 1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6, 7], [None, None, "1", "2", "3", "4", "5\N{EN DASH}6"],
     ["p. PDF 1", "p. PDF 2", "p. 1 (PDF page 3)", "p. 2 (PDF page 4)", "p. 3 (PDF page 5)", "p. 4 (PDF page 6)",
      "p. 5\N{EN DASH}6 (PDF page 7\N{EN DASH}8)"]),
    # A page whose folio was not read has none, though its neighbours do, nor has a span with it.
    (["1", "2", "3", "", "5", "6"], [1, 2, 3, None, 5, 6], [1, 2, 3, 6], ["1", "2", None, "6"],
     ["p. PDF 1", "p. PDF 2", "p. PDF 3\N{EN DASH}5", "p. PDF 6"]),
    # Two countings on most pages: neither is certain.
    ([f"{n} Widget Guide\nFigure {n + 40}" for n in range(1, 7)], [None] * 6, [1, 4], [None, None],
     ["p. PDF 1\N{EN DASH}3", "p. PDF 4\N{EN DASH}6"]),
    # Numbered on fewer than half of its pages, and too short to tell.
    ([*[str(n) for n in range(1, 6)], *[""] * 7], [None] * 12, [1, 6], [None, None],
     ["p. PDF 1\N{EN DASH}5", "p. PDF 6\N{EN DASH}12"]),
    (["1", "2", "3", "4"], [None] * 4, [1, 3], [None, None],
     ["p. PDF 1\N{EN DASH}2", "p. PDF 3\N{EN DASH}4"]),
], ids=["running-foot", "one-page-unread", "two-countings", "few-pages", "short"])
def test_the_printed_page_number_is_stored_only_where_the_page_shows_it(tmp_path, payloads, footers, read, sections, stored, cited):
    """Beside the PDF page, never in its place: a citation names both where they differ."""
    from rosetta.ingest.chrome import printed_page_numbers
    from rosetta.retrieve.query import hit_from_payload

    path = _pdf(tmp_path / "guide.pdf", [f"Topic {chr(65 + i)}\n{_BODY}\n{footer}" for i, footer in enumerate(footers)],
                sections=sections)
    with pymupdf.open(path) as doc:
        texts, _, _ = extract_page_texts_counted(doc)
    assert printed_page_numbers(texts) == read
    points = payloads(path)
    assert [p.get("printed_page") for p in points] == stored
    assert {p["page_label"] for p in points} == {""}
    assert [hit_from_payload("id", p, 1.0).cite.rpartition(", ")[2] for p in points] == cited
