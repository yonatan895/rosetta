"""Chunk contract tests: outline sections, chunk_id stability, classification."""

import re
import unicodedata
from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from rosetta.ingest.chrome import strip_chrome
from rosetta.ingest.chunk import (
    SECTION_MAX_CHARS,
    SPLIT_OVERLAP_CHARS,
    index_pages_left_out,
    make_chunks,
    outline_sections,
)
from rosetta.ingest.embed_text import build_embed_text
from rosetta.ingest.ibm_pdf import parse_pdf


def _chunks_for(synthetic_pdf):
    import pymupdf

    parsed = parse_pdf(synthetic_pdf)
    doc = pymupdf.open(synthetic_pdf)
    try:
        page_texts = [p.get_text() for p in doc]
        labels = [p.get_label() for p in doc]
    finally:
        doc.close()
    stripped = strip_chrome(page_texts)
    return parsed, make_chunks(parsed, stripped, labels)


def test_outline_maps_sections(synthetic_pdf):
    parsed = parse_pdf(synthetic_pdf)
    sections = outline_sections(parsed)
    paths = [s.heading_path for s in sections]
    assert not any(p.startswith("Contents") for p in paths)
    assert any("Chapter 1 System parameters" in p for p in paths)
    assert any("Chapter 1 System parameters > IEASYSxx parameters" in p for p in paths)
    assert not any("Notices" in p for p in paths)


def test_chunk_id_stable_across_runs(synthetic_pdf):
    _, first = _chunks_for(synthetic_pdf)
    _, second = _chunks_for(synthetic_pdf)
    assert [c.chunk_id for c in first] == [c.chunk_id for c in second]


def test_message_chunk_ids_members_and_page_label(synthetic_pdf):
    _, chunks = _chunks_for(synthetic_pdf)
    msg_chunks = [c for c in chunks if "IEA500I" in c.text]
    assert msg_chunks, "synthetic IEA500I section must be chunked"
    assert any("IEA500I" in c.message_ids for c in msg_chunks)
    assert any(c.chunk_type == "message" for c in chunks)
    assert any("IEASYSxx" in c.members for c in chunks if "IEASYSxx" in c.text)
    msg = msg_chunks[0]
    assert msg.page_start == 5
    # Chunked once under the deepest entry; it covers index page 5 only, so the label is single.
    assert msg.heading_path == "Chapter 2 Operator messages > IEA500I"
    assert msg.page_label == "1-6"


def test_long_section_split_with_overlap():
    from rosetta.ingest.ibm_pdf import ParsedDoc

    parsed = ParsedDoc(
        path=__import__("pathlib").Path("synthetic.pdf"),
        sha256="0" * 64,
        doc_id="SA22-0000-00",
        title="Synthetic",
        product="z/OS",
        version="9.9",
        vendor="IBM",
        toc=[[1, "Long section", 1]],
        page_count=1,
    )
    long_text = "\n\n".join(f"Paragraph {i} " + "x" * 120 for i in range(120))
    chunks = make_chunks(parsed, [long_text], ["1-1"])
    assert len(chunks) > 1
    # The overlap: chunk N opens with the last (at most 400) chars of chunk N-1, from a word start.
    body0, body1 = chunks[0].text, chunks[1].text
    seed = next(body0[k:] for k in range(len(body0) - 400, len(body0)) if body1.startswith(body0[k:] + "\n\n"))
    assert len(seed) > 200 and body0[-len(seed) - 1].isspace() and not seed[0].isspace()
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))


_NEXT = "Second paragraph keeps the restart window for the archive pool. " * 16


@pytest.mark.parametrize(
    ("first", "seed_start"),
    [
        # 3,009 chars of 7-char words: the 400-char tail starts at 2,609, inside a word; the next
        # word starts at 2,611.
        pytest.param(("abcdef " * 430).strip(), 2611, id="next-word-start"),
        # A 600-char run with no blank ends the block: the tail holds no word start and stays.
        pytest.param("w " * 1000 + "X" * 600, 2200, id="no-word-start-in-the-tail"),
    ],
)
def test_an_overlap_opens_at_the_next_word_start_of_the_tail(first, seed_start):
    """The 400-character overlap that opens the next chunk starts at the first word start at or
    after the tail's start: at most one partial word, and the blanks after it, leave it."""
    block, nxt = _chunked_pages(first + "\n\n" + _NEXT.strip())
    assert block.text == first
    assert nxt.text == first[seed_start:] + "\n\n" + _NEXT.strip()


# Code-atomic chunking: JCL, REXX and console blocks split only at statement boundaries.


def test_detect_code_region_matrix():
    from rosetta.ingest.chunk import detect_code_region

    assert detect_code_region("//STEP1 EXEC PGM=IEFBR14\n//DD1 DD DSN=X,DISP=SHR") == "jcl"
    assert detect_code_region("//* comment\n//A B\n//  continuation") == "jcl"
    assert detect_code_region("/* REXX */\nSAY hello;") == "rexx"
    assert detect_code_region("/* opens here\nstill comment\n*/ done\nX = 1;") == "rexx"
    assert detect_code_region("  READY\n  IKJ56250I JOB DONE\n  SHOW DSN") == "console"
    assert detect_code_region("") is None
    assert detect_code_region("Plain narrative prose about system parameters.") is None
    # URL-heavy prose and complete /* */ mentions must not trip the detector.
    assert detect_code_region("See https://example.com/docs for details\non the layout.") is None
    assert detect_code_region("Use /*comment*/ style sparingly in prose.") is None
    # Headerless samples detect via keyword + code signal; lone lead words stay prose.
    assert detect_code_region("X = 1\nSAY X\nDO I = 1 TO 5\nSAY I\nEND") == "rexx"
    assert detect_code_region("count = count + 1;\nSAY count;\nSAY done;") == "rexx"
    assert detect_code_region("Do not restart the system now.\nContact support.") is None
    assert detect_code_region("If the job fails, check the log.\nThen resubmit.") is None
    # Console rule: 2/3 indented lines are console; 1/3 is prose.
    assert detect_code_region("  READY\n  SHOW DSN\nHeader line") == "console"
    assert detect_code_region("Header line\n  one indented\nAnother header") is None


def test_jcl_statement_grouping():
    from rosetta.ingest.chunk import _split_jcl_statements, detect_code_region

    text = (
        "//STEP1 EXEC PGM=IEFBR14\n"
        "//DD1 DD DSN=X,DISP=(NEW,CATLG,DELETE),\n"
        "//            UNIT=SYSDA,SPACE=(CYL,(1,1),RLSE)\n"
        "//* a comment\n"
        "//STEP2 EXEC PGM=SORT"
    )
    assert _split_jcl_statements(text) == [
        "//STEP1 EXEC PGM=IEFBR14",
        "//DD1 DD DSN=X,DISP=(NEW,CATLG,DELETE),\n//            UNIT=SYSDA,SPACE=(CYL,(1,1),RLSE)",
        "//* a comment",
        "//STEP2 EXEC PGM=SORT",
    ]
    # Indented examples: continuations stay glued across the indent; the unnamed op stands alone.
    indented = (
        "    //EXJOB JOB (ACCT),'EXAMPLE',CLASS=A\n"
        "    //OUTDATA DD DSN=EXAMPLE.OUTPUT,DISP=(NEW,CATLG,DELETE),\n"
        "    //            UNIT=SYSDA,SPACE=(CYL,(2,1),RLSE)\n"
        "    // EXEC PGM=IKJEFT01"
    )
    assert detect_code_region(indented) == "jcl"
    assert _split_jcl_statements(indented) == [
        "    //EXJOB JOB (ACCT),'EXAMPLE',CLASS=A",
        (
            "    //OUTDATA DD DSN=EXAMPLE.OUTPUT,DISP=(NEW,CATLG,DELETE),\n"
            "    //            UNIT=SYSDA,SPACE=(CYL,(2,1),RLSE)"
        ),
        "    // EXEC PGM=IKJEFT01",
    ]
    assert _split_jcl_statements("// EXEC PGM=X\n// DD DSN=Y") == ["// EXEC PGM=X", "// DD DSN=Y"]
    # Real manuals wrap `//LABEL=params` as `//` + newline + params: the pair
    # rejoins into the true card.
    assert _split_jcl_statements("//\nASMBLR=ASMA90,") == ["//ASMBLR=ASMA90,"]
    assert _split_jcl_statements("//JOB JOB (A),\n//\nINDEX=X,") == ["//JOB JOB (A),", "//INDEX=X,"]
    # `=` guard: after a bare `//`, only wrapped parameter cards rejoin.
    assert _split_jcl_statements("//\nSome prose here") == ["//", "Some prose here"]
    assert _split_jcl_statements("//\n//NEXT JOB") == ["//", "//NEXT JOB"]
    assert _split_jcl_statements("//\n/*") == ["//", "/*"]
    assert _split_jcl_statements("//X DD *\nENTRY prog") == ["//X DD *", "ENTRY prog"]
    assert _split_jcl_statements("trailing\n//") == ["trailing", "//"]


def test_rexx_comment_quote_and_continuation():
    from rosetta.ingest.chunk import _split_rexx_statements

    text = (
        "/* REXX */\n"
        "/* multi-line\n"
        "   block comment; with semicolon */\n"
        'SAY "Open failed, RC="rc"; aborting.";\n'
        "total = a + b + ,\n"
        "  c + d;\n"
        "EXIT 0;"
    )
    statements = _split_rexx_statements(text)
    assert statements[0] == "/* REXX */"
    assert "/* multi-line\n   block comment; with semicolon */" in statements
    assert 'SAY "Open failed, RC="rc"; aborting.";' in statements
    assert "total = a + b + ,\n  c + d;" in statements
    assert statements[-1] == "EXIT 0;"
    # An unterminated comment swallows to the end; nested comments don't split.
    assert _split_rexx_statements("X = 1;\n/* never closed\nY = 2;\nZ = 3;") == [
        "X = 1;", "/* never closed\nY = 2;\nZ = 3;",
    ]
    assert _split_rexx_statements("/* outer /* inner ; */ still comment ; */\nX = 1;") == [
        "/* outer /* inner ; */ still comment ; */", "X = 1;",
    ]


def _jcl_source_statements():
    from scripts.make_synthetic_pdf import JCL_BASE_LINES

    from rosetta.ingest.chunk import _split_jcl_statements

    return _split_jcl_statements("\n".join(JCL_BASE_LINES))


def test_jcl_fixture_statements_never_split(jcl_pdf):
    from rosetta.ingest.chunk import detect_code_region

    _, chunks = _chunks_for(jcl_pdf)
    assert len(chunks) > 1, "the generated region must force splits or the test is vacuous"
    texts = [c.text for c in chunks]
    full = "\n".join(texts)
    for statement in _jcl_source_statements():
        assert statement in full, f"statement split across chunks: {statement[:60]!r}"
    # The first JCL line of a chunk (left pad stripped) is never a col-16 continuation.
    cont_re = re.compile(r"^//\s{2,}")
    for chunk in chunks:
        first_jcl = next(
            (ln.lstrip() for ln in chunk.text.splitlines() if ln.lstrip().startswith("//")),
            None,
        )
        if first_jcl is not None:
            assert not cont_re.match(first_jcl), f"chunk opens mid-statement: {first_jcl[:40]!r}"
    assert "    //OUTDATA DD DSN=EXAMPLE.OUTPUT,DISP=(NEW,CATLG,DELETE),\n    //            UNIT=SYSDA" in full
    assert "    // EXEC PGM=IKJEFT01" in full
    # Line starts survive the PDF round-trip, so the detector fires on real extraction.
    assert any(
        detect_code_region("\n".join(ln for ln in c.text.splitlines() if ln.startswith("//")))
        == "jcl"
        for c in chunks
        if any(ln.startswith("//") for ln in c.text.splitlines())
    )


def _chunked_pages(*pages: str):
    from rosetta.ingest.ibm_pdf import ParsedDoc

    parsed = ParsedDoc(
        path=Path("synthetic.pdf"), sha256="0" * 64, doc_id="SA22-0000-00",
        title="Synthetic", product="z/OS", version="9.9", vendor="IBM",
        toc=[], page_count=len(pages),
    )
    return make_chunks(parsed, list(pages), [str(i + 1) for i in range(len(pages))])


def test_oversize_atomic_regions_split_between_whole_units():
    from rosetta.ingest.chunk import SECTION_MAX_CHARS, detect_table_region

    data = [f"RECORD-{i:04d} PAYLOAD-DATA-LINE" for i in range(200)]
    chunks = _chunked_pages("//SYSIN DD *", "\n".join(data))
    assert len(chunks) > 1, "the generated region must force splits or the test is vacuous"
    for chunk in chunks:
        assert len(chunk.text) <= SECTION_MAX_CHARS + 100
    assert chunks[0].text.startswith("//SYSIN DD *")
    joined = "\n".join(c.text for c in chunks)
    for line in data:
        assert line in joined, f"record split: {line!r}"
    # SYSIN data splits between records, even across the page boundary.
    assert _chunked_pages("//SYSIN DD *", "REC1 DATA\nREC2 DATA", "See the manual.")[
        -1
    ].text.endswith("See the manual.")

    statements = [f"//S{i:02d} EXEC PGM=IEFBR14,PARM='PHASE-{i:02d}'" for i in range(120)]
    chunks = _chunked_pages("\n".join(statements))
    assert len(chunks) > 1
    for chunk in chunks:
        # lstrip: overlap seeds may carry a leading separator.
        assert chunk.text.lstrip().startswith(("//S", "//*")), "chunk opens mid-statement"
    joined = "\n".join(c.text for c in chunks)
    for statement in statements:
        assert statement in joined
    giant = "//LONG EXEC PGM=X,PARM='" + "Y" * (SECTION_MAX_CHARS + 500) + "'"
    # No blank or delimiter in the second half of the window: cut at the cap.
    assert [c.text for c in _chunked_pages(giant)] == [giant[:SECTION_MAX_CHARS], giant[SECTION_MAX_CHARS:]]

    from rosetta.ingest.chunk import _split_blocks

    table = _table_para(120)
    chunks = _chunked_pages(table)
    assert len(chunks) > 1
    # The compatibility projection still yields the stored block text.
    assert [t for _, _, t in _split_blocks([(0, table)])] == [c.text for c in chunks]
    for chunk in chunks:
        assert len(chunk.text) <= SECTION_MAX_CHARS + 100
    joined = "\n".join(c.text for c in chunks)
    for line in table.splitlines():
        assert line in joined, f"row split: {line!r}"

    # Overlap backoff, constructed arithmetic: 2000-char prose + six 300-char
    # units. The 400-char tail starts inside item 3, so the next block opens
    # with all of item 3 — never a fragment — after the table's heading row.
    code_units = [f"//S{i:02d}  " + "X" * (300 - 7) for i in range(1, 7)]
    row_units = [(f"PARM{i:02d}      ") + "X" * 288 for i in range(1, 7)]
    assert all(len(unit) == 300 for unit in [*code_units, *row_units])
    for units, lead in [(code_units, ""), (row_units, "Parameter   Meaning\n")]:
        first, second = _chunked_pages("y" * 2000, lead + "\n".join(units))
        assert first.text.endswith(units[3])
        assert second.text.startswith(lead + units[3] + "\n" + units[4])
        for unit in units:
            assert unit in first.text or unit in second.text

    # Code wins over columns: JCL continuations carry wide indents that read as columns.
    jcl = "//DD1 DD DSN=X,DISP=(NEW,CATLG,DELETE),\n//            UNIT=SYSDA,SPACE=(CYL,(1,1))"
    assert detect_table_region(_table_para(4)) is True
    assert detect_table_region(jcl) is False
    assert detect_table_region("Plain narrative prose about system parameters.") is False
    assert detect_table_region("") is False


_PROSE_LINES = [f"Line {i:02d} keeps the archive pool count for the restart window ".ljust(100, "x") for i in range(60)]


@pytest.mark.parametrize(
    ("para", "cut"),
    [
        pytest.param("\n".join(_PROSE_LINES), 34 * 101, id="last-line-end"),
        pytest.param("a" * 1000 + "\n" + "b" * 2000 + " " + "c" * 3000, 3002, id="no-line-end-in-the-second-half"),
    ],
)
def test_an_oversize_paragraph_is_cut_at_its_last_line_end_else_as_a_long_line(para, cut):
    """A paragraph longer than SECTION_MAX_CHARS (a page that extracts without a blank line, a
    member read as prose) is cut after its last line end in the second half of each window, so
    no line is cut in two; with none there it is cut as a long line is. Lines of 100 characters:
    the 34th ends at character 3,433, the last line end before the cap."""
    assert len(para) > SECTION_MAX_CHARS
    assert [c.text for c in _chunked_pages(para)] == [para[:cut], para[cut:]]


def test_a_slice_remainder_under_the_overlap_joins_the_slice_before_it():
    """The last piece of an oversize paragraph, when shorter than the overlap (400), joins the
    piece before it (at most SECTION_MAX_CHARS + 399 characters) instead of standing alone as a
    fragment: 70 lines of 100 characters leave 200 after cuts at lines 34 and 68."""
    para = "\n".join(_PROSE_LINES[i % len(_PROSE_LINES)] for i in range(70))
    assert [c.text for c in _chunked_pages(para)] == [para[: 34 * 101], para[34 * 101 :]]


