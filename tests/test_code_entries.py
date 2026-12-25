"""Ingest-side code-entry splitting: an entry opens on a line that is exactly a code, followed
within two lines by description text rather than another bare code (which excludes index runs)."""

import re
from pathlib import Path

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from rosetta.ingest.chrome import strip_chrome
from rosetta.ingest.chunk import (
    SECTION_MAX_CHARS,
    SPLIT_OVERLAP_CHARS,
    _canonical_code,
    _cap_entry,
    _code_entries,
    _extract_system_codes,
    make_chunks,
)
from rosetta.ingest.ibm_pdf import ParsedDoc
from rosetta.retrieve.filters import build_filter, parse_query, query_kind


@pytest.mark.parametrize(("text", "entries"), [
    ("0C4\nData exception\n\n0C5\nProtection exception\n\n0C6\nAddressing exception", [("0C4", True), ("0C5", True), ("0C6", True)]),
    # Prose before is kept as text of its own; prose after rides with the last entry.
    ("System completion codes:\n\n0C4\nData exception\n\n0C5\nProtection exception\n\nSee also the manual.",
     [("Sys", False), ("0C4", True), ("0C5", True)]),
    ("The following codes:\n0C4\nData exception", [("The", False), ("0C4", True)]),
    ("0C4\n\nData exception", [("0C4", True)]), ("0C4\n\n\nData exception", None),
    # An index run opens no entry, only its last code does when text follows; a code inside a line is a word.
    ("0C4\n0C5\n0C6\n0C7", None), ("0C4\n0C5\n0C6\nData exception", [("0C4", False), ("0C6", True)]),
    ("This is a regular paragraph with no codes.", None), ("The value is 0C4 in hex.", None),
])
def test_code_entries_split_into_atomic_entries(text, entries) -> None:
    found = _code_entries(text)
    assert (found and [(part[:3], atomic) for part, atomic in found]) == entries


@pytest.mark.parametrize(("text", "wait_state", "codes"), [
    ("0C4\nProtection exception.\n\n0C5\nOperator intervention.\n\n0C7\nData exception.", False, ["0C4", "0C5", "0C7"]),
    ("Chapter overview paragraph.\n\n0C4\nProtection exception.\n\n0C5\nOperator intervention.", False, ["0C4", "0C5"]),
    ("0C4\n0C5\n0C6\n0C7", False, []),
    # Ingest stores the form the query parser emits.
    ("U4038\nUser abend raised by the Language Environment.", False, ["U4038"]),
    ("064\nAn address that is being waited on.", True, ["W064"]), ("064\nAn address that is being waited on.", False, ["064"]),
])
def test_every_entry_code_is_recorded_not_just_the_first(text, wait_state, codes) -> None:
    assert _extract_system_codes(text, wait_state=wait_state) == codes


def _chunks(pages, *headings):
    """The chunks of these pages, each heading opening the page of its place."""
    toc = tuple((1, heading, page) for page, heading in enumerate(headings, 1))
    return make_chunks(ParsedDoc(path=Path("synthetic.pdf"), sha256="deadbeef", doc_id="SA99-0000-00", title="Generated Codes Manual",
                                 toc=toc, page_count=len(pages)), pages)


def _codes(chunks) -> set[str]:
    return {code for c in chunks for code in c.system_codes}


# Real code sections label every entry; the label is what marks the section as a code section.
CODE_MANUAL = (
    "System completion codes\n\n"
    "0C4\nExplanation:\nA protection exception occurred during the operation.\n\n"
    "0C5\nExplanation:\nOperator intervention is required before retrying.\n\n"
    "0C7\nExplanation:\nA data exception occurred.\n"
)


def test_make_chunks_records_every_entry_without_touching_text():
    chunks = _chunks([CODE_MANUAL], "System completion codes")
    assert _codes(chunks) == {"0C4", "0C5", "0C7"} and all("0C4" in c.system_codes for c in chunks if "0C4" in c.text)
    for chunk in chunks:
        assert not any(re.fullmatch("S0C[457]", line) for line in chunk.text.splitlines())  # no alias on a line of its own
        for span in chunk.units or ():
            assert 0 <= span.start < span.end <= len(chunk.text) and chunk.text[span.start : span.end].strip()
    wait = "Wait states\n\n064\nExplanation:\nThe system is waiting on an address that is protected.\n"
    assert _codes(_chunks([wait], "Wait states")) == {"W064"}


_ENTRY_CODES = ["001", "806", "064", "0C4"]


def _entry_pages() -> list[str]:
    """Generated multi-page code manual with range footer, chapter footer and folio. Labels land
    at varying offsets: a label at the same edge on most pages would be a real running header."""
    return ["\n".join([
        *(f"Continued text of the previous entry, line {k}." for k in range(lead)), code, "Explanation:",
        f"Generated explanation for entry {code} on page {i}.", "System action:", "The generated job step ends.",
        "System programmer response:", "Correct the generated input and run the job again.",
        f"{code} • {_ENTRY_CODES[(i + 1) % 4]}", "Chapter 2. Generated codes", str(i + 1),
    ]) for i, (lead, code) in enumerate(zip([6, 0, 8, 3, 10, 5, 9, 7, 1, 12, 4, 11], _ENTRY_CODES * 3, strict=True))]