_NOTE = "A short note on the restart window."
_TABLE = "Parameter   Default   Meaning\nLIMIT       10        queue limit\nPOOL        20        pool size"


@pytest.mark.parametrize(
    ("small", "expected"),
    [
        pytest.param(_NOTE, [(_NOTE + "\n\n" + "{body}", "narrative")], id="repeated-block-takes-the-item"),
        pytest.param(_TABLE, [(_TABLE, "table"), ("{body}", "narrative")], id="table-keeps-its-chunk"),
    ],
)
def test_a_block_the_overlap_would_repeat_whole_takes_the_next_item(small, expected):
    """A block of at most SPLIT_OVERLAP_CHARS before an item that does not fit beside it would be
    stored alone and then again, whole, as the next block's overlap: it takes the item instead
    (at most 400 + 2 + 3,500 characters), so its text is stored once. A small table is not
    repeated (the overlap never carries a table's rows into prose), so it keeps its own chunk
    and type."""
    body = " ".join(f"word{i:04d}" for i in range(386))
    assert len(small) + 2 + len(body) > SECTION_MAX_CHARS >= len(body)
    chunks = _chunked_pages(small + "\n\n" + body)
    assert [(c.text, c.chunk_type) for c in chunks] == [(t.format(body=body), k) for t, k in expected]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "//STEP01   EXEC PGM=INVPGM03\n//INFILE   DD DSN=TEST.A,DISP=SHR\n"
            "//OUTFILE  DD DSN=TEST.B,DISP=(NEW,CATLG),\n//            SPACE=(CYL,(5,1)),UNIT=SYSDA\n"
            "//SYSPRINT DD SYSOUT=*",
            "narrative", id="jcl-with-column-gaps",
        ),
        pytest.param(
            "/* REXX */\nparse arg  dsn   vol\nsay  'dataset'   dsn\nsay  'volume'    vol\nexit  0",
            "narrative", id="rexx-with-column-gaps",
        ),
        pytest.param("| Card | Meaning |\n| //S1 EXEC | step one |\n| //S2 EXEC | step two |", "table", id="bar-rows-of-jcl"),
        pytest.param("Parameter   Default   Meaning\n   PARM1   10   queue limit\n   PARM2   20   pool limit", "table", id="indented-column-table"),
    ],
)
def test_a_code_listing_is_never_typed_table_by_its_column_gaps(text, expected):
    """A JCL or REXX listing's column gaps are continuation indents and aligned operands, not
    columns: as splitting already rules (code wins over columns), it is never typed `table` by
    the column rule. A block of bar rows is a table before any code rule, and an indented table
    (read as console for splitting) keeps the column rule."""
    [chunk] = _chunked_pages(text)
    assert chunk.chunk_type == expected


_POINTS = "".join(chr(c) for c in range(0x05B0, 0x05BC))
# Presentation forms: NFC maps each to a letter and its mark, so the input grows from 3 to 4 bytes.
_PRESENTATION = "".join(chr(c) for c in (0xFB2A, 0xFB2B, 0xFB31, 0xFB3B, 0xFB44, 0xFB4A))


def _pointed_words(rnd, n: int) -> str:
    return " ".join(
        "".join(rnd.choice(_HEBREW) + rnd.choice(_POINTS) for _ in range(rnd.randint(2, 5))) for _ in range(n)
    )


def _dense_bytes(parsed, chunk) -> int:
    text = build_embed_text(parsed.product, parsed.version, chunk.doc_id, parsed.title, chunk.heading_path, chunk.text)
    return len(unicodedata.normalize("NFC", text).encode("utf-8"))


def test_a_dense_input_never_passes_8191_nfc_bytes_and_its_body_is_cut_at_a_line_end():
    """Pointed Hebrew is up to two UTF-8 bytes a character (other scripts more once NFC
    normalized, as the embedder's tokenizer reads them), so a body inside the character bound
    can still put the dense input over 8,191 bytes, past what a byte-level tokenizer is proved to
    fit in 8,192 tokens. Such a body is cut so that each chunk's whole NFC-normalized dense input
    is at most 8,191 bytes: at its last line end in the second half of the byte window, never
    between a letter and its marks; the chunks give the text back."""
    import random

    from rosetta.ingest.ibm_pdf import ParsedDoc

    rnd = random.Random(7)
    headings = [_pointed_words(rnd, 30)[:160] for _ in range(3)]
    title = _pointed_words(rnd, 40)[:199]

    paras = ["\n".join(_pointed_words(rnd, 12)[:60] for _ in range(n)) for n in (49, 57)]
    page = "\n\n".join(paras)
    parsed = ParsedDoc(
        path=Path("SA22-0000-00.pdf"), sha256="0" * 64, doc_id="SA22-0000-00", title=title,
        product="z/OS", version="9.9", vendor="IBM", page_count=1,
        toc=[[1, headings[0], 1], [2, headings[1], 1], [3, headings[2], 1]],
    )
    chunks = make_chunks(parsed, [page], [None])
    seeded = build_embed_text(
        parsed.product, parsed.version, chunks[0].doc_id, title, chunks[0].heading_path,
        chunks[0].text[-SPLIT_OVERLAP_CHARS:] + "\n\n" + paras[1],
    )
    assert len(unicodedata.normalize("NFC", seeded).encode("utf-8")) > 8191, "the case must bite"
    assert len(chunks) > 2
    assert max(_dense_bytes(parsed, c) for c in chunks) <= 8191
    assert _aligned(page, [c.text for c in chunks]) == []
    source_lines = set(page.split("\n"))
    assert all(c.text.split("\n")[-1] in source_lines for c in chunks)
    assert all(not unicodedata.combining(c.text[0]) for c in chunks)


def test_the_byte_cap_keeps_marks_with_their_letters_unless_a_run_of_marks_fills_the_window():
    """With no line end, blank or delimiter in the window, the byte cap backs its cut off over
    marks to the letter they follow; a run of marks that fills the window's second half is cut
    where the window ends rather than one mark a chunk."""
    import random

    from rosetta.ingest.ibm_pdf import ParsedDoc

    rnd = random.Random(7)
    parsed = ParsedDoc(
        path=Path("SA22-0000-00.pdf"), sha256="0" * 64, doc_id="SA22-0000-00", title=_pointed_words(rnd, 40)[:199],
        product="z/OS", version="9.9", vendor="IBM", page_count=1,
        toc=[[k + 1, _pointed_words(rnd, 30)[:160], 1] for k in range(3)],
    )
    letters = "".join(rnd.choice(_HEBREW) + "".join(rnd.sample(_POINTS, rnd.randint(0, 2))) for _ in range(1900))
    chunks = make_chunks(parsed, [letters], [None])
    assert len(chunks) > 1 and not any(unicodedata.combining(c.text[0]) for c in chunks)
    marks = make_chunks(parsed, [chr(0x301) * 3900], [None])
    assert max(_dense_bytes(parsed, c) for c in marks) <= 8191 and len(marks) == 3


def test_labels_too_long_for_any_body_leave_the_body_whole():
    """Product, version and doc id given on the ingest command line have no bound in code: when
    they alone pass the byte bound, no cut can help, so the body stays whole (and goes to the
    endpoint whole, unless `embed_max_input_chars` is set) instead of being cut forever."""
    from rosetta.ingest.ibm_pdf import ParsedDoc

    parsed = ParsedDoc(
        path=Path("SA22-0000-00.pdf"), sha256="0" * 64, doc_id="SA22-0000-00", title="Labels",
        product="p" * 9000, version="9.9", vendor="IBM", toc=[[1, "Labels", 1]], page_count=1,
    )
    assert [c.text for c in make_chunks(parsed, ["one short paragraph"], [None])] == ["one short paragraph"]


_CARD = "//S1 EXEC PGM=X,PARM='"


@pytest.mark.parametrize(
    ("line", "cut"),
    [
        pytest.param(_CARD + "A" * (3000 - len(_CARD)) + " " + "B" * 1000 + "'", 3001, id="last-blank"),
        pytest.param(_CARD + "A" * (3000 - len(_CARD)) + "," + "B" * 1000 + "'", 3001, id="last-delimiter"),
        pytest.param(_CARD + "A" * (2000 - len(_CARD)) + " " + "B" * 999 + "," + "C" * 1000 + "'", 2001, id="blank-before-delimiter"),
        pytest.param(_CARD + "A" * (1000 - len(_CARD)) + " " + "B" * 3000 + "'", SECTION_MAX_CHARS, id="blank-in-first-half-only"),
    ],
)
def test_a_line_over_the_size_limit_is_cut_at_its_last_blank_else_delimiter_else_the_limit(line, cut):
    """A card longer than SECTION_MAX_CHARS is cut in the second half of each window: after its
    last run of blanks there, else after its last delimiter there, else at the limit; the pieces
    are the line, in order."""
    assert len(line) > SECTION_MAX_CHARS
    assert [c.text for c in _chunked_pages(line)] == [line[:cut], line[cut:]]


def _dd_concatenation(cards: int, pad: str = "") -> list[str]:
    """A generated procedure step whose STEPLIB is one DD concatenation of `cards` cards."""
    return [
        "//INVPROC  PROC MBR=X",
        "//STEP01   EXEC PGM=INVPGM03,REGION=0M",
        f"{pad}//STEPLIB  DD DISP=SHR,DSN=INVT.LOADLIB.L0000",
        *(f"{pad}//         DD DISP=SHR,DSN=INVT.LOADLIB.L{i:04d}" for i in range(1, cards)),
        f"{pad}//SYSPRINT DD SYSOUT=*",
    ]


def test_an_oversize_jcl_statement_is_cut_between_cards_and_each_piece_opens_with_its_first_card():
    """A JCL statement longer than SECTION_MAX_CHARS is stored in pieces of at most
    SECTION_MAX_CHARS, each cut at a card end; every piece after the first opens with the
    statement's first card, and the pieces without that copy give the statement back."""
    from rosetta.ingest.chunk import SECTION_MAX_CHARS

    member = _dd_concatenation(400)
    cards = member[2:402]
    assert len("\n".join(cards)) > 4 * SECTION_MAX_CHARS
    chunks = _chunked_pages("\n".join(member))
    pieces = [c.text for c in chunks if any(card in c.text.split("\n") for card in cards[1:])]
    assert len(pieces) > 4
    assert all(len(piece) <= SECTION_MAX_CHARS for piece in pieces)
    assert pieces[0].split("\n")[0] == cards[0]
    assert all(piece.startswith(cards[0] + "\n") for piece in pieces[1:])
    own = [piece.split("\n") for piece in pieces[:1]] + [piece.split("\n")[1:] for piece in pieces[1:]]
    assert [card for lines in own for card in lines] == cards


def test_a_piece_of_a_cut_statement_packs_whole_cards_under_a_smaller_cap():
    """Each piece stores one atomic span per card over its stripped text, even when the PDF
    left-pads the cards: a packing cap below the piece keeps whole cards, the first card first."""
    from rosetta.agent.answer import _select_range

    member = _dd_concatenation(400, pad="   ")
    cards = [card.strip() for card in member[2:402]]
    chunks = _chunked_pages("\n".join(member))
    piece = next(c for c in chunks[1:] if cards[200] in c.text)
    stripped = piece.text.strip()
    assert [stripped[s.start : s.end].strip() for s in piece.units] == [ln.strip() for ln in stripped.split("\n")]
    start, end, _ = _select_range(stripped, tuple(piece.units), 2000, None)
    kept = [line.strip() for line in stripped[start:end].split("\n")]
    assert start == 0 and kept[0] == cards[0] and 20 < len(kept) < len(piece.units)
    assert set(kept) <= set(cards)


# The body bound: an overlap seed (at most SPLIT_OVERLAP_CHARS), its separator and an item at the
# cap. No emission path passes it (the property below), so the embed input is bounded by
# construction (tests/test_embed_budget.py).
_BODY_BOUND = SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS + 2

_WS_RE = re.compile(r"\s+")
_HEBREW = "אבגדהוזחטיכלמנסעפצקרשת"


class _Section:
    """Generated section text, every word unique, so the stream can be aligned unambiguously."""

    def __init__(self, rnd) -> None:
        self.rnd = rnd
        self.n = 0

    def word(self) -> str:
        self.n += 1
        k = self.rnd.random()
        if k < 0.1:
            return "".join(self.rnd.choice(_HEBREW) for _ in range(3)) + str(self.n)
        return "".join(self.rnd.choice("abcdefghij") for _ in range(self.rnd.randint(1, 6))) + str(self.n)

    def words(self, k: int) -> str:
        return " ".join(self.word() for _ in range(k))

    def run(self, n: int, alphabet: str) -> str:
        """A run of n characters with no blank: an identifier-like token (each position random)."""
        return "".join(self.rnd.choice(alphabet) for _ in range(n))

    def long_line(self) -> str:
        n = self.rnd.randint(3_600, 20_000)
        k = self.rnd.random()
        if k < 0.3:
            return self.run(n, "0123456789ABCDEF")  # no blank, no delimiter: cut hard
        if k < 0.5:
            return self.run(n, "ABCDEFGH,()=")  # delimiters only
        return self.words(n // 6)[:n]

    def maybe_long(self, line: str) -> str:
        return self.long_line() if self.rnd.random() < 0.08 else line


def _gen_prose(s):
    return ["\n".join(s.maybe_long(s.words(s.rnd.randint(3, 14))) for _ in range(s.rnd.randint(1, 90)))]


def _gen_one_enormous_line(s):
    return [s.words(s.rnd.randint(1_000, 6_000))]


def _gen_token_60k(s):
    return [s.run(60_000, "0123456789ABCDEF")]


def _gen_jcl(s):
    cards = [f"//S{s.n}  EXEC PGM=P{s.word()}" + ("," + s.long_line() if s.rnd.random() < 0.05 else "")]
    for _ in range(s.rnd.randint(1, 500)):
        k = s.rnd.random()
        if k < 0.7:
            cards.append(f"//         DD DISP=SHR,DSN=A.B{s.word()}" + ("," + s.long_line() if s.rnd.random() < 0.02 else ""))
        elif k < 0.85:
            cards.append(f"//D{s.word()} DD DSN=X.Y,DISP=SHR")
        else:
            cards.append(f"//            PARM{s.word()}='V',")
    return ["\n".join(cards)]


def _gen_only_continuations(s):
    return ["\n".join(f"//         DD DISP=SHR,DSN=C.{s.word()}" for _ in range(s.rnd.randint(100, 600)))]


def _gen_sysin(s):
    data = "\n".join(s.maybe_long("  " + s.run(s.rnd.randint(5, 70), "ABCD0123")) for _ in range(s.rnd.randint(1, 80)))
    return [f"//S{s.word()} EXEC PGM=X\n//SYSIN DD *\n  R{s.word()}", data]


def _gen_rexx(s):
    lines = ["/* REXX */"]
    for _ in range(s.rnd.randint(1, 200)):
        k = s.rnd.random()
        if k < 0.7:
            lines.append(f"x{s.word()} = 1; say '{s.maybe_long(s.word())}'")
        elif k < 0.85:
            lines.append(f"call f {s.word()},")
        else:
            lines.append("/* " + s.maybe_long(s.word()) + (" */" if s.rnd.random() < 0.7 else ""))
    return ["\n".join(lines)]


def _gen_console(s):
    return ["\n".join("  " + s.maybe_long(s.words(s.rnd.randint(1, 8))) for _ in range(s.rnd.randint(2, 150)))]


def _gen_code_entries(s):
    out = []
    for code in s.rnd.sample(["0C4", "0C1", "806", "A78", "U4038"], s.rnd.randint(1, 5)):
        body = "\n".join(s.maybe_long(s.words(10)) for _ in range(s.rnd.randint(0, 60)))
        out.append(f"{code}\nExplanation: {s.maybe_long(s.words(12))}\n{body}")
    return ["\n".join(out)]


def _gen_column_table(s):
    rows = ["Parameter   Default   Meaning"] if s.rnd.random() < 0.7 else []
    rows += [f"{s.word()}   {s.word()}   " + s.maybe_long(s.word() + "  " + s.word()) for _ in range(s.rnd.randint(2, 150))]
    return ["\n".join(rows)]


def _gen_bar_table(s):
    rows = ["| Name | Value |", "| --- | --- |"]
    rows += [f"| {s.word()} | {s.maybe_long(s.word())} |" for _ in range(s.rnd.randint(1, 150))]
    return ["\n".join(rows)]


def _gen_tabs_and_form_feeds(s):
    return ["\n".join("\t".join(s.words(1) for _ in range(8)) for _ in range(s.rnd.randint(1, 200))),
            "\f".join(s.words(s.rnd.randint(50, 400)) for _ in range(s.rnd.randint(1, 15)))]


def _gen_mixed_prose_jcl(s):
    return [s.words(8) + "\n" + _gen_jcl(s)[0] + "\n" + s.words(5) + "."]


def _gen_pointed_hebrew(s):
    def word() -> str:
        s.n += 1
        return "".join(s.rnd.choice(_HEBREW) + s.rnd.choice(_POINTS) for _ in range(s.rnd.randint(2, 6))) + str(s.n)

    return ["\n".join(" ".join(word() for _ in range(s.rnd.randint(3, 12))) for _ in range(s.rnd.randint(1, 120)))]


def _gen_presentation_forms(s):
    def word() -> str:
        s.n += 1
        return "".join(s.rnd.choice(_PRESENTATION) for _ in range(s.rnd.randint(2, 8))) + str(s.n)

    return ["\n".join(" ".join(word() for _ in range(s.rnd.randint(3, 12))) for _ in range(s.rnd.randint(1, 120)))]


# Pieces whose NFC form differs from them, in either direction: precomposed and decomposed
# letters, marks that compose or reorder (e with acute and dot below grows), marks without a base
# and in runs, Hangul jamo that compose (shrinks), letters NFC decomposes (grows).
_NFC_PIECES = [
    "\u00e9", "e\u0301", "\u00e9\u0323", "e\u0323\u0301", "\u0301", "\u0323\u0301\u0308\u0323",
    "\u1100\u1161", "\u1112\u1175\u11ab", "\u0958", "\ufb2a", "\u05e9\u05c1\u05b8", "a",
]


def _gen_mixed_normalization(s):
    main = s.rnd.choice(_NFC_PIECES)  # one piece dominates a paragraph, so its change adds up

    def word(pieces: int) -> str:
        s.n += 1
        return "".join(main if s.rnd.random() < 0.85 else s.rnd.choice(_NFC_PIECES) for _ in range(pieces)) + str(s.n)

    if s.rnd.random() < 0.3:
        return [word(s.rnd.randint(500, 2500))]
    return ["\n".join(" ".join(word(s.rnd.randint(3, 12)) for _ in range(s.rnd.randint(3, 14))) for _ in range(s.rnd.randint(20, 120)))]


def _gen_keyword_prose(s):
    """Prose led by REXX keywords, with clause semicolons and apostrophes (the REXX veto, a quote
    left open), and a "/*" mentioned in a sentence."""
    lead = ["Do not", "Call", "Return", "Say", "Exit", "Parse", "Select"]
    lines = [
        f"{s.rnd.choice(lead)} {s.words(s.rnd.randint(3, 9))}; the {s.word()} isn't {s.word()}. Then {s.words(3)}."
        for _ in range(s.rnd.randint(2, 40))
    ]
    if s.rnd.random() < 0.3:
        lines.append(f"Code /* in column 1 to end the {s.word()} data. It stops there.")
    return ["\n".join(lines)]


def _gen_short_block_then_paragraph_at_the_cap(s):
    """A block shorter than the overlap before a paragraph that does not fit beside it, and a
    paragraph whose last line-end cut leaves a remainder under the overlap."""
    short = s.words(s.rnd.randint(2, 40))
    near_cap = s.words(SECTION_MAX_CHARS // 4)[: SECTION_MAX_CHARS - s.rnd.randint(0, 60)]
    remainder = "\n".join(s.words(9) for _ in range(s.rnd.randint(60, 75)))
    return [short, near_cap, remainder]


def _gen_no_blank_lines(s):
    return ["\n".join(s.words(s.rnd.randint(4, 14)) for _ in range(s.rnd.randint(50, 400)))]


_SHAPES = [
    _gen_prose, _gen_one_enormous_line, _gen_token_60k, _gen_jcl, _gen_only_continuations, _gen_sysin,
    _gen_rexx, _gen_console, _gen_code_entries, _gen_column_table, _gen_bar_table,
    _gen_tabs_and_form_feeds, _gen_mixed_prose_jcl, _gen_no_blank_lines, _gen_pointed_hebrew,
    _gen_presentation_forms, _gen_mixed_normalization, _gen_keyword_prose, _gen_short_block_then_paragraph_at_the_cap,
]


def _aligned(source: str, texts: list[str]) -> list[str] | None:
    """Whitespace-insensitive reading of a section's chunks: each chunk is an optional carried
    copy of one source line (a table's heading row, a JCL statement's first card), then an
    overlap (a suffix of what the chunks before it already hold), then the next stretch of the
    source. Returns the carried lines, or None when the chunks do not give the source back."""
    S = _WS_RE.sub("", source)
    lines = {_WS_RE.sub("", ln) for ln in source.split("\n") if ln.strip()}
    p, carried = 0, []
    for text in texts:
        c = _WS_RE.sub("", text)
        first = _WS_RE.sub("", text.lstrip().split("\n", 1)[0])
        for j in range(len(c)):
            if not S.startswith(c[j:], p):
                continue
            head = c[:j]
            if S[:p].endswith(head):
                break
            if first in lines and head.startswith(first) and S[:p].endswith(head[len(first):]):
                carried.append(first)
                break
        else:
            return None
        p += len(c) - j
    return carried if p == len(S) else None


@settings(max_examples=40, derandomize=True, database=None, deadline=None)
@given(st.lists(st.sampled_from(_SHAPES), min_size=1, max_size=6), st.integers(0, 2**32 - 1))
def test_no_chunk_passes_the_body_bound_and_every_section_gives_its_text_back(shapes, seed):
    """Adversarial sections (one enormous line, no blank lines, only continuation cards, a
    60,000-character token, tabs, form feeds, mixed Hebrew and Latin, table rows, SYSIN data,
    code entries, REXX, console, mixed prose and JCL, pointed Hebrew, presentation forms, text
    whose NFC form is longer or shorter than it, prose led
    by REXX keywords, a short block before a paragraph at the cap), half of
    them under a title and three headings of pointed Hebrew near their bounds: every chunk body is
    at most _BODY_BOUND, every dense embed input at most 8,191 bytes NFC normalized, and the
    chunks give the section's text back. Whitespace rule: compared with every whitespace
    character removed (paragraphs are stripped and rejoined, a cut keeps its blanks on either
    side). Overlaps and carried copies are not new text; each carried copy is a heading row of a
    table or a JCL card."""
    import random

    from rosetta.ingest.chunk import (
        _BLANK_SPLIT_RE,
        _build_blocks,
        _cap_input_bytes,
        _fresh_after_cap,
        _is_code_section,
    )
    from rosetta.ingest.classify import is_bar_row, is_heading_row
    from rosetta.ingest.ibm_pdf import ParsedDoc

    rnd = random.Random(seed)
    s = _Section(rnd)
    paras = [para for shape in shapes for para in shape(s)]
    pages = ["\n\n".join(paras[i::2]) for i in range(2)] if len(paras) > 1 and rnd.random() < 0.5 else ["\n\n".join(paras)]
    long_labels = rnd.random() < 0.5
    title = _pointed_words(rnd, 40)[:199] if long_labels else "Bound"
    toc = [[k + 1, _pointed_words(rnd, 30)[:160], 1] for k in range(3)] if long_labels else [[1, "Bound", 1]]
    parsed = ParsedDoc(
        path=Path("bound.pdf"), sha256="0" * 64, doc_id="SA22-0000-00", title=title,
        product="z/OS", version="9.9", vendor="IBM", toc=toc, page_count=len(pages),
    )
    chunks = make_chunks(parsed, pages, [None] * len(pages))
    assert max(len(c.text) for c in chunks) <= _BODY_BOUND
    assert max(_dense_bytes(parsed, c) for c in chunks) <= 8191
    carried = _aligned("\n".join(pages), [c.text for c in chunks])
    assert carried is not None, "the chunks do not give the section's text back"
    source_lines = {_WS_RE.sub("", ln): ln for page in pages for ln in page.split("\n")}
    for line in carried:
        original = source_lines[line]
        assert is_bar_row(original) or is_heading_row(original) or original.lstrip().startswith("//")
    # What each block says it holds first is the next stretch of the source, to its last character:
    # the entry a chunk continues is looked up by these offsets.
    paragraphs = [(0, p.strip()) for page in pages for p in _BLANK_SPLIT_RE.split(page) if p.strip()]
    fresh: list[int] = []
    blocks = _build_blocks(paragraphs, _is_code_section(paragraphs), fresh)
    capped = _cap_input_bytes(blocks, 5000 if long_labels else 200)
    stream, held = _WS_RE.sub("", "".join(p for _, p in paragraphs)), 0
    for (_, _, text, _), new in zip(capped, _fresh_after_cap(blocks, capped, fresh), strict=True):
        assert _WS_RE.sub("", text).endswith(stream[held : held + new])
        held += new
    assert held == len(stream)


def test_a_rexx_string_literal_ends_at_its_line_end():
    """A REXX string literal cannot span lines, so a quote left open (an apostrophe in a word)
    ends at its line end instead of swallowing the rest of the paragraph into one statement."""
    from rosetta.ingest.chunk import _split_rexx_statements

    text = "/* REXX */\nsay 'the job ended\nx = 1\ny = x + 1"
    assert _split_rexx_statements(text) == ["/* REXX */", "say 'the job ended", "x = 1", "y = x + 1"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "Do not restart the system before the dump is taken; the operator\n"
            "Call the support center when the message repeats. Return the\n"
            "form to the owner after the review.",
            None, id="prose-led-by-keywords-with-a-clause-semicolon",
        ),
        pytest.param(
            "Code /* in columns 1 and 2 to end the in-stream data. The reader\nstops there and the job goes on.",
            None, id="prose-mentioning-a-comment-opener",
        ),
        pytest.param("do while more\n  call next\nend;", "rexx", id="code-without-a-sentence-break"),
        pytest.param(
            "Do the step below when the value is set; it stops otherwise. The code reads:\n"
            "call setup(x);\nif (x == 1) {\n}",
            "rexx", id="code-lines-inside-prose-keep-the-trigger",
        ),
        pytest.param("/* REXX */\nSay the word. Then exit the dialog now.", "rexx", id="header-never-vetoed"),
        pytest.param(
            "Call the desk. Then wait for the clerk now.\nReturn the form. Then exit the dialog.\ncount = count + 1",
            "rexx", id="prose-with-an-assignment-line",
        ),
    ],
)
def test_a_paragraph_that_reads_as_prose_is_not_rexx_by_a_headerless_trigger(text, expected):
    """Manual prose opens lines with "Do not", "Call", "Return", ends clauses with ";" and
    mentions "/*": the two headerless REXX triggers no longer make it REXX when it reads as prose
    (a sentence break, mostly letters, no assignment, no statement ";"), unless two or more of its
    lines read as code; a /* REXX header always counts."""
    from rosetta.ingest.chunk import detect_code_region

    assert detect_code_region(text) == expected


def test_the_prose_veto_removes_comments_in_one_pass_however_many_openers_are_unclosed():
    """Closed comments are removed by one scan of the paragraph: 1,000 unclosed `/*` openers take
    as many substring searches as 10 (a lazy comment regex rescans to the end for each)."""
    from rosetta.ingest.chunk import detect_code_region

    class Counted(str):
        finds = 0

        def find(self, *args):
            Counted.finds += 1
            return super().find(*args)

    searches = []
    for openers in (10, 1000):
        Counted.finds = 0
        text = Counted("\n".join("Do not restart the system before the dump /* the operator waits" for _ in range(openers)))
        assert detect_code_region(text) == "rexx"
        searches.append(Counted.finds)
    assert 0 < searches[0] == searches[1]


def test_rexx_fixture_statements_never_split(rexx_pdf):
    from scripts.make_synthetic_pdf import REXX_LINES

    from rosetta.ingest.chunk import _split_rexx_statements

    _, chunks = _chunks_for(rexx_pdf)
    assert chunks, "REXX fixture must produce chunks"
    full = "\n".join(c.text for c in chunks)
    for statement in _split_rexx_statements("\n".join(REXX_LINES)):
        assert statement in full, f"statement split across chunks: {statement[:60]!r}"
    # The block comment is whole in every chunk the overlap duplicates it into.
    comment = "/* Open and validate; RC must be 0\n   before the summary step runs. */"
    assert comment in full
    _, again = _chunks_for(rexx_pdf)
    assert [c.chunk_id for c in chunks] == [c.chunk_id for c in again]


# Table rows are atomic like code statements; the 0.6 column rule is shared with
# classify.is_table_block, never redefined here.


def _table_para(n_rows: int = 120) -> str:
    header = "Parameter   Meaning              Default"
    rows = [f"PARM{i:03d}      Description text {i:03d}      VALUE{i:03d}" for i in range(n_rows)]
    return "\n".join([header, *rows])


def test_mixed_prose_jcl_extracts_cards():
    from rosetta.ingest.chunk import _mixed_jcl_items

    para = (
        "To allocate the dataset use this job.\n"
        "Submit it after IPL completes.\n"
        "//STEP1 EXEC PGM=IEFBR14\n"
        "//DD1 DD DSN=X,DISP=SHR\n"
        "The job ends with condition code zero."
    )
    items = _mixed_jcl_items(para)
    assert items[0] == (
        "To allocate the dataset use this job.\nSubmit it after IPL completes.",
        False,
    )
    assert ("//STEP1 EXEC PGM=IEFBR14", True) in items
    assert ("//DD1 DD DSN=X,DISP=SHR", True) in items
    assert items[-1] == ("The job ends with condition code zero.", False)
    lone = "See //see the manual for details.\nMore prose here."
    assert _mixed_jcl_items(lone) == [(lone, False)]
    # Prose/code boundaries keep the double newline; a cross-page accumulation spans both pages.
    [block] = _chunked_pages(para)
    assert block.text == (
        "To allocate the dataset use this job.\n"
        "Submit it after IPL completes.\n\n"
        "//STEP1 EXEC PGM=IEFBR14\n"
        "//DD1 DD DSN=X,DISP=SHR\n\n"
        "The job ends with condition code zero."
    )
    [across] = _chunked_pages("//A X\n//B Y", "prose tail")
    assert (across.page_start, across.page_end) == (0, 1)
    assert across.text == "//A X\n//B Y\n\nprose tail"


def test_chunk_id_pins_uuid5_namespace_and_key():
    """A literal value catches a namespace or key-format change; the first segment is the source
    revision, never the retired doc_id."""
    import uuid

    from rosetta.ingest.chunk import make_chunk_id

    rev = "ibm|z/os|9.9|" + "1" * 64
    key = rev + "|Only chapter|0|0"
    assert make_chunk_id(rev, "Only chapter", 0, 0) == str(
        uuid.uuid5(uuid.NAMESPACE_URL, key)
    )
    assert make_chunk_id(rev, "Only chapter", 0, 0) == (
        "a1b5c7d0-d365-53d3-a4c2-34fbb3df953e"
    )
    assert make_chunk_id(rev, "Only chapter", 0, 0) != (
        "88bf0502-bc81-5dc1-8165-99b55e6a7835"
    ), "doc-keyed ids are retired: chunk ids are keyed by the source revision"


def test_fallback_sections_split_no_toc_book():
    """No TOC: heading leads open sections; long headingless runs window every 10 pages."""
    from rosetta.ingest.chunk import FALLBACK_MAX_PAGES, fallback_sections

    pages = ["Cover page words."] + [f"1.{i} Subsection topic words here." for i in range(1, 4)]
    first = fallback_sections(pages, "Guide")
    assert [s.heading_path for s in first] == [
        "Guide",
        "Guide > 1.1 Subsection topic words here.",
        "Guide > 1.2 Subsection topic words here.",
        "Guide > 1.3 Subsection topic words here.",
    ]
    assert fallback_sections(pages, "Guide") == first
    plain = [f"Body prose page {i} with enough words." for i in range(25)]
    windowed = fallback_sections(plain, "Guide")
    assert len(windowed) == 3
    assert [(s.page_start, s.page_end) for s in windowed] == [
        (0, FALLBACK_MAX_PAGES),
        (FALLBACK_MAX_PAGES, 2 * FALLBACK_MAX_PAGES),
        (2 * FALLBACK_MAX_PAGES, 25),
    ]
    assert fallback_sections(["Only one page."], "Guide")[0].heading_path == "Guide"