def test_strip_chrome_keeps_entry_lines_and_strips_only_chrome():
    """Bare entry-code lines such as 806 survive as entries, not folios, and reach the stored system_codes."""
    pages = strip_chrome(_entry_pages())
    for page, code in zip(pages, _ENTRY_CODES * 3, strict=True):
        lines = page.splitlines()
        assert lines[lines.index(code) + 1] == "Explanation:" and {"System action:", "System programmer response:"} <= {*lines}
        assert "Chapter 2. Generated codes" not in page and "•" not in page  # the range footer
        assert not any(line.isdigit() and len(line) <= 2 for line in lines)  # folios
    for page in strip_chrome([f"Generated Codes Manual\n{p}" for p in _entry_pages()]):
        assert "Generated Codes Manual" not in page and "Explanation:" in page
    chunks = _chunks(pages, "System completion codes")
    opened = [c for c in chunks if "\n806\n" in f"\n{c.text}\n"]
    assert {"001", "806", "0C4"} <= _codes(chunks) and opened and all("806" in c.system_codes for c in opened)


def test_code_section_gate_records_labelled_sections_only():
    """0C4/0C7 sit unlabelled in the 0C1 family entry, so the gate is per section, not per entry.
    Module tables and index pages have code-shaped lines but no labelled entry: no codes."""
    completion, *others = _chunks([
        ("0C1\nExplanation:\nA program interruption occurred. The code identifies its kind:\n"
         "0C4\nA protection exception occurred.\n0C7\nA data exception occurred.\n\n"
         "806\nExplanation:\nThe requested load module was not found.\n"),
        "101\nGENMOD01\n\n122\nGENMOD02\n\n806\nGENMOD03\n",
        "abend codes\n101\nsee completion codes\n\n122\nsystem action\n",
    ], "Chapter 2. Completion codes", "Chapter 3. Completion code to module table", "Chapter 4. Code lookup")
    assert _codes([completion]) == {"0C1", "0C4", "0C7", "806"}
    assert [c.heading_path for c in others] == ["Chapter 3. Completion code to module table", "Chapter 4. Code lookup"]
    assert _codes(others) == set()
    # The same text the gate rejects is still code-shaped to the extractor:
    # the empty payload comes from the section gate, not from the text.
    assert any(_extract_system_codes(c.text) for c in others)
    assert not any(span.kind == "atomic" and c.text[span.start : span.end].splitlines()[0] in {"101", "122", "806"}
                   for c in others for span in c.units)


_CAUSES = "\n".join(f"The invented step {i} of the program check names what the program did." for i in range(70))


@pytest.mark.parametrize(("heading", "first", "last", "stored"), [
    ("System completion codes", f"0C4\nExplanation:\n{_CAUSES}\n14\nThe reason code of a loop.", "0C5", ["0C4"]),
    # The next code's line, though no label follows it.
    ("System completion codes", f"0C4\nExplanation:\nA loop.\n0C6\nA specification exception.\n{_CAUSES}", "0D3", []),
    ("System completion codes", f"0C4\nExplanation:\nA loop.\nS0C6\n{_CAUSES}", "0D3", []),
    # A family's member has no label of its own; its text runs on all the same.
    ("System completion codes", f"0Cx\nExplanation:\nA program check.\n0C4\n{_CAUSES}", "0D3", ["0C4"]),
    ("Wait state codes", f"064\nExplanation:\n{_CAUSES}", "065", ["W064"]),
    # The family's own text again, after its last member.
    ("System completion codes", f"0Cx\nExplanation:\nA program check.\n0C4\n{_CAUSES}\nSystem action:\nThe step ends.", "0D3", []),
    # Its reason codes, in a table headed Code and Explanation and with labels of their own.
    ("System completion codes",
     f"0C4\nExplanation:\nA program check.\nCode\nExplanation:\n10\nExplanation: A loop.\n00000011\nExplanation: {_CAUSES}", "0C5", ["0C4"]),
    # A labelled value under a heading that names no completion codes is a return code.
    ("Service return codes", f"104\nExplanation:\n{_CAUSES}", "108", []),
], ids=["entry", "unlabelled code", "code with its letter", "family member", "wait state", "family text", "reason codes", "return codes"])
def test_the_part_that_says_what_to_do_carries_its_own_completion_code(heading, first, last, stored):
    advice = "Reason code 11: correct the program and run the job again."
    chunks = _chunks([f"{heading}\n{first}", f"{_CAUSES}\n{advice}\n{last}\nExplanation:\nAnother."], heading)
    holding = [[code for code in c.system_codes if code[-3:] != last] for c in chunks if advice in c.text]
    assert holding and all(codes == stored for codes in holding)