def test_nested_outline_chunks_deepest_once_no_duplicates():
    from rosetta.ingest.chunk import make_chunks, outline_sections
    from rosetta.ingest.ibm_pdf import ParsedDoc

    parsed = ParsedDoc(
        path=__import__("pathlib").Path("nested.pdf"),
        sha256="3" * 64,
        doc_id="SA22-0000-00",
        title="Nested",
        product="z/OS",
        version="9.9",
        vendor="IBM",
        toc=[
            [1, "Chapter 1", 1],
            [2, "Section 1.1", 2],
            [3, "Sub 1.1.1", 3],
            [2, "Section 1.2", 4],
            [1, "Chapter 2", 5],
        ],
        page_count=5,
    )
    sections = outline_sections(parsed)
    assert [(s.heading_path, s.page_start, s.page_end) for s in sections] == [
        ("Chapter 1", 0, 1),
        ("Chapter 1 > Section 1.1", 1, 2),
        ("Chapter 1 > Section 1.1 > Sub 1.1.1", 2, 3),
        ("Chapter 1 > Section 1.2", 3, 4),
        ("Chapter 2", 4, 5),
    ]
    covered = [i for s in sections for i in range(s.page_start, s.page_end)]
    assert sorted(covered) == [0, 1, 2, 3, 4]

    pages = [f"Page {i} unique body text for nesting check." for i in range(5)]
    chunks = make_chunks(parsed, pages, [str(i) for i in range(5)])
    texts = [c.text for c in chunks]
    assert len(texts) == len(set(texts))
    assert any(c.heading_path.endswith("Sub 1.1.1") for c in chunks)

    # Parent and first child on one page: the intro moves to the child, no text dropped.
    same = ParsedDoc(
        path=__import__("pathlib").Path("samepage.pdf"),
        sha256="4" * 64,
        doc_id="SA22-0000-00",
        title="SamePage",
        product="z/OS",
        version="9.9",
        vendor="IBM",
        toc=[[1, "Chapter 3", 3], [2, "Section 1", 3], [3, "Functions", 3], [1, "Chapter 4", 6]],
        page_count=6,
    )
    # Pages 1-2 precede the first bookmark: body under the title.
    assert [(s.heading_path, s.page_start, s.page_end) for s in outline_sections(same)] == [
        ("SamePage", 0, 2),
        ("Chapter 3 > Section 1 > Functions", 2, 5),
        ("Chapter 4", 5, 6),
    ]
    same_pages = [f"Page {i} shared intro text." for i in range(6)]
    same_chunks = make_chunks(same, same_pages, [str(i) for i in range(6)])
    joined = "\n".join(c.text for c in same_chunks)
    for i in (2, 3, 4):
        assert f"Page {i} shared intro text." in joined
    assert len({c.text for c in same_chunks}) == len(same_chunks)


def test_skipped_child_heading_does_not_cut_parent():
    from rosetta.ingest.chunk import make_chunks, outline_sections
    from rosetta.ingest.ibm_pdf import ParsedDoc

    def _parsed(toc, page_count):
        return ParsedDoc(
            path=__import__("pathlib").Path("skipped.pdf"),
            sha256="5" * 64,
            doc_id="SA22-0000-00",
            title="Skipped",
            product="z/OS",
            version="9.9",
            vendor="IBM",
            toc=toc,
            page_count=page_count,
        )

    # 1. Children named as back matter are skipped; Ch 6 still covers pages 82-87.
    p1 = _parsed(
        [
            [1, "Ch 6 Alternate indexes", 80],
            [2, "Appendix B. Notices", 82],
            [2, "Trademarks", 85],
            [2, "Defining an Alternate Index", 88],
            [1, "Ch 7", 95],
        ],
        100,
    )
    s1 = outline_sections(p1)
    assert [(s.heading_path, s.page_start, s.page_end) for s in s1] == [
        ("Skipped", 0, 79),  # pages before the first bookmark
        ("Ch 6 Alternate indexes", 79, 87),
        ("Ch 6 Alternate indexes > Defining an Alternate Index", 87, 94),  # a topic, not the book's index
        ("Ch 7", 94, 100),
    ]
    assert sorted({i for s in s1 for i in range(s.page_start, s.page_end)}) == list(range(100))
    pages1 = [f"Marker page {i} unique." for i in range(100)]
    joined1 = "\n".join(c.text for c in make_chunks(p1, pages1, [str(i) for i in range(100)]))
    for i in (81, 82, 83, 84, 85, 86):
        assert f"Marker page {i} unique." in joined1

    # 2. Empty title after cleaning is skipped: Chapter 1 runs to Real child.
    p2 = _parsed(
        [[1, "Chapter 1", 10], [2, "   ", 12], [2, "Real child", 15], [1, "Chapter 2", 20]],
        25,
    )
    s2 = outline_sections(p2)
    assert [(s.heading_path, s.page_start, s.page_end) for s in s2] == [
        ("Skipped", 0, 9),  # pages before the first bookmark
        ("Chapter 1", 9, 14),
        ("Chapter 1 > Real child", 14, 19),
        ("Chapter 2", 19, 25),
    ]
    assert sorted({i for s in s2 for i in range(s.page_start, s.page_end)}) == list(range(25))

    # 3. Front matter inside the limit (Contents@2) is skipped: Preface runs to Chapter 1.
    p3 = _parsed([[1, "Preface", 1], [1, "Contents", 2], [1, "Chapter 1", 6]], 20)
    s3 = outline_sections(p3)
    assert [(s.heading_path, s.page_start, s.page_end) for s in s3] == [
        ("Preface", 0, 5),
        ("Chapter 1", 5, 20),
    ]
    assert sorted({i for s in s3 for i in range(s.page_start, s.page_end)}) == list(range(20))


@pytest.mark.parametrize(
    ("labels", "expected_label"),
    [
        (["1-6", "1-7"], "1-6–1-7"),  # fully labeled: unchanged printed range
        (["", ""], ""),  # no /PageLabels: PyMuPDF returns ''
        ([None, "1"], ""),  # partial: the surviving label must not understate the span
        (["A-", "A-"], ""),  # repeated folio across a 2-page span locates nothing
        (["1-6"], ""),  # label list shorter than the span: missing page is unlabeled
        (None, ""),
        (["2", "1"], ""),  # restarted /PageLabels: never a backwards range
        (["1-12", "2-1"], "1-12–2-1"),  # chapter-folio boundary advances
        (["ix", "x"], "ix–x"),  # roman front matter advances
        (["A-9", "B-1"], "A-9–B-1"),  # appendix letter advances
        (["xii", "1-1"], ""),  # style change: no order to prove the span
    ],
)
def test_make_chunks_stores_physical_span_and_honest_label(labels, expected_label):
    """page_start/page_end are 0-based inclusive; identity still pins page_start."""
    from rosetta.ingest.chunk import make_chunk_id, make_chunks
    from rosetta.ingest.ibm_pdf import ParsedDoc
    from rosetta.ingest.identity import source_rev_key

    parsed = ParsedDoc(
        path=__import__("pathlib").Path("span.pdf"),
        sha256="1" * 64,
        doc_id="SA22-0000-01",
        title="Span",
        product="z/OS",
        version="9.9",
        vendor="IBM",
        toc=[[1, "Only chapter", 1]],
        page_count=2,
    )
    chunks = make_chunks(parsed, ["Alpha paragraph here.", "Beta paragraph here."], labels)
    assert len(chunks) == 1
    (chunk,) = chunks
    assert (chunk.page_start, chunk.page_end) == (0, 1)
    assert chunk.page_label == expected_label
    rev = source_rev_key("IBM", "z/OS", "9.9", "1" * 64)
    assert chunk.chunk_id == make_chunk_id(rev, "Only chapter", 0, 0)


def test_make_chunks_single_labeled_page_keeps_label():
    from rosetta.ingest.chunk import _page_label_range

    assert _page_label_range(["A-"]) == "A-"
    assert _page_label_range([""]) == ""
    assert _page_label_range([]) == ""


@pytest.mark.parametrize(
    "labels",
    [["1", "2", "3", "1", "2"], ["3", "1", "2"], ["1", "2", "2"], ["1-3", "1-1", "1-4"]],
)
def test_page_label_range_is_empty_unless_every_page_advances(labels):
    from rosetta.ingest.chunk import _page_label_range

    assert _page_label_range(labels) == ""


def test_restarted_page_labels_never_store_an_inverted_range(tmp_path):
    """Two /PageLabels rules label pages 1,2,3,1,2,3: a span reading '2–1' stores ''."""
    import pymupdf

    path = tmp_path / "WX10-0012-00_restart.pdf"
    doc = pymupdf.open()
    for i in range(1, 7):
        doc.new_page().insert_text((72, 72), f"Widget marker PG{i:02d} plain fixture prose.")
    doc.set_toc([[1, "Intro", 1], [1, "Body", 2], [1, "Tail", 5]])
    doc.set_page_labels([
        {"startpage": 0, "prefix": "", "style": "D", "firstpagenum": 1},
        {"startpage": 3, "prefix": "", "style": "D", "firstpagenum": 1},
    ])
    doc.save(path)
    doc.close()

    by_heading = {c.heading_path: c for c in _pipeline_chunks(path)}
    assert (by_heading["Body"].page_start, by_heading["Body"].page_end) == (1, 3)
    assert by_heading["Body"].page_label == ""
    assert by_heading["Intro"].page_label == "1"
    assert by_heading["Tail"].page_label == "2\u20133"


# Generated PDFs through parse_pdf -> _extract_page_texts -> strip_chrome -> make_chunks.


def _pipeline_chunks(path):
    import pymupdf

    from rosetta.ingest.run_ingest import _extract_page_texts

    parsed = parse_pdf(path)
    with pymupdf.open(path) as doc:
        texts, labels = _extract_page_texts(doc)
    return make_chunks(parsed, strip_chrome(texts), labels)


# 1-based outline page -> (level, title). "Contents" is front matter inside the
# limit; "Index" / "Notices" match SKIP_ALWAYS_RE; "" is empty.
_DEEP_TOC = [
    (1, "Contents", 1),
    (1, "Chapter 1 Overview", 2),
    (2, "Section 1.1 Setup", 3),
    (3, "Part 1.1.1 Install", 4),
    (4, "Step 1.1.1.1 Unpack", 5),
    (4, "Index", 6),
    (4, "", 7),
    (3, "Part 1.1.2 Verify", 8),
    (2, "Notices", 9),
    (2, "Section 1.2 Tuning", 10),
    (1, "Chapter 2 Reference", 11),
    (1, "Chapter 3 Limits", 12),
]


def _deep_outline_pdf(path, label_rules=None):
    import pymupdf

    doc = pymupdf.open()
    for i in range(1, 13):
        doc.new_page().insert_text((72, 72), f"Widget marker PG{i:02d} original fixture text.")
    doc.set_toc([[level, title, page] for level, title, page in _DEEP_TOC])
    if label_rules:
        doc.set_page_labels(label_rules)
    doc.save(path)
    doc.close()
    return path


@pytest.mark.parametrize(
    "label_rules",
    [None, [{"startpage": 4, "prefix": "", "style": "D", "firstpagenum": 1}]],
    ids=["no-pagelabels", "labels-start-after-page-0"],
)
def test_deep_outline_pdf_chunks_each_page_once_under_deepest_kept_section(tmp_path, label_rules):
    """Unlabeled or partially labeled pages never fail the document or invent a label."""
    chunks = _pipeline_chunks(_deep_outline_pdf(tmp_path / "WX10-0010-00_deep.pdf", label_rules))
    paths = {c.heading_path for c in chunks}
    deepest = "Chapter 1 Overview > Section 1.1 Setup > Part 1.1.1 Install > Step 1.1.1.1 Unpack"
    assert deepest in paths
    owner = {}
    for page in range(2, 13):  # outline pages 2..12 carry body text; page 1 is front matter
        marker = f"PG{page:02d}"
        holders = [c.heading_path for c in chunks if marker in c.text]
        assert len(holders) == 1, f"{marker} chunked {len(holders)} times"
        owner[page] = holders[0]
    assert "PG01" not in "".join(c.text for c in chunks)
    # Skipped entries' pages stay with the kept section that precedes them.
    assert owner[6] == owner[7] == deepest
    assert owner[9] == "Chapter 1 Overview > Section 1.1 Setup > Part 1.1.2 Verify"
    assert owner[10] == "Chapter 1 Overview > Section 1.2 Tuning"
    assert owner[12] == "Chapter 3 Limits"
    by_start = {c.page_start: c for c in chunks}
    if label_rules is None:
        assert {c.page_label for c in chunks} == {""}
    else:
        # Pages 0-3 precede the first label rule: no label, never a guess.
        assert all(c.page_label == "" for c in chunks if c.page_start < 4)
        assert by_start[10].page_label == "7" and by_start[11].page_label == "8"


def _prose_pdf(path, toc, pages=5):
    import pymupdf

    doc = pymupdf.open()
    for i in range(1, pages + 1):
        doc.new_page().insert_text(
            (72, 72), f"Widget marker PG{i:02d} describes the fixture queue in plain prose."
        )
    doc.set_toc(toc)
    doc.set_metadata({"title": "Widget Queue Guide"})
    doc.save(path)
    doc.close()
    return path


@pytest.mark.parametrize(
    ("toc", "dropped", "owners"),
    [
        # One late bookmark. Pages 1-4 have no entry at all.
        ([[1, "Appendix A", 5]], set(), {1: "Widget Queue Guide", 4: "Widget Queue Guide",
                                         5: "Appendix A"}),
        # Named front matter inside the limit (max(2, 0.15 * 5) = 2) is still
        # skipped; the pages it would claim past the limit are body.
        ([[1, "Contents", 1], [1, "Appendix A", 5]], {1, 2},
         {3: "Widget Queue Guide", 4: "Widget Queue Guide", 5: "Appendix A"}),
        # Every entry skipped: the document must not vanish.
        ([[1, "Contents", 1]], {1, 2}, {3: "Widget Queue Guide", 5: "Widget Queue Guide"}),
        # An always-skipped heading before the first kept entry.
        ([[1, "Notices", 1], [1, "Chapter 1", 4]], {1, 2},
         {3: "Widget Queue Guide", 4: "Chapter 1", 5: "Chapter 1"}),
        # An un-bookmarked cover before the named front matter.
        ([[1, "Contents", 2], [1, "Chapter 1", 3]], {2},
         {1: "Widget Queue Guide", 3: "Chapter 1"}),
    ],
    ids=["late-entry", "front-matter-then-late-entry", "all-skipped", "notices-first",
         "cover-then-contents"],
)
def test_partial_outline_chunks_every_body_page(tmp_path, toc, dropped, owners):
    """Only named front matter inside the limit is skipped; pages no kept entry covers go
    under the document title."""
    chunks = _pipeline_chunks(_prose_pdf(tmp_path / "WX10-0011-00_partial.pdf", toc))
    for page in range(1, 6):
        holders = [c.heading_path for c in chunks if f"PG{page:02d}" in c.text]
        assert len(holders) == (0 if page in dropped else 1), f"PG{page:02d}: {holders}"
        if page in owners:
            assert holders == [owners[page]]


def _table_pdf(path):
    """Each column is drawn whole, so plain extraction yields column lists, not rows."""
    import pymupdf

    columns = [
        ("Parameter", ["MAXJOBS", "MAXUSERS", "MAXWAIT", "MAXQ"]),
        ("Default", ["200", "50", "30", "10"]),
        ("Meaning", ["Maximum queued jobs", "Maximum signed on users",
                     "Seconds before timeout", "Queue depth"]),
    ]
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "Chapter 1 Limits", fontsize=12)
    x = 72
    for head, cells in columns:
        page.insert_text((x, 100), head, fontsize=10)
        for row, cell in enumerate(cells, start=1):
            page.insert_text((x, 100 + 14 * row), cell, fontsize=10)
        x += 140
    doc.set_toc([[1, "Chapter 1 Limits", 1]])
    doc.save(path)
    doc.close()
    return path


_TABLE_ROWS = [
    ("MAXJOBS", "200", "Maximum queued jobs"),
    ("MAXUSERS", "50", "Maximum signed on users"),
    ("MAXWAIT", "30", "Seconds before timeout"),
    ("MAXQ", "10", "Queue depth"),
]


def test_column_major_table_pdf_keeps_text_cells_and_location(tmp_path):
    chunks = _pipeline_chunks(_table_pdf(tmp_path / "WX10-0011-00_table.pdf"))
    assert [(c.heading_path, c.page_start) for c in chunks] == [("Chapter 1 Limits", 0)]
    text = chunks[0].text
    for head in ("Parameter", "Default", "Meaning"):
        assert head in text
    for name, _default, meaning in _TABLE_ROWS:
        assert name in text and meaning in text
    lines = text.splitlines()
    for name, default, meaning in _TABLE_ROWS:
        assert f"{name}  {default}  {meaning}" in lines
    assert "Parameter  Default  Meaning" in lines
    order = [lines.index(f"{n}  {d}  {m}") for n, d, m in _TABLE_ROWS]
    assert order == sorted(order)


def _split_table_pdf(path, rows):
    """One column-major table, drawn column by column on a tall page, long enough to split."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(height=60 + 14 * (len(rows) + 6))
    page.insert_text((72, 60), "Chapter 1 Limits", fontsize=12)
    for c in range(len(rows[0])):
        for r, row in enumerate(rows):
            page.insert_text((72 + 140 * c, 100 + 14 * r), row[c], fontsize=10)
    doc.set_toc([[1, "Chapter 1 Limits", 1]])
    doc.save(path)
    doc.close()
    return path


def test_rebuilt_table_rows_are_typed_table_stored_whole_and_carry_their_header(tmp_path):
    rows = [("Parameter", "Default", "Meaning")]
    rows += [(f"PARM{i:03d}", str(10 * i), f"Meaning of value {i}") for i in range(160)]
    chunks = _pipeline_chunks(_split_table_pdf(tmp_path / "WX10-0020-00_split.pdf", rows))
    want = {" ".join(row) for row in rows}
    holding = [c for c in chunks if any(ln.startswith("PARM") for ln in c.text.splitlines())]
    assert len(holding) > 1, "the table must need several chunks or the test is vacuous"
    assert {c.chunk_type for c in holding} == {"table"}
    stored = {" ".join(ln.split()) for c in holding for ln in c.text.splitlines() if ln.startswith("PARM")}
    assert stored == want - {" ".join(rows[0])}, "a row was cut or changed"
    assert {" ".join(c.text.splitlines()[0].split()) for c in holding[1:]} == {" ".join(rows[0])}


def test_a_split_column_table_opens_each_continuation_chunk_with_its_heading_row():
    table = _table_para(200)
    chunks = _chunked_pages(table)
    assert len(chunks) > 2
    assert all(c.text.startswith(table.splitlines()[0] + "\n") for c in chunks)
    # A first row that names no table heading is a data row: nothing is carried.
    first, *rest = table.splitlines()[1:]
    later = _chunked_pages("\n".join([first, *rest]))[1:]
    assert later and not any(c.text.startswith(first + "\n") for c in later)


def test_a_bar_row_holding_a_code_mark_stays_a_row_of_its_table():
    """A cell may hold a JCL comment card or a semicolon: no code rule cuts a row, in either of
    the Word tool's forms (one paragraph of rows, with its header carried; one row per paragraph,
    each row standing alone, where only the prose overlap opening a chunk is a part of a row)."""
    header = "| Card | Meaning |"
    rows = [f"| //S{i:03d} EXEC | step {i}; data follows and /* ends it |" for i in range(90)]
    for page, carried in (("\n".join([header, *rows]), True), ("\n\n".join([header, *rows]), False)):
        chunks = _chunked_pages(page)
        assert len(chunks) > 1
        if carried:
            assert all(c.text.startswith(header + "\n") for c in chunks)
        else:
            assert not any(c.text.startswith(header + "\n") for c in chunks[1:])
        lines = [line for n, c in enumerate(chunks) for line in c.text.splitlines()[1 if n and not carried else 0 :] if line]
        assert set(lines) == {header, *rows}


def test_a_row_over_the_size_limit_is_split_by_size_and_every_piece_reaches_the_answer():
    """No table rule makes a chunk too big to pack: a row within the limit is whole; a longer row
    is cut into SECTION_MAX_CHARS pieces in order, each piece opening a chunk that carries its
    table's header. Rows of 3,000, 3,600, 4,100 and 9,000 characters in a headed bar table, a
    step table (one row per paragraph, a code mark in a cell) and a headed column table (the form
    the PDF extractor rebuilds). Every piece must be inside what answer packing takes."""
    from rosetta.agent.answer import _select_range
    from rosetta.ingest.chunk import SECTION_MAX_CHARS, SPLIT_OVERLAP_CHARS, units_for_text

    def filler(n: int, key: str) -> str:
        words = (f"{key} keeps the archive pool count and the restart window. " * (n // 40 + 2))
        return words[:n]

    sizes = (3000, 3600, 4100, 9000)
    bar_head = "| Name | Purpose |"
    bar = [f"| B{n} | {filler(n - 8 - len(str(n)), f'b{n}')} |" for n in sizes]
    step = [f"| S{n} | {filler(n - 22 - len(str(n)), f's{n}')}; then /* ends |" for n in sizes]
    col_head = "Parameter  Default  Meaning"
    col = [f"C{n}  {n}  {filler(n - 5 - 2 * len(str(n)), f'c{n}')}" for n in sizes]
    assert [len(r) for r in (*bar, *step, *col)] == [*sizes] * 3
    page = "\n\n".join(["\n".join([bar_head, *bar]), bar_head, *step, "\n".join([col_head, *col])])
    chunks = _chunked_pages(page)
    bound = SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS
    assert max(len(c.text) for c in chunks) <= bound
    taken = []
    for c in chunks:
        text = c.text.strip()
        spans = tuple(c.units) if c.units is not None else units_for_text(text)
        selected = _select_range(text, spans, 4000, None)
        assert selected is not None, f"chunk {c.ordinal} cannot be packed"
        taken.append(text[selected[0] : selected[1]])
    for head, rows in ((bar_head, bar), (None, step), (col_head, col)):
        for row in rows:
            key = re.search(r"[bsc]\d+ keeps", row).group()
            holders = [n for n, c in enumerate(chunks) if key in c.text]
            if len(row) <= SECTION_MAX_CHARS:
                assert any(row.strip() in taken[n] for n in holders)  # packing reads stripped text
                continue
            pieces = []
            for n in holders:
                text = chunks[n].text
                if head is not None:
                    assert text.startswith(head + "\n"), f"{row[:8]!r} piece lacks its header"
                    text = text[len(head) + 1 :]
                assert taken[n] == chunks[n].text.strip(), f"a piece of {row[:8]!r} is not packed whole"
                pieces.append(text)
            assert "".join(pieces) == row and all(len(piece) <= SECTION_MAX_CHARS for piece in pieces)


def test_a_piece_of_a_long_row_carries_the_header_only_where_the_two_fit():
    from rosetta.ingest.chunk import SECTION_MAX_CHARS, SPLIT_OVERLAP_CHARS

    head = "| Name | " + "the purpose of this column, written out at length " * 10 + "|"
    row = "| R1 | " + "keeps the archive pool count and the restart window " * 170 + "|"
    assert len(head) > SPLIT_OVERLAP_CHARS and len(row) > 2 * SECTION_MAX_CHARS
    chunks = _chunked_pages(f"{head}\n| R0 | short |\n{row}")
    pieces, carries = [], []
    for holder in chunks:
        carried = holder.text.startswith(head + "\n")
        piece = holder.text[len(head) + 1 :] if carried else holder.text
        if piece not in row:
            continue
        assert carried is (len(head) + 1 + len(piece) <= SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS)
        assert len(holder.text) <= SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS
        pieces.append(piece)
        carries.append(carried)
    assert "".join(pieces) == row and set(carries) == {True, False}


def test_an_overlap_never_opens_a_chunk_with_rows_of_a_table_that_has_ended():
    """A table, a short note, then a long paragraph: the chunk the paragraph opens does not
    begin with the table's last rows standing without their header."""
    header = "| Volume | Pool |"
    rows = [f"| VOL{i:03d} | pool {i} holds the nightly archive copies of the batch window jobs |" for i in range(38)]
    note = "Short note."
    prose = "The archive pools rotate weekly. " * 40
    chunks = _chunked_pages("\n".join([header, *rows]) + "\n\n" + note + "\n\n" + prose)
    assert len(chunks) == 2 and prose.strip() in chunks[1].text
    assert [line for line in chunks[1].text.splitlines() if line in rows] == []


def test_an_overlap_starting_on_a_row_boundary_never_opens_a_chunk_without_its_heading_row():
    """Two pieces of a column table, each under its heading row; the sizes put the start of the
    400-character overlap exactly on a row of the first piece. Every row a chunk holds stands
    under a heading row in that chunk."""
    head = "Parameter  Default  Meaning"
    first = [f"PRM{i:03d}  {i * 7}  limit {i} for the queue" + "x" * (i * 2 % 5) for i in range(85)]
    second = [f"PRM{i:03d}  {i * 7}  limit {i} for the queue" for i in range(85, 145)]
    from rosetta.ingest.chunk import SPLIT_OVERLAP_CHARS

    chunks = _chunked_pages("\n".join([head, *first]) + "\n\n" + "\n".join([head, *second]))
    assert len(chunks) > 1
    tail = chunks[0].text[-SPLIT_OVERLAP_CHARS:]
    assert tail.startswith(("PRM", "\n")), "the sizes no longer put the overlap's start on a row boundary"
    for chunk in chunks:
        lines = chunk.text.split("\n")
        rows = [n for n, line in enumerate(lines) if line.startswith("PRM")]
        assert rows and head in lines[: rows[0]], f"chunk {chunk.ordinal} opens on rows without the heading row"


def _change_bar_pdf(path):
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "Chapter 1 Limits", fontsize=12)
    y = 100
    for i in range(6):
        page.insert_text((50, y), "|", fontsize=10)
        page.insert_text((72, y), f"Revised sentence {i} about the widget limit.", fontsize=10)
        y += 14
    for _ in range(8):
        page.insert_text((50, y), "|", fontsize=10)
        y += 12
    doc.set_toc([[1, "Chapter 1 Limits", 1]])
    doc.save(path)
    doc.close()
    return path


def test_change_bar_pdf_keeps_prose_in_order(tmp_path):
    (chunk,) = _pipeline_chunks(_change_bar_pdf(tmp_path / "WX10-0012-00_bars.pdf"))
    assert chunk.heading_path == "Chapter 1 Limits"
    prose = [ln for ln in chunk.text.splitlines() if ln.startswith("Revised sentence")]
    assert prose == [f"Revised sentence {i} about the widget limit." for i in range(6)]
    assert not [ln for ln in chunk.text.splitlines() if ln.strip() == "|"]


def _bars_beside(page, bar_x, text_x, y0, lines, leading=14):
    for i, line in enumerate(lines):
        page.insert_text((bar_x, y0 + leading * i), "|", fontsize=10)
        page.insert_text((text_x, y0 + leading * i), line, fontsize=10)


def test_change_bars_past_ten_percent_beside_hanging_headings_are_removed(tmp_path):
    prose = [f"Revised sentence {i} about the widget limit." for i in range(5)]

    def draw(page):
        page.insert_text((40, 86), "Hanging heading", fontsize=11)
        _bars_beside(page, 64, 160, 100, prose)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0013-00_hang.pdf", draw))
    assert not [ln for ln in chunk.text.splitlines() if ln.strip() == "|"]
    assert [ln for ln in chunk.text.splitlines() if ln.startswith("Revised")] == prose


def test_change_bars_in_a_column_gutter_are_removed(tmp_path):
    left = [f"Left column sentence {i} stays as it was." for i in range(5)]
    right = [f"Right column sentence {i} was revised." for i in range(5)]

    def draw(page):
        for i, line in enumerate(left):
            page.insert_text((60, 100 + 14 * i), line, fontsize=9)
        _bars_beside(page, 300, 312, 100, right)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0014-00_gutter.pdf", draw))
    lines = chunk.text.splitlines()
    assert not [ln for ln in lines if ln.strip() == "|"]
    assert all(s in lines for s in left + right)


def test_gutter_bars_beside_table_cells_are_kept(tmp_path):
    cells = ["LFAREA", "PROGxx", "IEASYSxx", "SMFPRMxx", "CONSOLxx"]

    def draw(page):
        for i, cell in enumerate(cells):
            page.insert_text((60, 100 + 14 * i), cell, fontsize=10)
        _bars_beside(page, 300, 312, 100, [f"value {i}" for i in range(5)])

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0015-00_cells.pdf", draw))
    assert chunk.text.splitlines().count("|") == 5


def test_gutter_bars_beside_table_prose_cells_are_removed(tmp_path):
    keys = ["LFAREA", "PROGxx", "IEASYSxx", "SMFPRMxx", "CONSOLxx"]
    sentences = [f"Setting {i} controls the storage limit." for i in range(5)]

    def draw(page):
        for i, key in enumerate(keys):
            page.insert_text((60, 100 + 14 * i), key, fontsize=10)
        _bars_beside(page, 200, 212, 100, sentences)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0016-00_prose_cells.pdf", draw))
    lines = chunk.text.splitlines()
    assert "|" not in [ln.strip() for ln in lines]
    assert all(any(s in ln for ln in lines) for s in sentences + keys)


def _draw_columns(page, columns, x0=72, y0=100, step=140, leading=14, wrapped=()):
    """'|' in a cell starts a continuation line; rows in `wrapped` (0-based) reserve one extra
    line in every column."""
    for c, (head, cells) in enumerate(columns):
        x = x0 + step * c
        page.insert_text((x, y0), head, fontsize=10)
        for row, cell in enumerate(cells):
            top = y0 + leading * (row + 1 + sum(1 for w in wrapped if w < row))
            for k, piece in enumerate(cell.split("|")):
                page.insert_text((x, top + leading * k), piece, fontsize=10)


def _one_page_pdf(path, draw):
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 60), "Chapter 1 Limits", fontsize=12)
    draw(page)
    doc.set_toc([[1, "Chapter 1 Limits", 1]])
    doc.save(path)
    doc.close()
    return path


def test_column_major_wrapped_rows_and_repeated_headers(tmp_path):
    cols = [
        ("Name", ["ALPHA", "BETA", "Name", "GAMMA", "DELTA"]),
        ("Value", ["11", "22", "Value", "33", "44"]),
        ("Note", ["first note", "second note|continues here", "Note", "third note", "fourth note"]),
    ]
    path = _one_page_pdf(
        tmp_path / "WX10-0013-00_wrap.pdf",
        lambda page: _draw_columns(page, cols, wrapped=(1,)),
    )
    (chunk,) = _pipeline_chunks(path)
    lines = chunk.text.splitlines()
    for row in ("ALPHA  11  first note", "BETA  22  second note", "GAMMA  33  third note",
                "DELTA  44  fourth note"):
        assert row in lines, row
    assert lines.count("Name  Value  Note") == 2  # header + repeat, both whole rows
    assert "continues here" in lines  # wrapped tail kept, directly after its row
    assert lines.index("continues here") == lines.index("BETA  22  second note") + 1
    # The row rebuild only reorders words: none added or lost.
    import collections

    ((plain, extracted),) = _plain_vs_extracted(path)
    assert extracted != plain
    assert collections.Counter(extracted.split()) == collections.Counter(plain.split())


def test_prose_beside_table_is_not_merged_into_rows(tmp_path):
    cols = [
        ("Key", ["K1", "K2", "K3"]),
        ("Val", ["7", "8", "9"]),
    ]

    def draw(page):
        import pymupdf

        _draw_columns(page, cols, step=60)
        page.insert_textbox(
            pymupdf.Rect(260, 90, 540, 200),
            "This sidebar paragraph explains in ordinary running prose how the "
            "listed keys are chosen and why their values matter to operators.",
            fontsize=10,
        )

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0014-00_side.pdf", draw))
    lines = chunk.text.splitlines()
    for row in ("K1  7", "K2  8", "K3  9"):
        assert row in lines
    prose = " ".join(ln for ln in lines if ln not in {"Key  Val", "K1  7", "K2  8", "K3  9"})
    assert "This sidebar paragraph explains in ordinary running prose how the" in prose


def _plain_vs_extracted(path):
    import pymupdf

    from rosetta.ingest.ibm_pdf import extract_page_text

    with pymupdf.open(path) as doc:
        return [(p.get_text(), extract_page_text(p)) for p in doc]


def test_multicolumn_prose_extraction_is_byte_identical_to_plain(tmp_path):
    import pymupdf

    doc = pymupdf.open()
    boxed = doc.new_page()
    for rect, text in (
        (pymupdf.Rect(50, 50, 280, 200), "Left column paragraph one. " * 12),
        (pymupdf.Rect(310, 50, 540, 200), "Right column paragraph one. " * 12),
        (pymupdf.Rect(50, 230, 280, 400), "Left column paragraph two. " * 12),
        (pymupdf.Rect(310, 230, 540, 400), "Right column paragraph two. " * 12),
    ):
        boxed.insert_textbox(rect, text, fontsize=10)
    lined = doc.new_page()
    for col, x in (("Left", 50), ("Right", 310)):
        for i in range(10):
            lined.insert_text((x, 100 + 12 * i), f"{col} line {i} of the {col} column text here", fontsize=10)
    single = doc.new_page()
    for i in range(10):
        single.insert_text((72, 100 + 14 * i), f"Single column sentence number {i} runs the full width.", fontsize=10)
    path = tmp_path / "WX10-0015-00_prose.pdf"
    doc.save(path)
    doc.close()
    pairs = _plain_vs_extracted(path)
    assert len(pairs) == 3
    for plain, extracted in pairs:
        assert extracted == plain


def test_row_major_drawn_table_cells_share_a_line(tmp_path):
    rows = [("Name", "Value", "Note"), ("A1", "1", "one"), ("B2", "2", "two"), ("C3", "3", "three")]

    def draw(page):
        for r, cells in enumerate(rows):
            for c, cell in enumerate(cells):
                page.insert_text((72 + 140 * c, 100 + 14 * r), cell, fontsize=10)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "WX10-0016-00_rowmajor.pdf", draw))
    lines = chunk.text.splitlines()
    for r in rows:
        assert "  ".join(r) in lines


def test_lone_header_pair_on_one_baseline_is_not_merged(tmp_path):

    def draw(page):
        page.insert_text((72, 780), "Widget Guide", fontsize=9)
        page.insert_text((480, 780), "Page 3", fontsize=9)
        page.insert_text((72, 100), "Plain body sentence one.", fontsize=10)

    ((plain, extracted),) = _plain_vs_extracted(_one_page_pdf(tmp_path / "WX10-0018-00_hdr.pdf", draw))
    assert extracted == plain