def test_label_opening_the_next_page_confirms_the_section():
    pages = ["Overview of the generated codes.\n\n0C4", "Explanation:\nA protection exception."]
    assert "0C4" in _codes(_chunks(pages, "Completion codes"))


def test_dump_listing_outside_a_code_section_stays_within_the_cap():
    """An LE/C dump listing (a 3-digit value line, field paths, 1-2 digit values): with no labelled entry it is
    not a code section, so no code entry opens, no code is recorded, and the cap bounds it."""
    dump = "255\n" + "\n".join(f"*.*.C(SAMPLE{i:03d}):>field_{i}\nsigned int\n{i % 90}" for i in range(240))
    chunks = _chunks([dump], "Diagnosing dump output")
    assert len(dump) > 2 * SECTION_MAX_CHARS and max(len(c.text) for c in chunks) <= SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS
    assert _codes(chunks) == set()


def test_oversize_entry_in_a_code_section_is_cut_at_line_boundaries():
    """No chunk overflows the embed window, and the code stays recorded."""
    entry = "0C4\nExplanation:\n" + "\n".join(f"Generated reason-code explanation line {i} for this entry." for i in range(200))
    pieces = _cap_entry(entry)
    assert len(pieces) > 1 and pieces[0].startswith("0C4\nExplanation:")
    assert all(len(p) <= SECTION_MAX_CHARS for p in pieces) and "\n".join(pieces).splitlines() == entry.splitlines()
    chunks = _chunks([entry], "Completion codes")
    assert max(len(c.text) for c in chunks) <= SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS and "0C4" in _codes(chunks)


def test_a_question_is_filtered_on_the_stored_field_by_the_stored_code():
    """MatchAny on another field, or another spelling of the code, silently falls back for the whole family."""
    ids = parse_query("What does abend S0C4 mean and what are common causes?")
    assert query_kind(ids) == "identifier"
    [clause] = build_filter(ids).must
    assert (clause.key, clause.match.any) == ("system_codes", ["0C4"])


# derandomize + database=None: deterministic, nothing written to the tree; deadline=None: pure
# string functions (about 1 ms each), so wall-clock noise must not fail them.
_PROPERTY = settings(max_examples=200, derandomize=True, database=None, deadline=None)

_HEX_CODES = st.text(alphabet="0123456789ABCDEF", min_size=3, max_size=3)
_DIGIT_HEX_CODES = _HEX_CODES.filter(lambda code: any(ch.isdigit() for ch in code))
_USER_CODES = st.integers(0, 9999).map("U{:04d}".format)


@_PROPERTY
@given(st.one_of(_HEX_CODES, _USER_CODES), st.booleans())
@example("U4038", True)
@example("064", True)
def test_canonical_code_is_a_stable_stored_form(code, wait_state):
    """A fixed point: a re-run over stored codes never rewrites them."""
    stored = _canonical_code(code, wait_state)
    assert re.fullmatch(r"U\d{4}|W?[0-9A-F]{3}", stored), stored
    assert _canonical_code(stored, False) == _canonical_code(code.lower(), wait_state) == stored
    assert stored.startswith("W") == (wait_state and not code.startswith("U"))


@_PROPERTY
@given(st.one_of(
    st.tuples(st.one_of(_DIGIT_HEX_CODES, _DIGIT_HEX_CODES.map(str.lower)), st.sampled_from([
        "abend {}", "abend S{}", "S{} abend", "what does S{} mean", "completion code {}", "system completion code {}", "X'{}' abend"])),
    # An all-letter code (AFB) reads as a word, so the parser accepts it only uppercase right after a code phrase.
    st.tuples(st.text(alphabet="ABCDEF", min_size=3, max_size=3),
              st.sampled_from(["abend {}", "abend S{}", "completion code {}", "system code S{}"])),
    st.tuples(_USER_CODES, st.sampled_from(["user completion code {}", "abend {}", "{}", "what is {}"])),
    st.tuples(_HEX_CODES, st.sampled_from(["wait state {}", "disabled wait state {} occurred", "WAIT STATE {}"])),
))
@example(("370", "abend S{}"))
@example(("390", "abend {}"))
def test_a_question_and_the_stored_text_agree_on_every_code(asked):
    """The parser's string must equal what ingest stores, or the filter never matches. S370 and S390 are model
    numbers the parser deliberately blanks (regexes._SYSCODE_MODEL_RE): only their S-prefixed spelling yields no filter."""
    code, template = asked
    wait_state = "wait state" in template.lower()
    stored = _extract_system_codes(f"{code.upper()}\nExplanation:\nSomething happened.\n", wait_state=wait_state)
    assert stored == ["W" * wait_state + code.upper()]
    expected = [] if code in ("370", "390") and "S{}" in template else stored
    assert parse_query(template.format(code)).system_codes == expected, asked