@pytest.mark.parametrize("columns", [
    (["If the system fails,", "do not restart it.", "First preserve the dump.", "Then call the owner."],
     ["During normal scheduled work,", "restart is usually permitted.", "Check the approved window.", "Record the completed action."]),
])
def test_short_independent_column_procedures_keep_original_sequence(tmp_path, columns):
    import pymupdf

    from rosetta.ingest.ibm_pdf import extract_page_text

    with pymupdf.open() as doc:
        page = doc.new_page(width=612, height=792)
        for x, lines in zip((55, 325), columns, strict=True):
            page.insert_text((x, 90), "\n".join(lines), fontsize=12, lineheight=1.5)
        assert extract_page_text(page) == page.get_text()
        path = tmp_path / "independent-procedures.pdf"
        doc.save(path)
    joined = "\n".join(c.text for c in _pipeline_chunks(path))
    for lines in columns:
        assert "\n".join(lines) in joined


def test_short_prose_beside_captioned_table_keeps_associations(tmp_path):
    cols = [("Key", ["K1", "K2", "K3"]), ("Value", ["7", "8", "9"])]
    sidebar = ["If the system fails,", "do not restart it.", "First preserve the dump.", "Then call the owner."]

    def draw(page):
        page.insert_text((72, 82), "Table 1. Approved limits", fontsize=10)
        _draw_columns(page, cols, step=60)
        page.insert_text((325, 100), "\n".join(sidebar), fontsize=10, lineheight=1.4)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "caption-sidebar.pdf", draw))
    lines = chunk.text.splitlines()
    assert "Table 1. Approved limits" in lines
    assert all(row in lines for row in ("Key  Value", "K1  7", "K2  8", "K3  9"))
    assert "\n".join(sidebar) in chunk.text
    assert lines.index("Table 1. Approved limits") < lines.index("Key  Value")


def test_centered_multiword_headings_keep_wrapped_row_associations(tmp_path):
    columns = [
        (84, 72, "Parameter name", ["MAXJOBS", "RESVBUF", "DYNALLOC"]),
        (234, 250, "Default value", ["200", "64", "32"]),
        (370, 350, "Description", ["Maximum queued jobs.", "Reserved buffers|continues here.", "Allocation slots."]),
    ]

    def draw(page):
        page.insert_text((72, 70), "Table 1. Original example", fontsize=10)
        for heading_x, data_x, heading, values in columns:
            page.insert_text((heading_x, 100), heading, fontsize=10)
            for row, value in enumerate(values):
                y = 114 + 14 * (row + int(row > 1))
                for continuation, line in enumerate(value.split("|")):
                    page.insert_text((data_x, y + 14 * continuation), line, fontsize=10)
        for row, line in enumerate(["Keep this note.", "Read before use.", "Then proceed."]):
            page.insert_text((510, 114 + 14 * row), line, fontsize=10)

    (chunk,) = _pipeline_chunks(_one_page_pdf(tmp_path / "centered-heading-table.pdf", draw))
    lines = chunk.text.splitlines()
    for expected in ["MAXJOBS  200  Maximum queued jobs.", "RESVBUF  64  Reserved buffers", "DYNALLOC  32  Allocation slots."]:
        assert expected in lines
    assert lines.index("continues here.") == lines.index("RESVBUF  64  Reserved buffers") + 1
    assert chunk.text.index("Table 1. Original example") < chunk.text.index("MAXJOBS  200")
    assert "Keep this note.\nRead before use.\nThen proceed." in chunk.text


def test_overlapping_headings_cannot_share_one_inferred_data_column(tmp_path):
    def draw(page):
        for x, heading in [(84, "Parameter"), (110, "Value"), (350, "Description")]:
            page.insert_text((x, 100), heading, fontsize=10)
        for x, values in [(116, ["K1", "K2", "K3"]), (250, ["200", "64", "32"]),
                          (350, ["First limit", "Second limit", "Third limit"])]:
            for row, value in enumerate(values):
                page.insert_text((x, 114 + 14 * row), value, fontsize=10)

    ((plain, extracted),) = _plain_vs_extracted(_one_page_pdf(tmp_path / "ambiguous-headings.pdf", draw))
    assert extracted == plain


def test_standalone_diagram_bar_in_body_is_preserved(tmp_path):
    def draw(page):
        for y, text in ((100, "Input"), (114, "|"), (128, "Output")):
            page.insert_text((220, y), text, fontsize=10)
        page.insert_text((50, 114), "|", fontsize=10)  # one glyph alone is not a change-bar run

    ((plain, extracted),) = _plain_vs_extracted(_one_page_pdf(tmp_path / "diagram.pdf", draw))
    assert extracted == plain
    (chunk,) = _pipeline_chunks(tmp_path / "diagram.pdf")
    assert "Input\n|\nOutput" in chunk.text and chunk.text.splitlines().count("|") == 2


@pytest.mark.parametrize(("font", "labels"), [
    ("cour", ["branch alpha", "branch beta", "branch gamma"]),
])
def test_margin_positioned_diagram_wall_keeps_its_bars(tmp_path, font, labels):
    def draw(page):
        for y, label in zip((90, 106, 122), labels, strict=True):
            page.insert_text((40, y), "|", fontsize=12, fontname=font)
            page.insert_text((80, y), label, fontsize=12, fontname=font)

    ((plain, extracted),) = _plain_vs_extracted(_one_page_pdf(tmp_path / "margin-wall.pdf", draw))
    assert extracted == plain and extracted.splitlines().count("|") == 3


def test_table_associations_round_trip_through_stored_and_queried_payload(tmp_path):
    from contextlib import closing

    from qdrant_client import QdrantClient, models

    from rosetta.config import Settings
    from rosetta.ingest.qdrant_io import collection_vector_configs, upsert_chunks

    path = _table_pdf(tmp_path / "original-table.pdf")
    chunks = _pipeline_chunks(path)
    settings = Settings(qdrant_collection="fidelity", dense_dim=2, _env_file=None)
    with closing(QdrantClient(":memory:")) as client:
        client.create_collection("fidelity", vectors_config={"dense": models.VectorParams(size=2, distance=models.Distance.COSINE)},
                                 sparse_vectors_config=collection_vector_configs(2)[1])
        upsert_chunks(client, settings, parse_pdf(path), chunks,
                      [([1.0, 0.0], ([1], [1.0])) for _ in chunks])
        stored = client.retrieve("fidelity", ids=[chunks[0].chunk_id], with_payload=True)[0]
        hit = client.query_points("fidelity", using="dense", query=[1.0, 0.0], with_payload=True).points[0]
        assert stored.id == hit.id == chunks[0].chunk_id
        assert stored.payload == hit.payload
        lines = hit.payload["text"].splitlines()
        assert "Parameter  Default  Meaning" in lines
        for name, default, meaning in _TABLE_ROWS:
            assert f"{name}  {default}  {meaning}" in lines
        assert hit.payload["page_start"] == hit.payload["page_end"] == 0


# --- Same-page bookmarks: when page text shows their title lines in outline order, each
# same-page bookmark gets its own character range; otherwise the page stays whole.


def _parsed_doc(toc, page_count, name="widget-messages"):
    from rosetta.ingest.ibm_pdf import ParsedDoc

    return ParsedDoc(
        path=__import__("pathlib").Path(f"{name}.pdf"),
        sha256="7" * 64,
        doc_id=name,
        title="Widget Messages",
        product="Widget",
        version="1.0",
        vendor="Example",
        toc=toc,
        page_count=page_count,
    )


_MSG_PAGE = (
    "WID101E\nWIDGET TABLE FULL\nExplanation: The widget table has no free slot.\n"
    "See message WID103E for the related limit.\n"
    "WID102E\nWIDGET NAME INVALID\nExplanation: The name has a character outside A-Z.\n"
    "WID103E\nWIDGET LIMIT REACHED\nExplanation: The configured widget limit was reached.\n"
)


def test_same_page_bookmarks_each_get_their_own_section():
    toc = [
        [1, "Widget messages", 1],
        [2, "WID100E to WID199E", 2],
        [3, "WID101E", 2],
        [3, "WID102E", 2],
        [3, "WID103E", 2],
        [3, "WID104E", 3],
    ]
    pages = ["Overview of widget messages.", "WID100E to WID199E\n" + _MSG_PAGE, "WID104E\nWIDGET OFFLINE\n"]
    sections = outline_sections(_parsed_doc(toc, 3), pages)
    prefix = "Widget messages > WID100E to WID199E > "
    assert [(s.heading_path, s.page_start, s.page_end) for s in sections] == [
        ("Widget messages", 0, 1),
        # The range header shares the page with its first child: it folds into WID101E.
        (prefix + "WID101E", 1, 2),
        (prefix + "WID102E", 1, 2),
        (prefix + "WID103E", 1, 2),
        (prefix + "WID104E", 2, 3),
    ]
    # The shared page is cut exactly once per bookmark: no byte lost or repeated.
    shared = [s for s in sections if s.page_start == 1]
    assert "".join(pages[1][s.start_char : s.end_char] for s in shared) == pages[1]

    chunks = make_chunks(_parsed_doc(toc, 3), pages, ["1", "2", "3"])
    by_leaf = {c.heading_path.rsplit(" > ", 1)[-1]: c for c in chunks}
    for msg in ("WID101E", "WID102E", "WID103E"):
        chunk = by_leaf[msg]
        assert chunk.text.splitlines()[0 if msg != "WID101E" else 1] == msg
        assert chunk.page_label == "2"
    # A cross-reference is not a definition and does not move the cut.
    assert "WID102E" not in by_leaf["WID101E"].text
    assert "See message WID103E" in by_leaf["WID101E"].text
    assert by_leaf["WID103E"].text.startswith("WID103E\nWIDGET LIMIT REACHED")
    assert len({c.chunk_id for c in chunks}) == len(chunks)
    assert [c.chunk_id for c in chunks] == [c.chunk_id for c in make_chunks(_parsed_doc(toc, 3), pages, ["1", "2", "3"])]


@pytest.mark.parametrize(
    "page, why",
    [
        ("WID101E\nA.\nWID103E\nC.\n", "a later bookmark's title line is missing"),
        ("WID101E\nA.\nWID103E\nC.\nWID102E\nB.\n", "title lines out of outline order"),
    ],
)
def test_same_page_bookmarks_fall_back_to_the_whole_page(page, why):
    toc = [[1, "WID101E", 1], [1, "WID102E", 1], [1, "WID103E", 1]]
    sections = outline_sections(_parsed_doc(toc, 1), [page])
    assert [(s.heading_path, s.start_char, s.end_char) for s in sections] == [("WID103E", 0, None)], why


_TAIL = "Operator response: vary the spare widget online, then reply U."
_WRAPPED = "Starting widgets again after a stop"


@pytest.mark.parametrize(
    "toc, page, expected",
    [
        # One bookmark, or several, start on the page.
        ([[1, "WID200E", 2]], f"{_TAIL}\nWID200E\nB.\n", [("WID100E", _TAIL), ("WID200E", "WID200E\nB.")]),
        (
            [[1, "WID200E", 2], [1, "WID201E", 2]],
            f"{_TAIL}\nWID200E\nB.\nWID201E\nC.\n",
            [("WID100E", _TAIL), ("WID200E", "WID200E\nB."), ("WID201E", "WID201E\nC.")],
        ),
        # A parent's title and its intro still stay with the first child.
        (
            [[1, "Part 2", 2], [2, "WID200E", 2]],
            f"{_TAIL}\nPart 2\nIntro.\nWID200E\nB.\n",
            [("WID100E", _TAIL), ("Part 2 > WID200E", "Part 2\nIntro.\nWID200E\nB.")],
        ),
        # An identifier's line may go on after it; a line of text that opens with a title is no title.
        ([[1, "WID200E", 2]], f"{_TAIL}\nWID200E WIDGET OFF\nB.\n", [("WID100E", _TAIL), ("WID200E", "WID200E WIDGET OFF\nB.")]),
        ([[1, "Trace", 2]], f"{_TAIL}\ntrace entries help.\nB.\n", [("Trace", f"{_TAIL}\ntrace entries help.\nB.")]),
        # Lines above read as the title too, which the page's foot may repeat whole: no place is sure.
        (
            [[1, _WRAPPED, 2]],
            f"{_TAIL}\nStarting widgets again\nafter a stop\nB.\n{_WRAPPED}\n",
            [(_WRAPPED, f"{_TAIL}\nStarting widgets again\nafter a stop\nB.\n{_WRAPPED}")],
        ),
        # A title the page does not print: where the section before it ends is not known.
        ([[1, "WID200E", 2]], f"{_TAIL}\nWIDGET LIST\nB.\n", [("WID200E", f"{_TAIL}\nWIDGET LIST\nB.")]),
        # A title skipped by name ends the section before it too: what it heads is not that section's.
        (
            [[1, "Notices", 2], [1, "WID200E", 2]],
            f"{_TAIL}\nNotices\nLegal.\nWID200E\nB.\n",
            [("WID100E", _TAIL), ("WID200E", "Notices\nLegal.\nWID200E\nB.")],
        ),
        # The same heading again: one chunk key, so the page is not shared between the two.
        ([[1, "WID100E", 2]], f"{_TAIL}\nWID100E\nB.\n", [("WID100E", f"{_TAIL}\nWID100E\nB.")]),
    ],
    ids=["one bookmark", "two bookmarks", "parent and child", "identifier line", "running text", "title at the foot",
         "title not printed", "skipped title", "same heading"],
)
def test_text_above_a_title_stays_with_the_section_before_it(toc, page, expected):
    pages = ["WID100E\nWIDGET FULL\nExplanation: Full.", page]
    chunks = make_chunks(_parsed_doc([[1, "WID100E", 1], *toc], 2), pages, ["1", "2"])
    on_page = [(c.heading_path, c.text.removeprefix(pages[0]).strip()) for c in chunks if c.page_end == 1]
    assert on_page == expected
    assert len({c.chunk_id for c in chunks}) == len(chunks)
    assert [c.page_label for c in chunks if _TAIL in c.text] == ["1–2" if expected[0][0] == "WID100E" and len(expected) > 1 else "2"]


# The printed lines of a book's index: words, then the pages they are on.
_INDEX_A_B = "A\nalloc\n7\nauthority\nSee access\nB\nbind\n9, 12\nblock, 14"
_INDEX_C = "cancel\n3\ncopy\nof a widget\n8, 11"
_LETTERS = [[2, "A", 2], [2, "B", 2], [2, "C", 3]]
_INDEX_1 = f"{_INDEX_A_B}\nC\n{_INDEX_C}"
_LETTERS_1 = [[3, t, 1] for t in "ABC"]
_LETTERS_2 = [[2, t, 2] for t in "ABC"]


@pytest.mark.parametrize(
    "outline, index_page, last_page, stored, left_out",
    [
        ([[1, "Index", 2], *_LETTERS], f"{_TAIL}\nIndex\n{_INDEX_A_B}", f"C\n{_INDEX_C}", [], (2, 3)),
        # Another heading inside the index, or a table's column head on the page where it starts.
        ([[1, "Index", 2], *_LETTERS], f"{_TAIL}\nIndex\nValue\n1\nFree\nIndex\n{_INDEX_A_B}", f"C\n{_INDEX_C}", ["Free"], (2, 3)),
        ([[1, "Index", 2], *_LETTERS], f"{_TAIL}\nIndex\nValue\n1\nFree\nI N D E X\n{_INDEX_A_B}", f"C\n{_INDEX_C}", ["Free", "alloc"], (3,)),
        # Text under a skipped title above it.
        ([[1, "Notices", 2], [1, "Index", 2], *_LETTERS], f"{_TAIL}\nNotices\nLegal.\nIndex\n{_INDEX_A_B}", f"C\n{_INDEX_C}", ["Legal."], (2, 3)),
        # What follows it without a heading of its own, on the index's last page and on the next.
        ([[1, "Index", 2], *_LETTERS], f"{_TAIL}\nIndex\n{_INDEX_A_B}", f"C\n{_INDEX_C}\nWidget help\nCall the desk.\nExtension 12", ["Widget help", "Extension 12"], (2, 3)),
        ([[1, "Index", 2], *_LETTERS_2], f"{_TAIL}\nIndex\n{_INDEX_A_B}\nC\n{_INDEX_C}", "Widget codes\n1\nFull\n2\nFree", ["Widget codes", "Free"], (2,)),
        # Two indexes start on one page, and only one title is certain.
        ([[1, "Index", 2], *_LETTERS_2, [1, "Index", 2], *_LETTERS], f"{_TAIL}\nIndex\n{_INDEX_1}\nWidget help\nCall the desk.\nI N D E X\n{_INDEX_A_B}", f"C\n{_INDEX_C}", ["Widget help"], None),
        # Letter headings over text that is no list of pages: an entry of a reference manual.
        ([[1, "INDEX", 2], *_LETTERS], f"{_TAIL}\nINDEX\nFinds a widget.\nA\nThe name.\nB\nThe place.", "C\nThe count.", ["Finds a widget.", "The name.", "The count."], ()),
        ([[1, "INDEX", 2], [2, "A", 2]], f"{_TAIL}\nINDEX\nA\nOffset\n4\nLength\n8", "Offset\n12", ["Length"], ()),
        # A child that is no letter heading.
        ([[1, "Index", 2], [2, "Building it", 3]], f"{_TAIL}\nIndex\n{_INDEX_A_B}", f"Building it\n{_INDEX_C}", ["alloc", "cancel"], ()),
    ],
    ids=["index", "column head", "title not printed", "skipped title above", "text on its last page", "text after it",
         "two on one page", "entry named index", "one letter below", "topic below"],
)
def test_only_the_printed_index_of_a_book_is_not_stored(outline, index_page, last_page, stored, left_out):
    toc = [[1, "Chapter 1", 1], *outline, [1, "Glossary", 4]]
    pages = ["Chapter 1\nText.", index_page, last_page, "Glossary\nTerms."]
    parsed = _parsed_doc(toc, 4)
    chunks = make_chunks(parsed, pages, None)
    text = {c.heading_path: c.text for c in chunks}
    assert _TAIL in text["Chapter 1"] and text["Glossary"] == "Glossary\nTerms."
    lines = [line for t in text.values() for line in t.splitlines()]
    for probe in ("Free", "Legal.", "Widget help", "Extension 12", "Widget codes", "Finds a widget.", "The name.", "The count.", "Length", "alloc", "cancel"):
        if probe in index_page + last_page and left_out is not None:
            assert lines.count(probe) == (probe in stored), probe
    assert set(stored) <= set(lines)
    assert left_out is None or index_pages_left_out(parsed, pages) == left_out
    assert len({c.chunk_id for c in chunks}) == len(chunks)


@pytest.mark.parametrize("kind", ["markdown", "plain_text"])
def test_no_part_of_a_text_document_is_taken_for_an_index(kind):
    parsed = replace(_parsed_doc([[1, "Chapter 1", 1], [1, "Index", 2], *_LETTERS], 3), text_kind=kind)
    pages = ["Chapter 1\nText.", f"Index\n{_INDEX_A_B}", f"C\n{_INDEX_C}"]
    text = "\n".join(c.text for c in make_chunks(parsed, pages, None))
    assert "alloc" in text and "cancel" in text and index_pages_left_out(parsed, pages) == ()


@pytest.mark.parametrize(
    "toc, page",
    [
        # The index below a parent with a text of its own, and beside a title whose line is all its text.
        ([[1, "Appendix", 1], [2, "Index", 1], *_LETTERS_1], f"Appendix\nIntro.\nIndex\n{_INDEX_1}"),
        ([[1, "WID100E", 1], [1, "Index", 1], *_LETTERS_1], f"WID100E Intro.\nIndex\n{_INDEX_1}"),
        # A second index in the book.
        ([[1, "Terms", 1], [1, "Index", 1], *_LETTERS_1, [1, "Index", 2], *[[2, t, 2] for t in "ABC"]], f"Terms\nIntro.\nIndex\n{_INDEX_1}"),
        # Printed in another order than the outline's, and with no section before it.
        ([[1, "Terms", 1], [1, "Index", 1], *_LETTERS_1], f"Index\n{_INDEX_1}\nTerms\nIntro."),
        ([[1, "Index", 1], *_LETTERS_1, [1, "Terms", 2]], f"Intro.\nIndex\n{_INDEX_1}"),
        # Under a recurring title that opens no piece elsewhere.
        (
            [[1, "Index", 1], *_LETTERS_1, [1, "Notes", 1], [1, "Codes", 1], [2, "Notes", 2]],
            f"Index\n{_INDEX_1}\nNotes\nIntro.\nCodes\n7 Full.",
        ),
    ],
    ids=["below a parent", "title line only", "two indexes", "other order", "first page", "recurring title"],
)
def test_text_beside_a_books_index_is_stored(toc, page):
    chunks = make_chunks(_parsed_doc(toc, 2), [page, f"Terms\nIndex\n{_INDEX_1}"], None)
    assert "Intro." in "\n".join(c.text for c in chunks)
    assert len({c.chunk_id for c in chunks}) == len(chunks)


def test_a_title_repeated_whole_at_the_foot_cuts_no_page():
    # The title is printed over two short lines, and the page's foot prints it in one.
    title = "Chapter 2. Stopping widgets"
    page = f"Chapter 2.\nStopping widgets\nStop them all.\n{title}\n"
    chunks = make_chunks(_parsed_doc([[1, "Chapter 1", 1], [1, title, 2]], 2), ["Chapter 1\nText.", page], None)
    assert [c.heading_path for c in chunks if "Stop them all." in c.text] == [title]
    # After an index, the text above that foot is not the index's either.
    toc = [[1, "Index", 1], *_LETTERS_1, [1, title, 2]]
    chunks = make_chunks(_parsed_doc(toc, 2), [f"Index\n{_INDEX_1}", page], None)
    assert [c.heading_path for c in chunks if "Stop them all." in c.text] == [title]


def test_a_bookmark_title_wrapped_over_lines_still_cuts_its_page():
    long = "Restarting the widget server after a planned stop"
    toc = [[1, "WID101E", 1], [1, long, 1], [1, "WID103E", 1]]
    page = (
        "WID101E\nA.\nRestarting the widget\nis safe.\nRestarting the widget\n \nserver after a planned stop\nB.\n"
        "WID103E\nC.\n"
    )
    sections = outline_sections(_parsed_doc(toc, 1), [page])
    assert [(s.heading_path, page[s.start_char : s.end_char]) for s in sections] == [
        ("WID101E", "WID101E\nA.\nRestarting the widget\nis safe.\n"),
        (long, "Restarting the widget\n \nserver after a planned stop\nB.\n"),
        ("WID103E", "WID103E\nC.\n"),
    ]
    # A wrapped title with no text of its own folds into the next bookmark, as a one-line title does.
    bare = outline_sections(_parsed_doc(toc, 1), [page.replace("B.\n", "")])
    assert [s.heading_path for s in bare] == ["WID101E", "WID103E"]


@pytest.mark.parametrize(
    "above, title, cut",
    [
        # A table's heading cells read as the title, which stands below on a line of its own.
        ("Return\ncode\n0\nGood.", "Return code", True),
        ("The name of a widget\nserver\nis free.", "The name of a widget server", True),
        # Only such cells, or two places that could be the wrapped title: the page stays whole.
        ("Return\ncode\n0\nGood.", "", False),
        ("The name of a widget\nserver\nis free.", "The name of a widget\nserver", False),
    ],
    ids=["cells above", "sentence above", "cells only", "two places"],
)
def test_lines_that_only_read_like_a_wrapped_title_cut_no_page(above, title, cut):
    name = " ".join((title or above).split()[:6 if len(above) > 30 else 2])
    page = f"WID101E\nA.\n{above}\n{title}\nB.\n"
    sections = outline_sections(_parsed_doc([[1, "WID101E", 1], [1, name, 1]], 1), [page])
    assert [s.heading_path for s in sections] == (["WID101E", name] if cut else [name])
    if cut:
        assert page[sections[1].start_char : sections[1].end_char] == f"{title}\nB.\n"


def test_same_page_split_needs_page_text_and_distinct_headings():
    toc = [[1, "WID101E", 1], [1, "WID102E", 1]]
    page = "WID101E\nA.\nWID102E\nB.\n"
    # Callers without page text keep the page-granular behavior.
    assert [s.heading_path for s in outline_sections(_parsed_doc(toc, 1))] == ["WID102E"]
    # Two identical headings on one page would mint one chunk key twice.
    dup = [[1, "Notes", 1], [1, "Notes", 1]]
    assert [s.heading_path for s in outline_sections(_parsed_doc(dup, 1), ["Notes\nA.\nNotes\nB.\n"])] == ["Notes"]
    # A piece holding only its own title line folds into the next bookmark.
    bare = outline_sections(_parsed_doc(toc, 1), ["WID101E\nWID102E\nB.\n"])
    assert [(s.heading_path, s.start_char) for s in bare] == [("WID102E", 0)]
    split = outline_sections(_parsed_doc(toc, 1), [page])
    assert [(s.heading_path, page[s.start_char : s.end_char]) for s in split] == [
        ("WID101E", "WID101E\nA.\n"),
        ("WID102E", "WID102E\nB.\n"),
    ]


def test_same_page_message_bookmarks_end_to_end(tmp_path):
    import pymupdf

    from rosetta.ingest.ibm_pdf import _extract_page_texts

    path = tmp_path / "widget-messages.pdf"
    doc = pymupdf.open()
    bodies = [
        ["Widget messages", "This part lists the widget messages."],
        ["WID101E", "WIDGET TABLE FULL", "Explanation: The widget table has no free slot.",
         "WID102E", "WIDGET NAME INVALID", "Explanation: The name has a character outside A-Z.",
         "WID103E", "WIDGET LIMIT REACHED", "Explanation: The configured widget limit was reached."],
        ["WID104E", "WIDGET OFFLINE", "Explanation: The widget server stopped responding."],
    ]
    for lines in bodies:
        page = doc.new_page()
        for i, line in enumerate(lines):
            page.insert_text((72, 90 + 18 * i), line, fontsize=11)
    doc.set_toc([[1, "Widget messages", 1], [2, "WID101E", 2], [2, "WID102E", 2], [2, "WID103E", 2], [2, "WID104E", 3]])
    doc.save(path)
    doc.close()

    parsed = parse_pdf(path)
    doc = pymupdf.open(path)
    try:
        texts, labels = _extract_page_texts(doc)
    finally:
        doc.close()
    chunks = make_chunks(parsed, strip_chrome(texts), labels)
    cited = {c.heading_path: c for c in chunks}
    for msg in ("WID101E", "WID102E", "WID103E", "WID104E"):
        chunk = cited[f"Widget messages > {msg}"]
        assert chunk.chunk_type == "message"
        assert chunk.text.startswith(msg)
        assert [m for m in chunk.message_ids if m.startswith("WID")] == [msg]
    assert sum(c.text.count("Explanation:") for c in chunks) == 4


def test_recurring_subsection_titles_do_not_open_pieces():
    """Titles repeated under every entry stay with it, avoiding tiny context-free duplicates."""
    toc = [
        [1, "Macros", 1],
        [2, "WIDGETA", 2], [3, "Restrictions", 2], [3, "Performance implications", 2],
        [2, "WIDGETB", 2], [3, "Restrictions", 2], [3, "Performance implications", 2],
        [2, "WIDGETC", 3],
    ]
    page = (
        "WIDGETA\nAllocates a widget.\nRestrictions\nNone.\nPerformance implications\nNone.\n"
        "WIDGETB\nFrees a widget.\nRestrictions\nNone.\nPerformance implications\nNone.\n"
    )
    pages = ["Macro overview.", page, "WIDGETC\nResets a widget.\n"]
    sections = outline_sections(_parsed_doc(toc, 3), pages)
    shared = [s for s in sections if s.page_start == 1]
    assert [s.heading_path for s in shared] == ["Macros > WIDGETA", "Macros > WIDGETB"]
    assert [page[s.start_char : s.end_char] for s in shared] == [
        "WIDGETA\nAllocates a widget.\nRestrictions\nNone.\nPerformance implications\nNone.\n",
        "WIDGETB\nFrees a widget.\nRestrictions\nNone.\nPerformance implications\nNone.\n",
    ]
    chunks = make_chunks(_parsed_doc(toc, 3), pages, ["1", "2", "3"])
    assert len({c.text for c in chunks}) == len(chunks)


def test_same_page_bookmarks_keep_outline_order_for_heading_paths():
    toc = [
        [1, "DD statement", 1],
        [2, "DEST parameter", 2],
        [3, "Example of the DEST parameter", 2],
        [2, "DISP parameter", 2],
        [2, "DLM parameter", 3],
    ]
    page = (
        "DEST parameter\nRoutes output.\nExample of the DEST parameter\nDEST=NODE1\n"
        "DISP parameter\nSets disposition.\n"
    )
    pages = ["DD statement overview.", page, "DLM parameter\nDelimiter.\n"]
    sections = outline_sections(_parsed_doc(toc, 3), pages)
    shared = [s for s in sections if s.page_start == 1]
    assert [s.heading_path for s in shared] == [
        "DD statement > DEST parameter > Example of the DEST parameter",
        "DD statement > DISP parameter",
    ]
    assert page[shared[1].start_char : shared[1].end_char].startswith("DISP parameter")
    # No page text: page-granular, still the last page-mate's real path.
    assert [s.heading_path for s in outline_sections(_parsed_doc(toc, 3)) if s.page_start == 1] == [
        "DD statement > DISP parameter"
    ]


# --- The entry a chunk's text continues -------------------------------------------------------
_ENTRY_TEXT = "\n".join(f"The invented widget checks step {i} of the start and records what it found." for i in range(70))
_ENTRY_ACTION = "Operator response: vary the spare widget online, then reply U."
# Told from an entry by the words around them.
_ENTRY_CITATIONS = (
    f"The console also shows\nWID300I when it ends.\nSystem action: {_ENTRY_TEXT}\n"
    f"The console shows message\nWID301I again.\n{_ENTRY_TEXT}"
)
_OTHER_SUBJECT = "Call the team that owns the spare widget."
_NEXT_ENTRIES = (
    f"WID200I WIDGET READY\nExplanation: {_ENTRY_TEXT}\nUser response: none for the ready widget.\n"
    "WID201I WIDGET GONE\nExplanation: Gone."
)


def _ids_beside(toc, pages, text: str) -> list[list[str]]:
    """The message ids of every chunk whose text holds `text`, through make_chunks."""
    found = [c.message_ids for c in make_chunks(_parsed_doc(toc, len(pages)), pages) if text in c.text]
    assert found
    return found


@pytest.mark.parametrize(
    "toc, pages",
    [
        # One heading over a range of entries: only the text tells them apart.
        (
            [[1, "Widget messages (WID100I - WID300I)", 1]],
            [f"Widget messages (WID100I - WID300I)\nWID100I WIDGET FULL\nExplanation: {_ENTRY_TEXT}", f"{_ENTRY_ACTION}\n{_NEXT_ENTRIES}"],
        ),
        # The entry runs over the page where the next heading starts.
        (
            [[1, "Widget messages, part 1", 1], [1, "Widget messages, part 2", 2]],
            [
                f"Widget messages, part 1\nWID99I WIDGET SLOW\nExplanation: Slow.\nWID100I WIDGET FULL\nExplanation: {_ENTRY_TEXT}",
                f"{_ENTRY_ACTION}\nWidget messages, part 2\n{_NEXT_ENTRIES}",
            ],
        ),
        # A cross-reference that wraps to a line start is not the next entry.
        (
            [[1, "Widget messages", 1]],
            [
                f"Widget messages\nWID100I WIDGET FULL\nExplanation: {_ENTRY_TEXT}\n{_ENTRY_CITATIONS}",
                f"{_ENTRY_ACTION}\n{_NEXT_ENTRIES}",
            ],
        ),
        # Reason codes explained inside the entry are not the next entry.
        (
            [[1, "Widget messages", 1]],
            [
                f"Widget messages\nWID100I WIDGET FULL\nExplanation: {_ENTRY_TEXT}\n102\nExplanation: Full.\n12\nExplanation: {_ENTRY_TEXT}",
                f"{_ENTRY_ACTION}\n{_NEXT_ENTRIES}",
            ],
        ),
    ],
    ids=["range heading", "next heading's page", "cross-reference", "reason code"],
)
def test_the_part_that_says_what_to_do_carries_its_own_message_id(toc, pages):
    assert all("WID100I" in ids for ids in _ids_beside(toc, pages, _ENTRY_ACTION))
    beside_next = _ids_beside(toc, pages, "none for the ready widget")
    assert all("WID200I" in ids and "WID100I" not in ids for ids in beside_next)


def test_an_entry_printed_with_a_dollar_and_no_severity_runs_on_too():
    pages = [f"Widget messages\n$HASP100 WIDGET FULL\nExplanation: {_ENTRY_TEXT}",
             f"{_ENTRY_ACTION}\n{re.sub(r'WID(\d+)I', r'$HASP\1', _NEXT_ENTRIES)}"]
    toc = [[1, "Widget messages", 1]]
    assert all("HASP100" in ids for ids in _ids_beside(toc, pages, _ENTRY_ACTION))
    beside_next = _ids_beside(toc, pages, "none for the ready widget")
    assert all("HASP200" in ids and "HASP100" not in ids for ids in beside_next)


@pytest.mark.parametrize(
    "between, last",
    [
        # Another entry, whose own first line is of a family the patterns do not read.
        (f"WIDGET7 UNREAD\nExplanation: {_ENTRY_TEXT}", _ENTRY_ACTION),
        # Another identifier at a line start, with no label after it: it may open an entry.
        (f"WID300I WIDGET GONE\n{_ENTRY_TEXT}", _ENTRY_ACTION),
        (f"0985\nExplanation: {_ENTRY_TEXT}", _ENTRY_ACTION),
        # The same after a message this entry refers to by the title of another book.
        (f"Related information:\nWID300I (Messages and Codes)\n0986\nExplanation: {_ENTRY_TEXT}", _ENTRY_ACTION),
        (f"Related information:\nWID300I\n0986\nExplanation: {_ENTRY_TEXT}", _ENTRY_ACTION),
        # The next heading is on the page, but no line of the page prints its title.
        (_ENTRY_TEXT, f"WIDGET CODE LIST\n{_ENTRY_ACTION}"),
        # The last entry's text ends somewhere before the document does.
        ("", _OTHER_SUBJECT),
        # Another subject between two entries, under a heading the outline does not name.
        ("Month end jobs", f"{_OTHER_SUBJECT}\n{_ENTRY_TEXT}\nWID300I WIDGET GONE\nExplanation: Gone."),
        # Another entry, told by its identifier or by labels that are not this book's.
        (f"WID300I WIDGET GONE\nOperator response: {_ENTRY_TEXT}", _OTHER_SUBJECT),
        (f"0125E WIDGET GONE\nOperator response: {_ENTRY_TEXT}", _OTHER_SUBJECT),
        (f"WIDGET GONE\nMeaning: {_ENTRY_TEXT}", _ENTRY_ACTION),
        (f"הודעה WID300I ההתקן מלא\nפעולה: {_ENTRY_TEXT}", _ENTRY_ACTION),
        # One entry does not say what the operator does twice.
        (f"Operator response: None.\nWIDGET GONE\nOperator response: {_ENTRY_TEXT}", _OTHER_SUBJECT),
    ],
    ids=[
        "unread family", "unlabelled identifier", "numbered entry", "related reading", "related entry", "unplaced heading", "document's end",
        "unnamed heading", "later label only", "number and letter", "another book's label", "hebrew label", "label again",
    ],
)
def test_text_that_may_belong_to_another_entry_carries_no_message_id(between, last):
    toc = [[1, "Widget messages", 1]] + ([[1, "Widget codes", 2]] if "CODE LIST" in last else [])
    first = f"Widget messages\nWID100I WIDGET FULL\nExplanation: Full.\nUser response: None.\nWID200I WIDGET READY\nExplanation: {_ENTRY_TEXT}"
    assert all(ids == [] for ids in _ids_beside(toc, [f"{first}\n{between}", last], "spare widget"))


def test_an_entry_below_a_books_index_ends_at_the_next_heading():
    toc = [[1, "Index", 1], *[[2, letter, 1] for letter in "UVW"], [1, "WID100I", 2], [1, "Widget jobs", 2]]
    index = "\n".join(f"widget {n}, {n}" for n in range(40))
    entry = f"WID100I WIDGET FULL\nExplanation: {_ENTRY_TEXT}"
    pages = [f"Index\nU\n{index}", f"{index}\n{entry}\nWidget jobs\n{_OTHER_SUBJECT}\n{_ENTRY_ACTION}\n{_ENTRY_TEXT}"]
    assert all(ids == [] for ids in _ids_beside(toc, pages, _OTHER_SUBJECT))


@pytest.mark.parametrize(
    "before, last",
    [
        ("", _ENTRY_ACTION),
        # Several, each explained, but none says what to do: the examples of a command.
        ("WID100I WIDGET FULL\nExplanation: Full.\n", "Example 3: display the spare widget again."),
    ],
    ids=["one", "explained only"],
)
def test_an_example_message_under_a_heading_runs_no_further_than_its_own_text(before, last):
    pages = [f"Widget display\n{before}WID200I WIDGET READY\nExplanation: {_ENTRY_TEXT}", last]
    assert all(ids == [] for ids in _ids_beside([[1, "Widget display", 1]], pages, last))


# --- Identifiers of a chunk's own heading leaf ------------------------------------------------
@pytest.fixture(scope="module")
def generated(tmp_path_factory):
    from tests.helpers_generated_documents import generated_documents

    return generated_documents(tmp_path_factory.mktemp("generated"))


def _lists_as_before(chunk):
    """How the two lists were set before the heading leaf counted: from the chunk's text alone."""
    from dataclasses import replace

    from rosetta.regexes import find_members, find_message_ids

    return replace(chunk, message_ids=find_message_ids(chunk.text), members=find_members(chunk.text))


def _payloads(generated, as_before: bool = False) -> list[dict]:
    from rosetta.ingest.payload import point_payload

    return [point_payload(parsed, _lists_as_before(c) if as_before else c, "v")
            for parsed, chunks in generated.values() for c in chunks]


def _scrolled(payloads: list[dict], flt) -> list[tuple[str, str, int]]:
    """(doc_id, heading_path, ordinal) of the stored chunks a filter admits, in local-mode Qdrant."""
    from qdrant_client import QdrantClient, models

    client = QdrantClient(":memory:")
    client.create_collection(
        "c", vectors_config={"dense": models.VectorParams(size=2, distance=models.Distance.COSINE)}
    )
    client.upsert("c", [models.PointStruct(id=i, vector={"dense": [1.0, 0.0]}, payload={**p, "n": i})
                        for i, p in enumerate(payloads)])
    points, _ = client.scroll("c", scroll_filter=flt, limit=1000)
    return sorted((p.payload["doc_id"], p.payload["heading_path"], p.payload["n"]) for p in points)


def test_a_chunk_also_carries_the_one_identifier_its_own_outline_leaf_names(generated):
    """Old against new through the real parse and chunk step: every stored field but the two
    lists is the same, nothing is lost, and the gains are exactly the single identifier of an
    outline leaf that the chunk's text does not repeat. No gain under a leaf naming two or more,
    a cut leaf, a parent heading, a page's lead line or the document title."""
    from rosetta.ingest.payload import point_payload

    gained = {}
    for kind, (parsed, chunks) in generated.items():
        for chunk in chunks:
            before = _lists_as_before(chunk)
            new, old = point_payload(parsed, chunk, "v"), point_payload(parsed, before, "v")
            assert {key for key in new if new[key] != old[key]} <= {"message_ids", "members"}
            assert set(old["message_ids"]) <= set(new["message_ids"])
            assert set(old["members"]) <= set(new["members"])
            added = sorted({*new["message_ids"], *new["members"]} - {*old["message_ids"], *old["members"]})
            if added:
                gained[(kind, chunk.heading_path, chunk.ordinal)] = added
    assert gained == {
        ("library", "COMMND00", 0): ["COMMND00"],
        ("library", "IEASYS00", 0): ["IEASYS00"],
        ("library", "PROG00", 0): ["PROG00"],
        ("manual", "Messages > ZZA500I", 1): ["ZZA500I"],
        ("manual", "Messages > ZZA500I", 2): ["ZZA500I"],
        ("manual", "Messages > ZZA501E", 1): ["ZZA501E"],
        ("manual", "Messages > ZZA501E", 2): ["ZZA501E"],
        **{("ranges", "Other messages > XYZ700I", n): ["XYZ700I"] for n in range(1, 6)},
        ("markdown", "עדכון IEASYS02", 1): ["IEASYS02"],
        # A text document's file-name title heads every chunk without an outline leaf.
        **{("member", "SITE-PARMLIB-IEASYS03", c.ordinal): ["IEASYS03"] for c in generated["member"][1]},
    }
    assert len(generated["member"][1]) > 1


def test_no_chunk_stores_an_identifier_that_is_not_its_own_entry_and_not_in_its_text(generated):
    """Range, pair and cross-reference bookmarks, a bookmark cut at the title bound, and the lead
    lines of a PDF without an outline (one cut at 100 characters across an id) add nothing: each
    such chunk stores exactly the identifiers its text names."""
    from rosetta.regexes import find_members, find_message_ids
    from tests.helpers_generated_documents import (
        CUT_LEAF,
        MULTI_LEAVES,
        RANGE_CHAPTER,
        SINGLE_ENTRY,
    )

    ranges, ranges_chunks = generated["ranges"]
    for kind in ("ranges", "no_outline"):
        _, chunks = generated[kind]
        for chunk in chunks:
            own = {"XYZ700I"} if chunk.heading_path.endswith(SINGLE_ENTRY) else set()
            assert set(chunk.message_ids) == set(find_message_ids(chunk.text)) | own, chunk.heading_path
            assert set(chunk.members) == set(find_members(chunk.text)), chunk.heading_path
    leaves = {RANGE_CHAPTER, *(f"Other messages > {leaf}" for leaf in MULTI_LEAVES)}
    assert {c.heading_path for c in ranges_chunks} >= leaves
    # The cut lead line's tail of IGD17040I is stored nowhere; a range's end id only where written.
    stored = [(c, i) for _, chunks in generated.values() for c in chunks for i in (*c.message_ids, *c.members)]
    assert not [c for c, i in stored if i == "IGD17"]
    assert ranges.toc_cut == {[title for _, title, _ in ranges.toc].index(CUT_LEAF[:200].rsplit(" ", 1)[0])}
    assert all(i in c.text for c, i in stored if i in ("XYZ699I", "XYZ899I", "XYZ519I", "XYZ521I", "XYZ539I"))


def test_every_stored_identifier_is_in_the_text_or_names_the_chunks_own_entry(generated):
    """Over every generated document: what a chunk stores beyond its text is the one identifier
    of its own outline leaf, or, with no leaf, of a text document's file name, as written by the
    generator."""
    from rosetta.regexes import find_members, find_message_ids
    from tests.helpers_generated_documents import HEBREW_HEADED, LIBRARY_MEMBERS, SINGLE_ENTRY

    own_entry = {**{name: name for name in LIBRARY_MEMBERS}, "Messages > ZZA500I": "ZZA500I",
                 "Messages > ZZA501E": "ZZA501E", f"Other messages > {SINGLE_ENTRY}": SINGLE_ENTRY,
                 f"עדכון {HEBREW_HEADED}": HEBREW_HEADED, "SITE-PARMLIB-IEASYS03": "IEASYS03"}
    for parsed, chunks in generated.values():
        for chunk in chunks:
            beyond = {*chunk.message_ids, *chunk.members} - {*find_message_ids(chunk.text), *find_members(chunk.text)}
            assert beyond <= {own_entry.get(chunk.heading_path)}, (parsed.doc_id, chunk.heading_path)


def test_a_text_file_name_adds_its_identifier_only_when_it_is_the_title_and_names_one(tmp_path):
    """A name holding two identifiers adds none; a Markdown title from its first heading is not
    the file name and adds none; a file-name title adds its one identifier."""
    from rosetta.ingest.text_doc import read_text_document
    from rosetta.regexes import find_members

    body = "\n\n".join(["The invented valve stays shut until the operator opens it."] * 90) + "\n"
    cases = {
        "SITE-IEASYS04-IEASYS05.txt": (body, []),
        "SITE-NOTE-20261209.md": ("# IEASYS06 settings\n\n" + body, []),
        "SITE-PARMLIB-IEASYS07.md": ("Text before any heading.\n\n" + body, ["IEASYS07"]),
    }
    for name, (source, expected) in cases.items():
        path = tmp_path / name
        path.write_text(source, encoding="utf-8")
        text = read_text_document(path)
        chunks = make_chunks(text.parsed, list(text.page_texts), None)
        assert len(chunks) > 1
        for chunk in chunks:
            assert set(chunk.members) == {*expected, *find_members(chunk.text)}, name
            assert chunk.message_ids == []
        assert not expected or any(expected[0] not in c.text for c in chunks)


def test_the_build_path_reads_a_pdf_outline_as_parse_pdf_does(generated):
    """Ingest's open-document parse carries the same outline and cut marks as parse_pdf, so a
    cut title adds no identifier on the path that stores chunks either."""
    import pymupdf

    from rosetta.ingest.ibm_pdf import parse_pdf
    from rosetta.ingest.run_ingest import _parse_open_pdf

    pdfs = [parsed.path for parsed, _ in generated.values() if parsed.path.suffix == ".pdf"]
    assert len(pdfs) == 4
    for path in pdfs:
        with pymupdf.open(path) as doc:
            built = _parse_open_pdf(doc, path)
        assert built == parse_pdf(path), path.name
    assert any(parse_pdf(path).toc_cut for path in pdfs)


def test_a_heading_cut_at_the_title_bound_adds_no_identifier(tmp_path):
    """The Markdown reader bounds a heading as the PDF reader bounds a bookmark, and says so."""
    from rosetta.ingest.text_doc import read_text_document

    long_heading = "XYZ540I " + "and the invented valve condition reported on the console " * 4 + "XYZ549I"
    path = tmp_path / "SITE-NOTE-20261209.md"
    body = "\n\n".join(["The invented valve stays shut until the operator opens it."] * 90)
    path.write_text(f"# Title\n\n## {long_heading}\n\n{body}\n\n## XYZ541I\n\n{body}\n", encoding="utf-8")
    text = read_text_document(path)
    assert text.parsed.toc_cut == {0} and len(text.parsed.toc[0][1]) <= 200
    chunks = make_chunks(text.parsed, list(text.page_texts), None)
    assert [c.message_ids for c in chunks if c.heading_path != "XYZ541I"][1:] == [[]] * (len(chunks) // 2 - 1)
    assert all(c.message_ids == ["XYZ541I"] for c in chunks if c.heading_path == "XYZ541I")


def test_a_member_is_found_by_its_own_name_through_the_identifier_filter(generated):
    """A manual chunk that names the member makes the filter non-empty, so the relaxed retry
    never runs: before, the member's own chunk was filtered out by its own name."""
    from rosetta.retrieve.filters import build_filter, parse_query, query_kind
    from tests.helpers_generated_documents import (
        HEBREW_STEM,
        LIBRARY_MEMBERS,
        LIBRARY_STEM,
        MANUAL_ID,
    )

    def returned(as_before: bool, name: str) -> list[tuple[str, str]]:
        identifiers = parse_query(name.lower())
        assert query_kind(identifiers) == "identifier"
        return [(d, h) for d, h, _ in _scrolled(_payloads(generated, as_before), build_filter(identifiers))]

    for name in LIBRARY_MEMBERS:
        own = (LIBRARY_STEM, name)
        assert own not in returned(True, name)
        assert own in returned(False, name)
    # The Hebrew procedure names IEASYS00 straight after a one-letter prefix (a Hebrew letter ends a word).
    procedure = (HEBREW_STEM, "הכנות")
    assert returned(True, "IEASYS00") == [procedure, (MANUAL_ID, "Parameters > Choosing a parameter list")]
    assert returned(False, "IEASYS00") == [
        procedure, (LIBRARY_STEM, "IEASYS00"), (MANUAL_ID, "Parameters > Choosing a parameter list")]
    # A plain-text member is found by its own file name: all of its chunks, none before.
    member = [("SITE-PARMLIB-IEASYS03", "SITE-PARMLIB-IEASYS03")] * len(generated["member"][1])
    assert returned(True, "IEASYS03") == []
    assert returned(False, "IEASYS03") == member


def test_the_readers_see_a_gained_identifier_only_on_its_own_entry(generated):
    """Each reader once: the prefetch filter, the relaxed retry and neighbour packing."""
    from rosetta.agent.answer_expand import _carries, named_identifiers
    from rosetta.retrieve.filters import build_fallback_filter, build_filter, parse_query
    from tests.helpers_generated_documents import (
        NO_OUTLINE_ID,
        RANGE_CHAPTER,
        RANGES_ID,
        SINGLE_ENTRY,
    )

    payloads = _payloads(generated)
    entry = f"Other messages > {SINGLE_ENTRY}"
    entry_chunks = [n for n, p in enumerate(payloads) if p["heading_path"] == entry]
    assert len(entry_chunks) == 6
    # Prefetch filter: the entry's id admits all of the entry's chunks and nothing else; a range's
    # end id admits only the chunk whose text names it, never the sections the range heads.
    assert [n for _, _, n in _scrolled(payloads, build_filter(parse_query("xyz700i")))] == entry_chunks
    admitted = _scrolled(payloads, build_filter(parse_query("XYZ699I")))
    assert [(d, h.split(" > ")[0]) for d, h, _ in admitted] == [(NO_OUTLINE_ID, "Invented messages without an outline")]
    assert "XYZ699I" in payloads[admitted[0][2]]["text"]
    # Relaxed retry: an id inside the range that no chunk stores keeps every chunk of the range
    # section whose text names no other id (an end id stored on them would exclude them all).
    relaxed = _scrolled(payloads, build_fallback_filter(parse_query("XYZ450I")))
    section = [n for n, p in enumerate(payloads) if p["doc_id"] == RANGES_ID and p["heading_path"] == RANGE_CHAPTER]
    kept = [n for _, _, n in relaxed if n in section]
    assert kept == [n for n in section if not payloads[n]["message_ids"]] and len(kept) == 6
    # Neighbour packing: a range entry's id qualifies only the chunk that names it; the single
    # entry's id qualifies every chunk of that entry.
    named = named_identifiers("What does XYZ400I mean?", None)
    assert [n for n in section if _carries(payloads[n], named)] == section[:1]
    named = named_identifiers("What does XYZ700I mean?", None)
    assert [n for n, p in enumerate(payloads) if _carries(p, named)] == entry_chunks
