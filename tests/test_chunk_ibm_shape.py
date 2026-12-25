"""Chunk contract tests: outline sections, chunk_id stability, classification."""

import random
import re
import unicodedata
import uuid
from contextlib import closing
from pathlib import Path

import pymupdf
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from rosetta.agent.answer import _select_range
from rosetta.agent.answer_expand import _carries, named_identifiers
from rosetta.ingest.chrome import strip_chrome
from rosetta.ingest.chunk import (
    _BLANK_SPLIT_RE,
    FALLBACK_MAX_PAGES,
    SECTION_MAX_CHARS,
    SPLIT_OVERLAP_CHARS,
    _build_blocks,
    _cap_input_bytes,
    _fresh_after_cap,
    _is_code_section,
    _mixed_jcl_items,
    _split_blocks,
    _split_jcl_statements,
    _split_rexx_statements,
    detect_code_region,
    detect_table_region,
    fallback_sections,
    index_pages_left_out,
    make_chunk_id,
    make_chunks,
    outline_sections,
    units_for_text,
)
from rosetta.ingest.classify import is_bar_row, is_heading_row
from rosetta.ingest.embed_text import build_embed_text
from rosetta.ingest.ibm_pdf import ParsedDoc, _extract_page_texts, extract_page_text, parse_pdf
from rosetta.ingest.identity import source_rev_key
from rosetta.ingest.text_doc import read_text_document
from rosetta.regexes import find_members, find_message_ids
from rosetta.retrieve.filters import build_fallback_filter, build_filter, parse_query, query_kind
from tests import helpers_generated_documents as made


def _doc(toc=(), pages: int = 1, **fields) -> ParsedDoc:
    return ParsedDoc(**{
        "path": Path("synthetic.pdf"), "sha256": "0" * 64, "doc_id": "SA22-0000-00", "title": "Synthetic",
        "product": "z/OS", "version": "9.9", "vendor": "IBM", "toc": list(toc), "page_count": pages, **fields,
    })


def _chunked_pages(*pages: str, toc=(), **fields):
    return make_chunks(_doc(toc, len(pages), **fields), list(pages), [str(i + 1) for i in range(len(pages))])


def _pipeline_chunks(path):
    """A PDF through the real steps: parse_pdf, page texts and labels, strip_chrome, make_chunks."""
    with pymupdf.open(path) as doc:
        texts, labels = _extract_page_texts(doc)
    return make_chunks(parse_pdf(path), strip_chrome(texts), labels)


def test_outline_maps_sections(synthetic_pdf):
    parsed = parse_pdf(synthetic_pdf)
    sections = outline_sections(parsed)
    paths = [s.heading_path for s in sections]
    assert not any(p.startswith("Contents") for p in paths)
    assert any("Chapter 1 System parameters" in p for p in paths)
    assert any("Chapter 1 System parameters > IEASYSxx parameters" in p for p in paths)
    assert not any("Notices" in p for p in paths)


def test_message_chunk_ids_members_and_page_label(synthetic_pdf):
    chunks = _pipeline_chunks(synthetic_pdf)
    msg_chunks = [c for c in chunks if "IEA500I" in c.text]
    assert any("IEA500I" in c.message_ids for c in msg_chunks)
    assert any(c.chunk_type == "message" for c in chunks)
    assert any("IEASYSxx" in c.members for c in chunks if "IEASYSxx" in c.text)
    msg = msg_chunks[0]
    # Chunked once under the deepest entry; it covers index page 5 only, so the label is single.
    assert (msg.page_start, msg.page_label) == (5, "1-6")
    assert msg.heading_path == "Chapter 2 Operator messages > IEA500I"
    assert [c.chunk_id for c in chunks] == [c.chunk_id for c in _pipeline_chunks(synthetic_pdf)]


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
    chunks = _chunked_pages(first + "\n\n" + _NEXT.strip())
    assert [c.text for c in chunks] == [first, first[seed_start:] + "\n\n" + _NEXT.strip()]
    assert [c.ordinal for c in chunks] == [0, 1]


# Code-atomic chunking: JCL, REXX and console blocks split only at statement boundaries.
def test_detect_code_region_matrix():
    for text, region in [
        ("//STEP1 EXEC PGM=IEFBR14\n//DD1 DD DSN=X,DISP=SHR", "jcl"),
        ("//* comment\n//A B\n//  continuation", "jcl"),
        ("/* REXX */\nSAY hello;", "rexx"),
        ("/* opens here\nstill comment\n*/ done\nX = 1;", "rexx"),
        ("  READY\n  IKJ56250I JOB DONE\n  SHOW DSN", "console"),
        ("", None),
        ("Plain narrative prose about system parameters.", None),
        # URL-heavy prose and complete /* */ mentions must not trip the detector.
        ("See https://example.com/docs for details\non the layout.", None),
        ("Use /*comment*/ style sparingly in prose.", None),
        # Headerless samples detect via keyword + code signal; lone lead words stay prose.
        ("X = 1\nSAY X\nDO I = 1 TO 5\nSAY I\nEND", "rexx"),
        ("count = count + 1;\nSAY count;\nSAY done;", "rexx"),
        ("Do not restart the system now.\nContact support.", None),
        ("If the job fails, check the log.\nThen resubmit.", None),
        # Console rule: 2/3 indented lines are console; 1/3 is prose.
        ("  READY\n  SHOW DSN\nHeader line", "console"),
        ("Header line\n  one indented\nAnother header", None),
    ]:
        assert detect_code_region(text) == region, text


def test_jcl_statement_grouping():
    # An indented example keeps its continuations glued across the indent; the unnamed op stands alone.
    for pad in ("", "    "):
        statements = [
            f"{pad}//STEP1 EXEC PGM=IEFBR14",
            f"{pad}//DD1 DD DSN=X,DISP=(NEW,CATLG,DELETE),\n{pad}//            UNIT=SYSDA,SPACE=(CYL,(1,1),RLSE)",
            f"{pad}//* a comment",
            f"{pad}// EXEC PGM=SORT",
        ]
        assert detect_code_region("\n".join(statements)) == "jcl"
        assert _split_jcl_statements("\n".join(statements)) == statements
    for text, statements in [
        ("// EXEC PGM=X\n// DD DSN=Y", ["// EXEC PGM=X", "// DD DSN=Y"]),
        # Manuals wrap `//LABEL=params` as `//` + newline + params: the pair rejoins into the true card.
        ("//\nASMBLR=ASMA90,", ["//ASMBLR=ASMA90,"]),
        ("//JOB JOB (A),\n//\nINDEX=X,", ["//JOB JOB (A),", "//INDEX=X,"]),
        # `=` guard: after a bare `//`, only wrapped parameter cards rejoin.
        ("//\nSome prose here", ["//", "Some prose here"]),
        ("//\n//NEXT JOB", ["//", "//NEXT JOB"]),
        ("//\n/*", ["//", "/*"]),
        ("//X DD *\nENTRY prog", ["//X DD *", "ENTRY prog"]),
        ("trailing\n//", ["trailing", "//"]),
    ]:
        assert _split_jcl_statements(text) == statements


def test_rexx_comment_quote_and_continuation():
    for statements in [
        [
            "/* REXX */", "/* multi-line\n   block comment; with semicolon */",
            'SAY "Open failed, RC="rc"; aborting.";', "total = a + b + ,\n  c + d;", "EXIT 0;",
        ],
        # An unterminated comment swallows to the end; nested comments don't split.
        ["X = 1;", "/* never closed\nY = 2;\nZ = 3;"],
        ["/* outer /* inner ; */ still comment ; */", "X = 1;"],
    ]:
        assert _split_rexx_statements("\n".join(statements)) == statements
    # A string literal cannot span lines: a quote left open (an apostrophe in a word) ends at its line end.
    assert _split_rexx_statements("say 'the job ended\nx = 1; y = 2") == ["say 'the job ended", "x = 1;", " y = 2"]


def test_jcl_fixture_statements_never_split(jcl_pdf):
    from scripts.make_synthetic_pdf import JCL_BASE_LINES

    chunks = _pipeline_chunks(jcl_pdf)
    assert len(chunks) > 1, "the generated region must force splits or the test is vacuous"
    full = "\n".join(c.text for c in chunks)
    for statement in _split_jcl_statements("\n".join(JCL_BASE_LINES)):
        assert statement in full, f"statement split across chunks: {statement[:60]!r}"
    # The first JCL line of a chunk (left pad stripped) is never a col-16 continuation.
    for chunk in chunks:
        first_jcl = next((ln.lstrip() for ln in chunk.text.splitlines() if ln.lstrip().startswith("//")), "")
        assert not re.match(r"//\s{2,}", first_jcl), f"chunk opens mid-statement: {first_jcl[:40]!r}"
    assert "    //OUTDATA DD DSN=EXAMPLE.OUTPUT,DISP=(NEW,CATLG,DELETE),\n    //            UNIT=SYSDA" in full
    assert "    // EXEC PGM=IKJEFT01" in full
    # Line starts survive the PDF round-trip, so the detector fires on real extraction.
    assert "jcl" in {detect_code_region("\n".join(ln for ln in c.text.splitlines() if ln.startswith("//"))) for c in chunks}


def _whole_units(chunks, units, bound=SECTION_MAX_CHARS + 100) -> None:
    """The region was split, inside the bound, and no unit across a split."""
    assert len(chunks) > 1 and max(len(c.text) for c in chunks) <= bound
    assert [unit for unit in units if not any(unit in c.text for c in chunks)] == []


def test_oversize_atomic_regions_split_between_whole_units():
    records = [f"RECORD-{i:04d} PAYLOAD-DATA-LINE" for i in range(200)]
    chunks = _chunked_pages("//SYSIN DD *", "\n".join(records))
    _whole_units(chunks, records)
    assert chunks[0].text.startswith("//SYSIN DD *")
    # SYSIN data splits between records, even across the page boundary.
    assert _chunked_pages("//SYSIN DD *", "REC1 DATA\nREC2 DATA", "See the manual.")[-1].text.endswith("See the manual.")

    statements = [f"//S{i:02d} EXEC PGM=IEFBR14,PARM='PHASE-{i:02d}'" for i in range(120)]
    chunks = _chunked_pages("\n".join(statements))
    _whole_units(chunks, statements)
    assert all(c.text.lstrip().startswith("//S") for c in chunks), "a chunk opens mid-statement"

    table = _table_para(120)
    chunks = _chunked_pages(table)
    _whole_units(chunks, table.splitlines())
    # The compatibility projection still yields the stored block text.
    assert [t for _, _, t in _split_blocks([(0, table)])] == [c.text for c in chunks]

    # Overlap backoff, constructed arithmetic: 2000-char prose + six 300-char
    # units. The 400-char tail starts inside item 3, so the next block opens
    # with all of item 3 — never a fragment — after the table's heading row.
    code_units = [f"//S{i:02d}  ".ljust(300, "X") for i in range(1, 7)]
    row_units = [f"PARM{i:02d}      ".ljust(300, "X") for i in range(1, 7)]
    for units, lead in [(code_units, ""), (row_units, "Parameter   Meaning\n")]:
        first, second = _chunked_pages("y" * 2000, lead + "\n".join(units))
        assert first.text.endswith(units[3])
        assert second.text.startswith(lead + units[3] + "\n" + units[4])
        assert all(unit in first.text or unit in second.text for unit in units)

    # Code wins over columns: JCL continuations carry wide indents that read as columns.
    assert detect_table_region(_table_para(4)) is True
    for text in ("//DD1 DD DSN=X,DISP=(NEW,CATLG,DELETE),\n//            UNIT=SYSDA,SPACE=(CYL,(1,1))",
                 "Plain narrative prose about system parameters.", ""):
        assert detect_table_region(text) is False


_PROSE_LINES = [f"Line {i:02d} keeps the archive pool count for the restart window ".ljust(100, "x") for i in range(60)]


_CARD = "//S1 EXEC PGM=X,PARM='"


@pytest.mark.parametrize(
    ("text", "cut"),
    [
        # Lines of 100 characters: the 34th ends at character 3,433, the last line end before the cap.
        pytest.param("\n".join(_PROSE_LINES), 34 * 101, id="paragraph-last-line-end"),
        # 70 such lines leave 200 characters after cuts at lines 34 and 68: they join the piece before.
        pytest.param("\n".join([*_PROSE_LINES, *_PROSE_LINES[:10]]), 34 * 101, id="remainder-under-the-overlap"),
        pytest.param("a" * 1000 + "\n" + "b" * 2000 + " " + "c" * 3000, 3002, id="no-line-end-in-the-second-half"),
        pytest.param(_CARD.ljust(3000, "A") + " " + "B" * 1000 + "'", 3001, id="last-blank"),
        pytest.param(_CARD.ljust(3000, "A") + "," + "B" * 1000 + "'", 3001, id="last-delimiter"),
        pytest.param(_CARD.ljust(2000, "A") + " " + "B" * 999 + "," + "C" * 1000 + "'", 2001, id="blank-before-delimiter"),
        pytest.param(_CARD.ljust(1000, "A") + " " + "B" * 3000 + "'", SECTION_MAX_CHARS, id="blank-in-first-half-only"),
    ],
)
def test_text_over_the_size_limit_is_cut_at_its_last_line_end_blank_or_delimiter_else_the_limit(text, cut):
    """Cut in the second half of each window: a paragraph after its last line end, so no line is
    cut in two; a longer line after its last run of blanks, else after its last delimiter, else at
    the limit. A last piece shorter than the overlap joins the piece before it instead of standing
    alone as a fragment. The pieces are the text, in order."""
    assert len(text) > SECTION_MAX_CHARS
    assert [c.text for c in _chunked_pages(text)] == [text[:cut], text[cut:]]


_NOTE = "A short note on the restart window."
_TABLE = "Parameter   Default   Meaning\nLIMIT       10        queue limit\nPOOL        20        pool size"


@pytest.mark.parametrize(
    ("small", "expected"),
    [
        pytest.param(_NOTE, [(_NOTE + "\n\n{body}", "narrative")], id="repeated-block-takes-the-item"),
        pytest.param(_TABLE, [(_TABLE, "table"), ("{body}", "narrative")], id="table-keeps-its-chunk"),
    ],
)
def test_a_block_the_overlap_would_repeat_whole_takes_the_next_item(small, expected):
    """A block of at most SPLIT_OVERLAP_CHARS before an item that does not fit beside it would be
    stored alone and then again, whole, as the next block's overlap: it takes the item instead, so
    its text is stored once. The overlap never carries a table's rows into prose, so a small table
    keeps its own chunk and type."""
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
    """Code wins over columns, as in splitting. A block of bar rows is a table before any code
    rule, and an indented table (read as console for splitting) keeps the column rule."""
    [chunk] = _chunked_pages(text)
    assert chunk.chunk_type == expected


_POINTS = "".join(chr(c) for c in range(0x05B0, 0x05BC))
# Presentation forms: NFC maps each to a letter and its mark, so the input grows from 3 to 4 bytes.
_PRESENTATION = "".join(chr(c) for c in (0xFB2A, 0xFB2B, 0xFB31, 0xFB3B, 0xFB44, 0xFB4A))


def _pointed_words(rnd, n: int) -> str:
    return " ".join(
        "".join(rnd.choice(_HEBREW) + rnd.choice(_POINTS) for _ in range(rnd.randint(2, 5))) for _ in range(n)
    )


def _labelled_doc(rnd, **fields) -> ParsedDoc:
    """A title and three nested headings of pointed Hebrew near their bounds."""
    toc = [[k + 1, _pointed_words(rnd, 30)[:160], 1] for k in range(3)]
    return _doc(toc, title=_pointed_words(rnd, 40)[:199], **fields)


def _dense_bytes(parsed, chunk) -> int:
    text = build_embed_text(parsed.product, parsed.version, chunk.doc_id, parsed.title, chunk.heading_path, chunk.text)
    return len(unicodedata.normalize("NFC", text).encode("utf-8"))


def test_a_dense_input_never_passes_8191_nfc_bytes_and_its_body_is_cut_at_a_line_end():
    """Pointed Hebrew is up to two UTF-8 bytes a character (other scripts more once NFC
    normalized, as the embedder's tokenizer reads them), so a body inside the character bound
    can still put the dense input past what a byte-level tokenizer is proved to fit in 8,192
    tokens. Such a body is cut at its last line end in the second half of the byte window, never
    between a letter and its marks; the chunks give the text back."""
    rnd = random.Random(7)
    paras = ["\n".join(_pointed_words(rnd, 12)[:60] for _ in range(n)) for n in (49, 57)]
    page = "\n\n".join(paras)
    parsed = _labelled_doc(rnd)
    chunks = make_chunks(parsed, [page], [None])
    seeded = build_embed_text(
        parsed.product, parsed.version, chunks[0].doc_id, parsed.title, chunks[0].heading_path,
        chunks[0].text[-SPLIT_OVERLAP_CHARS:] + "\n\n" + paras[1],
    )
    assert len(unicodedata.normalize("NFC", seeded).encode("utf-8")) > 8191, "the case must bite"
    assert len(chunks) > 2
    assert max(_dense_bytes(parsed, c) for c in chunks) <= 8191
    assert _aligned(page, [c.text for c in chunks]) == []
    assert {c.text.split("\n")[-1] for c in chunks} <= set(page.split("\n"))
    assert all(not unicodedata.combining(c.text[0]) for c in chunks)


def test_the_byte_cap_keeps_marks_with_their_letters_unless_a_run_of_marks_fills_the_window():
    """With no line end, blank or delimiter in the window, the byte cap backs its cut off over
    marks to the letter they follow; a run of marks that fills the window's second half is cut
    where the window ends rather than one mark a chunk."""
    rnd = random.Random(7)
    parsed = _labelled_doc(rnd)
    letters = "".join(rnd.choice(_HEBREW) + "".join(rnd.sample(_POINTS, rnd.randint(0, 2))) for _ in range(1900))
    chunks = make_chunks(parsed, [letters], [None])
    assert len(chunks) > 1 and not any(unicodedata.combining(c.text[0]) for c in chunks)
    marks = make_chunks(parsed, [chr(0x301) * 3900], [None])
    assert max(_dense_bytes(parsed, c) for c in marks) <= 8191 and len(marks) == 3


def test_labels_too_long_for_any_body_leave_the_body_whole():
    """Product, version and doc id given on the ingest command line have no bound in code: when
    they alone pass the byte bound, no cut can help, so the body stays whole instead of being cut
    forever."""
    assert [c.text for c in _chunked_pages("one short paragraph", product="p" * 9000)] == ["one short paragraph"]


_CARD = "//S1 EXEC PGM=X,PARM='"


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
    """The pieces of a statement are at most SECTION_MAX_CHARS and, without the copy of its first
    card, give the statement back."""
    member = _dd_concatenation(400)
    cards = member[2:402]
    pieces = [c.text for c in _chunked_pages("\n".join(member)) if set(cards[1:]) & set(c.text.split("\n"))]
    assert len(pieces) > 4 and max(map(len, pieces)) <= SECTION_MAX_CHARS
    assert all(piece.startswith(cards[0] + "\n") for piece in pieces)
    assert cards[:1] + [card for piece in pieces for card in piece.split("\n")[1:]] == cards


def test_a_piece_of_a_cut_statement_packs_whole_cards_under_a_smaller_cap():
    """Each piece stores one atomic span per card over its stripped text, even when the PDF
    left-pads the cards: a packing cap below the piece keeps whole cards, the first card first."""
    member = _dd_concatenation(400, pad="   ")
    cards = [card.strip() for card in member[2:402]]
    piece = next(c for c in _chunked_pages("\n".join(member))[1:] if cards[200] in c.text)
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
        n = self.rnd.randint(3_600, 9_000)
        k = self.rnd.random()
        if k < 0.3:
            return self.run(n, "0123456789ABCDEF")  # no blank, no delimiter: cut hard
        if k < 0.5:
            return self.run(n, "ABCDEFGH,()=")  # delimiters only
        return self.words(n // 6)[:n]

    def maybe_long(self, line: str) -> str:
        return self.long_line() if self.rnd.random() < 0.08 else line


_LEADS = "Do not", "Call", "Return", "Say", "Exit", "Parse", "Select"


def _paragraphs(shape: str, s: _Section) -> list[str]:
    """Paragraphs of one shape; `long` makes about one line of twelve longer than the size limit."""
    rnd, word, words, long = s.rnd, s.word, s.words, s.maybe_long

    def some(low: int, high: int) -> range:
        return range(rnd.randint(low, high))

    def lines_of(pieces: list[str], low: int = 1, high: int = 120) -> str:
        def one() -> str:
            s.n += 1
            return "".join(rnd.choice(pieces) for _ in some(2, 8)) + str(s.n)
        return "\n".join(" ".join(one() for _ in some(3, 12)) for _ in some(low, high))

    def jcl() -> str:
        cards = [f"//S{s.n}  EXEC PGM=P{word()}" + ("," + s.long_line() if rnd.random() < 0.05 else "")]
        for _ in some(1, 160):
            k = rnd.random()
            cards.append(
                f"//         DD DISP=SHR,DSN=A.B{word()}" + ("," + s.long_line() if rnd.random() < 0.02 else "") if k < 0.7
                else f"//D{word()} DD DSN=X.Y,DISP=SHR" if k < 0.85 else f"//            PARM{word()}='V',")
        return "\n".join(cards)

    def rexx() -> str:
        k = rnd.random()
        return (f"x{word()} = 1; say '{long(word())}'" if k < 0.7 else f"call f {word()}," if k < 0.85
                else "/* " + long(word()) + (" */" if rnd.random() < 0.7 else ""))

    match shape:
        case "prose":
            return ["\n".join(long(words(rnd.randint(3, 14))) for _ in some(1, 90))]
        case "prose-of-many-lines":
            return ["\n".join(words(rnd.randint(4, 14)) for _ in some(50, 150))]
        case "one-enormous-line":
            return [words(rnd.randint(600, 2_000))]
        case "a-token-of-25000":
            return [s.run(25_000, "0123456789ABCDEF")]
        case "jcl":
            return [jcl()]
        case "only-continuation-cards":
            return ["\n".join(f"//         DD DISP=SHR,DSN=C.{word()}" for _ in some(60, 200))]
        case "sysin-data":
            data = "\n".join(long("  " + s.run(rnd.randint(5, 70), "ABCD0123")) for _ in some(1, 80))
            return [f"//S{word()} EXEC PGM=X\n//SYSIN DD *\n  R{word()}", data]
        case "rexx":
            return ["\n".join(["/* REXX */", *(rexx() for _ in some(1, 100))])]
        case "console":
            return ["\n".join("  " + long(words(rnd.randint(1, 8))) for _ in some(2, 150))]
        case "code-entries":
            return ["\n".join(
                f"{code}\nExplanation: {long(words(12))}\n" + "\n".join(long(words(10)) for _ in some(0, 60))
                for code in rnd.sample(["0C4", "0C1", "806", "A78", "U4038"], rnd.randint(1, 5)))]
        case "column-table":
            rows = [f"{word()}   {word()}   " + long(word() + "  " + word()) for _ in some(2, 150)]
            return ["\n".join(["Parameter   Default   Meaning"][: rnd.random() < 0.7] + rows)]
        case "bar-table":
            return ["\n".join(["| Name | Value |", "| --- | --- |", *(f"| {word()} | {long(word())} |" for _ in some(1, 150))])]
        case "tabs-and-form-feeds":
            return ["\n".join("\t".join(word() for _ in range(8)) for _ in some(1, 80)),
                    "\f".join(words(rnd.randint(50, 200)) for _ in some(1, 6))]
        case "prose-around-jcl":
            return [f"{words(8)}\n{jcl()}\n{words(5)}."]
        case "pointed-hebrew":
            return [lines_of([letter + point for letter in _HEBREW for point in _POINTS])]
        case "presentation-forms":
            return [lines_of(list(_PRESENTATION))]
        case "mixed-normalization":  # one piece dominates a paragraph, so its change adds up
            pieces = [*[rnd.choice(_NFC_PIECES)] * 60, *_NFC_PIECES]
            if rnd.random() < 0.3:
                return ["".join(rnd.choice(pieces) for _ in some(500, 2500)) + word()]
            return [lines_of(pieces, 20)]
        case "prose-led-by-rexx-keywords":  # clause semicolons, an apostrophe, and a "/*" named in a sentence
            lines = [f"{rnd.choice(_LEADS)} {words(rnd.randint(3, 9))}; the {word()} isn't {word()}. Then {words(3)}."
                     for _ in some(2, 40)]
            return ["\n".join(lines + [f"Code /* in column 1 to end the {word()} data. It stops there."][: rnd.random() < 0.3])]
        case "short-block-then-one-at-the-cap":  # and a paragraph whose last cut leaves a remainder under the overlap
            near_cap = words(SECTION_MAX_CHARS // 4)[: SECTION_MAX_CHARS - rnd.randint(0, 60)]
            return [words(rnd.randint(2, 40)), near_cap, "\n".join(words(9) for _ in some(60, 75))]
    raise AssertionError(shape)


# Pieces whose NFC form differs from them, in either direction: precomposed and decomposed
# letters, marks that compose or reorder (e with acute and dot below grows), marks without a base
# and in runs, Hangul jamo that compose (shrinks), letters NFC decomposes (grows).
_NFC_PIECES = [
    "\u00e9", "e\u0301", "\u00e9\u0323", "e\u0323\u0301", "\u0301", "\u0323\u0301\u0308\u0323",
    "\u1100\u1161", "\u1112\u1175\u11ab", "\u0958", "\ufb2a", "\u05e9\u05c1\u05b8", "a",
]


_SHAPES = [
    "prose", "prose-of-many-lines", "one-enormous-line", "a-token-of-25000", "jcl", "only-continuation-cards", "sysin-data", "rexx", "console",
    "code-entries", "column-table", "bar-table", "tabs-and-form-feeds", "prose-around-jcl", "pointed-hebrew",
    "presentation-forms", "mixed-normalization", "prose-led-by-rexx-keywords", "short-block-then-one-at-the-cap",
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
            if not (S.startswith(c[j:j + 40], p) and S.startswith(c[j:], p)):  # the short look first: no long copies
                continue
            head = c[:j]
            if S.endswith(head, 0, p):
                break
            if first in lines and head.startswith(first) and S.endswith(head[len(first):], 0, p):
                carried.append(first)
                break
        else:
            return None
        p += len(c) - j
    return carried if p == len(S) else None


@settings(max_examples=40, derandomize=True, database=None, deadline=None)
@given(st.lists(st.sampled_from(_SHAPES), min_size=1, max_size=6), st.integers(0, 2**32 - 1))
def test_no_chunk_passes_the_body_bound_and_every_section_gives_its_text_back(shapes, seed):
    """Adversarial sections, half of them under long labels: every chunk body is at most
    _BODY_BOUND, every dense embed input at most 8,191 bytes NFC normalized, and the chunks give
    the section's text back. Compared with every whitespace character removed (paragraphs are
    stripped and rejoined, a cut keeps its blanks on either side). Overlaps and carried copies are
    not new text; each carried copy is a heading row of a table or a JCL card."""
    rnd = random.Random(seed)
    s = _Section(rnd)
    paras = [para for shape in shapes for para in _paragraphs(shape, s)]
    pages = ["\n\n".join(paras[i::2]) for i in range(2)] if len(paras) > 1 and rnd.random() < 0.5 else ["\n\n".join(paras)]
    long_labels = rnd.random() < 0.5
    parsed = _labelled_doc(rnd, page_count=len(pages)) if long_labels else _doc([[1, "Bound", 1]], len(pages))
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
    mentions "/*": it is not REXX when it reads as prose (a sentence break, mostly letters, no
    assignment, no statement ";"), unless two or more of its lines read as code."""
    assert detect_code_region(text) == expected


def test_the_prose_veto_removes_comments_in_one_pass_however_many_openers_are_unclosed():
    """1,000 unclosed `/*` openers take as many substring searches as 10 (a lazy comment regex
    rescans to the end for each)."""
    class Counted(str):
        finds = 0

        def find(self, *args):
            Counted.finds += 1
            return super().find(*args)

    searches = []
    for openers in (10, 1000):
        Counted.finds = 0
        text = Counted("\n".join(["Do not restart the system before the dump /* the operator waits"] * openers))
        assert detect_code_region(text) == "rexx"
        searches.append(Counted.finds)
    assert 0 < searches[0] == searches[1]


def test_rexx_fixture_statements_never_split(rexx_pdf):
    from scripts.make_synthetic_pdf import REXX_LINES

    full = "\n".join(c.text for c in _pipeline_chunks(rexx_pdf))
    for statement in _split_rexx_statements("\n".join(REXX_LINES)):
        assert statement in full, f"statement split across chunks: {statement[:60]!r}"
    assert "/* Open and validate; RC must be 0\n   before the summary step runs. */" in full


# Table rows are atomic like code statements; the 0.6 column rule is shared with
# classify.is_table_block, never redefined here.


def _table_para(n_rows: int = 120) -> str:
    header = "Parameter   Meaning              Default"
    rows = [f"PARM{i:03d}      Description text {i:03d}      VALUE{i:03d}" for i in range(n_rows)]
    return "\n".join([header, *rows])


def test_mixed_prose_jcl_extracts_cards():
    items = [
        ("To allocate the dataset use this job.\nSubmit it after IPL completes.", False),
        ("//STEP1 EXEC PGM=IEFBR14", True),
        ("//DD1 DD DSN=X,DISP=SHR", True),
        ("The job ends with condition code zero.", False),
    ]
    prose, step, dd, end = (text for text, _ in items)
    para = f"{prose}\n{step}\n{dd}\n{end}"
    assert _mixed_jcl_items(para) == items
    lone = "See //see the manual for details.\nMore prose here."
    assert _mixed_jcl_items(lone) == [(lone, False)]
    # Prose/code boundaries keep the double newline; a cross-page accumulation spans both pages.
    assert [c.text for c in _chunked_pages(para)] == [f"{prose}\n\n{step}\n{dd}\n\n{end}"]
    [across] = _chunked_pages("//A X\n//B Y", "prose tail")
    assert (across.page_start, across.page_end, across.text) == (0, 1, "//A X\n//B Y\n\nprose tail")


def test_chunk_id_pins_uuid5_namespace_and_key():
    """A literal value catches a namespace or key-format change; the first segment is the source
    revision, never the retired doc_id."""
    rev = "ibm|z/os|9.9|" + "1" * 64
    assert make_chunk_id(rev, "Only chapter", 0, 0) == "a1b5c7d0-d365-53d3-a4c2-34fbb3df953e"
    assert uuid.uuid5(uuid.NAMESPACE_URL, rev + "|Only chapter|0|0") == uuid.UUID(make_chunk_id(rev, "Only chapter", 0, 0))


def test_fallback_sections_split_no_toc_book():
    """No TOC: heading leads open sections; long headingless runs window every 10 pages."""
    topics = [f"1.{i} Subsection topic words here." for i in range(1, 4)]
    assert [s.heading_path for s in fallback_sections(["Cover page words.", *topics], "Guide")] == [
        "Guide", *(f"Guide > {topic}" for topic in topics)]
    windowed = fallback_sections([f"Body prose page {i} with enough words." for i in range(25)], "Guide")
    assert [(s.heading_path, s.page_start, s.page_end) for s in windowed] == [
        ("Guide", 0, FALLBACK_MAX_PAGES),
        ("Guide", FALLBACK_MAX_PAGES, 2 * FALLBACK_MAX_PAGES),
        ("Guide", 2 * FALLBACK_MAX_PAGES, 25),
    ]
    assert fallback_sections(["Only one page."], "Guide")[0].heading_path == "Guide"


def _spans(toc, pages: int, dropped=frozenset()) -> list[tuple[str, int, int]]:
    """Each section and its pages (0-based, end exclusive). Every page but the dropped ones is in
    exactly one section, and its text is stored once, under that section."""
    parsed = _doc(toc, pages, title="Guide")
    sections = [(s.heading_path, s.page_start, s.page_end) for s in outline_sections(parsed)]
    assert sorted(i for _, start, end in sections for i in range(start, end)) == sorted({*range(pages)} - dropped)
    chunks = make_chunks(parsed, [f"Marker page {i} unique." for i in range(pages)], [str(i) for i in range(pages)])
    for i in range(pages):
        assert [c.heading_path for c in chunks if f"Marker page {i} unique." in c.text] == [
            path for path, start, end in sections if start <= i < end]
    return sections


def test_nested_outline_chunks_deepest_once_no_duplicates():
    toc = [[1, "Chapter 1", 1], [2, "Section 1.1", 2], [3, "Sub 1.1.1", 3], [2, "Section 1.2", 4], [1, "Chapter 2", 5]]
    assert _spans(toc, 5) == [
        ("Chapter 1", 0, 1),
        ("Chapter 1 > Section 1.1", 1, 2),
        ("Chapter 1 > Section 1.1 > Sub 1.1.1", 2, 3),
        ("Chapter 1 > Section 1.2", 3, 4),
        ("Chapter 2", 4, 5),
    ]
    # Parent and first child on one page: the intro moves to the child, no text dropped.
    assert _spans([[1, "Chapter 3", 3], [2, "Section 1", 3], [3, "Functions", 3], [1, "Chapter 4", 6]], 6) == [
        ("Guide", 0, 2),  # pages before the first bookmark: body under the title
        ("Chapter 3 > Section 1 > Functions", 2, 5),
        ("Chapter 4", 5, 6),
    ]


def test_skipped_child_heading_does_not_cut_parent():
    # Children named as back matter are skipped; "Defining an Alternate Index" is a topic, not the book's index.
    toc = [[1, "Ch 6 Alternate indexes", 80], [2, "Appendix B. Notices", 82], [2, "Trademarks", 85],
           [2, "Defining an Alternate Index", 88], [1, "Ch 7", 95]]
    assert _spans(toc, 100) == [
        ("Guide", 0, 79),
        ("Ch 6 Alternate indexes", 79, 87),
        ("Ch 6 Alternate indexes > Defining an Alternate Index", 87, 94),
        ("Ch 7", 94, 100),
    ]
    # Empty title after cleaning is skipped: Chapter 1 runs to Real child.
    toc = [[1, "Chapter 1", 10], [2, "   ", 12], [2, "Real child", 15], [1, "Chapter 2", 20]]
    assert _spans(toc, 25) == [
        ("Guide", 0, 9), ("Chapter 1", 9, 14), ("Chapter 1 > Real child", 14, 19), ("Chapter 2", 19, 25)]
    # Front matter inside the limit (Contents@2) is skipped: Preface runs to Chapter 1.
    assert _spans([[1, "Preface", 1], [1, "Contents", 2], [1, "Chapter 1", 6]], 20) == [
        ("Preface", 0, 5), ("Chapter 1", 5, 20)]


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (["1-6", "1-7"], "1-6–1-7"),  # fully labeled: unchanged printed range
        ([None, "1"], ""),  # partial: the surviving label must not understate the span
        (["1-6"], ""),  # label list shorter than the span: missing page is unlabeled
        (None, ""),
        (["A-", "A-"], ""),  # repeated folio across a 2-page span locates nothing
        (["2", "1"], ""),  # restarted /PageLabels: never a backwards range
        (["1-3", "1-1", "1-4"], ""),  # every page advances, not only the last on the first
        (["1", "2", "2"], ""),
        (["1-12", "2-1"], "1-12–2-1"),  # chapter-folio boundary advances
        (["ix", "x"], "ix–x"),  # roman front matter advances
        (["A-9", "B-1"], "A-9–B-1"),  # appendix letter advances
        (["xii", "1-1"], ""),  # style change: no order to prove the span
    ],
)
def test_make_chunks_stores_physical_span_and_honest_label(labels, expected):
    """page_start/page_end are 0-based inclusive; identity still pins page_start."""
    pages = max(2, len(labels or ()))
    parsed = _doc([[1, "Only chapter", 1]], pages, sha256="1" * 64)
    [chunk] = make_chunks(parsed, ["A paragraph here."] * pages, labels)
    assert (chunk.page_start, chunk.page_end, chunk.page_label) == (0, pages - 1, expected)
    rev = source_rev_key("IBM", "z/OS", "9.9", "1" * 64)
    assert chunk.chunk_id == make_chunk_id(rev, "Only chapter", 0, 0)


# Generated PDFs through parse_pdf -> _extract_page_texts -> strip_chrome -> make_chunks.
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


def test_deep_outline_pdf_chunks_each_page_once_under_deepest_kept_section(tmp_path):
    path = tmp_path / "WX10-0010-00_deep.pdf"
    with pymupdf.open() as doc:
        for i in range(1, 13):
            doc.new_page().insert_text((72, 72), f"Widget marker PG{i:02d} original fixture text.")
        doc.set_toc([list(entry) for entry in _DEEP_TOC])
        doc.set_page_labels([{"startpage": 4, "prefix": "", "style": "D", "firstpagenum": 1}])
        doc.save(path, no_new_id=True)
    chunks = _pipeline_chunks(path)
    owner = {page: [c.heading_path for c in chunks if f"PG{page:02d}" in c.text] for page in range(1, 13)}
    setup = "Chapter 1 Overview > Section 1.1 Setup"
    assert owner == {
        1: [], 2: ["Chapter 1 Overview"], 3: [setup], 4: [f"{setup} > Part 1.1.1 Install"],
        # Skipped entries' pages stay with the kept section that precedes them.
        **{page: [f"{setup} > Part 1.1.1 Install > Step 1.1.1.1 Unpack"] for page in (5, 6, 7)},
        **{page: [f"{setup} > Part 1.1.2 Verify"] for page in (8, 9)},
        10: ["Chapter 1 Overview > Section 1.2 Tuning"], 11: ["Chapter 2 Reference"], 12: ["Chapter 3 Limits"],
    }
    # Pages 0-3 precede the first label rule: no label, never a guess.
    assert all(c.page_label == "" for c in chunks if c.page_start < 4)
    assert {c.page_start: c.page_label for c in chunks if c.page_start >= 10} == {10: "7", 11: "8"}


@pytest.mark.parametrize(
    ("toc", "dropped", "sections"),
    [
        # One late bookmark. Pages 1-4 have no entry at all.
        ([[1, "Appendix A", 5]], set(), [("Guide", 0, 4), ("Appendix A", 4, 5)]),
        # Named front matter inside the limit (max(2, 0.15 * 5) = 2) is still
        # skipped; the pages it would claim past the limit are body.
        ([[1, "Contents", 1], [1, "Appendix A", 5]], {0, 1}, [("Guide", 2, 4), ("Appendix A", 4, 5)]),
        # Every entry skipped: the document must not vanish.
        ([[1, "Contents", 1]], {0, 1}, [("Guide", 2, 5)]),
        # An always-skipped heading before the first kept entry.
        ([[1, "Notices", 1], [1, "Chapter 1", 4]], {0, 1}, [("Guide", 2, 3), ("Chapter 1", 3, 5)]),
        # An un-bookmarked cover before the named front matter.
        ([[1, "Contents", 2], [1, "Chapter 1", 3]], {1}, [("Guide", 0, 1), ("Chapter 1", 2, 5)]),
    ],
    ids=["late-entry", "front-matter-then-late-entry", "all-skipped", "notices-first", "cover-then-contents"],
)
def test_partial_outline_chunks_every_body_page(toc, dropped, sections):
    """Only named front matter inside the limit is skipped; pages no kept entry covers go
    under the document title."""
    assert _spans(toc, 5, dropped) == sections


def _one_page_pdf(path, draw, height: float = 842, toc=((1, "Chapter 1 Limits", 1),)):
    with pymupdf.open() as doc:
        page = doc.new_page(height=height)
        page.insert_text((72, 60), toc[0][1], fontsize=12)
        draw(page)
        doc.set_toc([list(entry) for entry in toc])
        doc.save(path, no_new_id=True)
    return path


def _draw_rows(page, rows, x0=72, y0=100, step=140, leading=14) -> None:
    """Each column is drawn whole, so plain extraction yields column lists, not rows."""
    for c in range(len(rows[0])):
        for r, row in enumerate(rows):
            page.insert_text((x0 + step * c, y0 + leading * r), row[c], fontsize=10)


def _plain_vs_extracted(path):
    with pymupdf.open(path) as doc:
        return [(p.get_text(), extract_page_text(p)) for p in doc]


def _drawn(tmp_path, draw) -> tuple[str, str, str]:
    """One drawn page: its plain text, its extracted text, and the text of the one chunk it gives."""
    path = _one_page_pdf(tmp_path / "WX10-0011-00_drawn.pdf", draw)
    [(plain, extracted)] = _plain_vs_extracted(path)
    [chunk] = _pipeline_chunks(path)
    assert (chunk.heading_path, chunk.page_start) == ("Chapter 1 Limits", 0)
    return plain, extracted, chunk.text


_TABLE_ROWS = [
    ("Parameter", "Default", "Meaning"),
    ("MAXJOBS", "200", "Maximum queued jobs"),
    ("MAXUSERS", "50", "Maximum signed on users"),
    ("MAXWAIT", "30", "Seconds before timeout"),
    ("MAXQ", "10", "Queue depth"),
]


def test_rebuilt_table_rows_are_typed_table_stored_whole_and_carry_their_header(tmp_path):
    rows = [("Parameter", "Default", "Meaning"), *((f"PARM{i:03d}", str(10 * i), f"Meaning of value {i}") for i in range(130))]
    path = tmp_path / "WX10-0020-00_split.pdf"
    chunks = _pipeline_chunks(_one_page_pdf(path, lambda page: _draw_rows(page, rows), height=60 + 14 * (len(rows) + 6)))
    holding = [c for c in chunks if any(ln.startswith("PARM") for ln in c.text.splitlines())]
    assert len(holding) > 1, "the table must need several chunks or the test is vacuous"
    assert {c.chunk_type for c in holding} == {"table"}
    stored = {" ".join(ln.split()) for c in holding for ln in c.text.splitlines() if ln.startswith("PARM")}
    assert stored == {" ".join(row) for row in rows[1:]}, "a row was cut or changed"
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
    for blank, carried in (("\n", True), ("\n\n", False)):
        chunks = _chunked_pages(blank.join([header, *rows]))
        assert len(chunks) > 1
        assert {c.text.startswith(header + "\n") for c in chunks[1:]} == {carried}
        lines = [line for n, c in enumerate(chunks) for line in c.text.splitlines()[1 if n and not carried else 0 :] if line]
        assert set(lines) == {header, *rows}


def test_a_row_over_the_size_limit_is_split_by_size_and_every_piece_reaches_the_answer():
    """A row within the limit is whole; a longer row is cut into SECTION_MAX_CHARS pieces in order,
    each piece opening a chunk that carries its table's header: a headed bar table, a step table
    (one row per paragraph, a code mark in a cell) and a headed column table (the form the PDF
    extractor rebuilds). Every piece is inside what answer packing takes."""
    def filler(n: int, key: str) -> str:
        return (f"{key} keeps the archive pool count and the restart window. " * (n // 40 + 2))[:n]

    sizes = (3000, 3600, 4100, 9000)
    bar_head = "| Name | Purpose |"
    bar = [f"| B{n} | {filler(n - 8 - len(str(n)), f'b{n}')} |" for n in sizes]
    step = [f"| S{n} | {filler(n - 22 - len(str(n)), f's{n}')}; then /* ends |" for n in sizes]
    col_head = "Parameter  Default  Meaning"
    col = [f"C{n}  {n}  {filler(n - 5 - 2 * len(str(n)), f'c{n}')}" for n in sizes]
    assert [len(r) for r in (*bar, *step, *col)] == [*sizes] * 3
    chunks = _chunked_pages("\n\n".join(["\n".join([bar_head, *bar]), bar_head, *step, "\n".join([col_head, *col])]))
    assert max(len(c.text) for c in chunks) <= SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS
    taken = []
    for c in chunks:
        text = c.text.strip()
        selected = _select_range(text, tuple(c.units) if c.units is not None else units_for_text(text), 4000, None)
        assert selected is not None, f"chunk {c.ordinal} cannot be packed"
        taken.append(text[selected[0] : selected[1]])
    for head, row in [(bar_head, r) for r in bar] + [(None, r) for r in step] + [(col_head, r) for r in col]:
        key = re.search(r"[bsc]\d+ keeps", row).group()
        holders = [n for n, c in enumerate(chunks) if key in c.text]
        if len(row) <= SECTION_MAX_CHARS:
            assert any(row.strip() in taken[n] for n in holders)  # packing reads stripped text
            continue
        assert [taken[n] for n in holders] == [chunks[n].text.strip() for n in holders], "a piece is not packed whole"
        lead = head + "\n" if head else ""
        assert all(chunks[n].text.startswith(lead) for n in holders), f"a piece of {row[:8]!r} lacks its header"
        pieces = [chunks[n].text[len(lead) :] for n in holders]
        assert "".join(pieces) == row and max(map(len, pieces)) <= SECTION_MAX_CHARS


def test_a_piece_of_a_long_row_carries_the_header_only_where_the_two_fit():
    head = "| Name | " + "the purpose of this column, written out at length " * 10 + "|"
    row = "| R1 | " + "keeps the archive pool count and the restart window " * 170 + "|"
    assert len(head) > SPLIT_OVERLAP_CHARS and len(row) > 2 * SECTION_MAX_CHARS
    pieces = []
    for text in (c.text for c in _chunked_pages(f"{head}\n| R0 | short |\n{row}")):
        carried = text.startswith(head + "\n")
        if (piece := text[len(head) + 1 :] if carried else text) in row:
            assert carried is (len(head) + 1 + len(piece) <= SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS)
            assert len(text) <= SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS
            pieces.append((piece, carried))
    assert "".join(piece for piece, _ in pieces) == row and {carried for _, carried in pieces} == {True, False}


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
    chunks = _chunked_pages("\n".join([head, *first]) + "\n\n" + "\n".join([head, *second]))
    assert len(chunks) > 1
    assert chunks[0].text[-SPLIT_OVERLAP_CHARS:].startswith(("PRM", "\n")), "the overlap no longer starts on a row boundary"
    for chunk in chunks:
        above = chunk.text.split("\nPRM", 1)[0].split("\n")
        assert "\nPRM" in chunk.text and head in above and not chunk.text.startswith("PRM")


def _bars_beside(page, bar_x, text_x, y0, lines, leading=14):
    for i, line in enumerate(lines):
        page.insert_text((bar_x, y0 + leading * i), "|", fontsize=10)
        page.insert_text((text_x, y0 + leading * i), line, fontsize=10)


def test_change_bar_pdf_keeps_prose_in_order(tmp_path):
    prose = [f"Revised sentence {i} about the widget limit." for i in range(6)]
    _, _, text = _drawn(tmp_path, lambda page: _bars_beside(page, 50, 72, 100, [*prose, *[""] * 8]))
    assert [ln for ln in text.splitlines() if ln.startswith("Revised")] == prose
    assert "|" not in text


def test_change_bars_past_ten_percent_beside_hanging_headings_are_removed(tmp_path):
    prose = [f"Revised sentence {i} about the widget limit." for i in range(5)]

    def draw(page):
        page.insert_text((40, 86), "Hanging heading", fontsize=11)
        _bars_beside(page, 64, 160, 100, prose)

    _, _, text = _drawn(tmp_path, draw)
    assert "|" not in text
    assert [ln for ln in text.splitlines() if ln.startswith("Revised")] == prose


@pytest.mark.parametrize(
    ("left", "bar_x", "right", "bars"),
    [
        ([f"Left column sentence {i} stays as it was." for i in range(5)], 300,
         [f"Right column sentence {i} was revised." for i in range(5)], 0),
        (["LFAREA", "PROGxx", "IEASYSxx", "SMFPRMxx", "CONSOLxx"], 200,
         [f"Setting {i} controls the storage limit." for i in range(5)], 0),
        (["LFAREA", "PROGxx", "IEASYSxx", "SMFPRMxx", "CONSOLxx"], 300, [f"value {i}" for i in range(5)], 5),
    ],
    ids=["prose-beside-prose", "table-prose-cells", "table-cells"],
)
def test_change_bars_in_a_column_gutter_are_removed_but_a_tables_bars_are_kept(tmp_path, left, bar_x, right, bars):
    def draw(page):
        for i, line in enumerate(left):
            page.insert_text((60, 100 + 14 * i), line, fontsize=9)
        _bars_beside(page, bar_x, bar_x + 12, 100, right)

    _, _, text = _drawn(tmp_path, draw)
    assert text.count("|") == text.splitlines().count("|") == bars
    assert all(any(cell in ln for ln in text.splitlines()) for cell in left + right)


def test_column_major_wrapped_rows_and_repeated_headers(tmp_path):
    rows = [("Name", "Value", "Note"), ("ALPHA", "11", "first note"), ("BETA", "22", "second note"),
            ("", "", "continues here"), ("Name", "Value", "Note"), ("GAMMA", "33", "third note"), ("DELTA", "44", "fourth note")]
    plain, extracted, text = _drawn(tmp_path, lambda page: _draw_rows(page, rows))
    # The header and its repeat are whole rows; the wrapped tail stands directly after its row.
    assert text.split("\n")[2:] == ["  ".join(filter(None, row)) for row in rows]
    # The row rebuild only reorders words: none added or lost.
    assert extracted != plain and sorted(extracted.split()) == sorted(plain.split())


def test_prose_beside_table_is_not_merged_into_rows(tmp_path):
    rows = [("Key", "Val"), ("K1", "7"), ("K2", "8"), ("K3", "9")]

    def draw(page):
        _draw_rows(page, rows, step=60)
        page.insert_textbox(
            pymupdf.Rect(260, 90, 540, 200),
            "This sidebar paragraph explains in ordinary running prose how the "
            "listed keys are chosen and why their values matter to operators.",
            fontsize=10,
        )

    _, _, text = _drawn(tmp_path, draw)
    table = {"  ".join(row) for row in rows}
    assert table <= set(text.splitlines())
    prose = " ".join(ln for ln in text.splitlines() if ln not in table)
    assert "This sidebar paragraph explains in ordinary running prose how the" in prose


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
    doc.save(path, no_new_id=True)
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

    _, _, text = _drawn(tmp_path, draw)
    assert text.split("\n")[2:] == ["  ".join(row) for row in rows]


def test_lone_header_pair_on_one_baseline_is_not_merged(tmp_path):
    def draw(page):
        page.insert_text((72, 780), "Widget Guide", fontsize=9)
        page.insert_text((480, 780), "Page 3", fontsize=9)
        page.insert_text((72, 100), "Plain body sentence one.", fontsize=10)

    plain, extracted, _ = _drawn(tmp_path, draw)
    assert extracted == plain


def test_short_independent_column_procedures_keep_original_sequence(tmp_path):
    columns = (
        ["If the system fails,", "do not restart it.", "First preserve the dump.", "Then call the owner."],
        ["During normal scheduled work,", "restart is usually permitted.", "Check the approved window.", "Record the completed action."],
    )

    def draw(page):
        for x, lines in zip((55, 325), columns, strict=True):
            page.insert_text((x, 90), "\n".join(lines), fontsize=12, lineheight=1.5)

    plain, extracted, text = _drawn(tmp_path, draw)
    assert extracted == plain
    assert all("\n".join(lines) in text for lines in columns)


def test_short_prose_beside_captioned_table_keeps_associations(tmp_path):
    rows = [("Key", "Value"), ("K1", "7"), ("K2", "8"), ("K3", "9")]
    sidebar = "If the system fails,\ndo not restart it.\nFirst preserve the dump.\nThen call the owner."

    def draw(page):
        page.insert_text((72, 82), "Table 1. Approved limits", fontsize=10)
        _draw_rows(page, rows, step=60)
        page.insert_text((325, 100), sidebar, fontsize=10, lineheight=1.4)

    _, _, text = _drawn(tmp_path, draw)
    assert "Table 1. Approved limits\n\n" + "\n".join("  ".join(row) for row in rows) in text
    assert sidebar in text


def test_centered_multiword_headings_keep_wrapped_row_associations(tmp_path):
    columns = [
        (84, 72, "Parameter name", ["MAXJOBS", "RESVBUF", "", "DYNALLOC"]),
        (234, 250, "Default value", ["200", "64", "", "32"]),
        (370, 350, "Description", ["Maximum queued jobs.", "Reserved buffers", "continues here.", "Allocation slots."]),
    ]
    note = ["Keep this note.", "Read before use.", "Then proceed."]

    def draw(page):
        page.insert_text((72, 70), "Table 1. Original example", fontsize=10)
        for heading_x, data_x, heading, values in columns:
            page.insert_text((heading_x, 100), heading, fontsize=10)
            _draw_rows(page, [(value,) for value in values], x0=data_x, y0=114)
        _draw_rows(page, [(line,) for line in note], x0=510, y0=114)

    _, _, text = _drawn(tmp_path, draw)
    rows = "MAXJOBS  200  Maximum queued jobs.\nRESVBUF  64  Reserved buffers\ncontinues here.\nDYNALLOC  32  Allocation slots."
    assert rows in text and "\n".join(note) in text
    assert text.index("Table 1. Original example") < text.index(rows)


def test_overlapping_headings_cannot_share_one_inferred_data_column(tmp_path):
    def draw(page):
        for x, heading in [(84, "Parameter"), (110, "Value"), (350, "Description")]:
            page.insert_text((x, 100), heading, fontsize=10)
        for x, values in [(116, ["K1", "K2", "K3"]), (250, ["200", "64", "32"]),
                          (350, ["First limit", "Second limit", "Third limit"])]:
            _draw_rows(page, [(value,) for value in values], x0=x, y0=114)

    plain, extracted, _ = _drawn(tmp_path, draw)
    assert extracted == plain


def test_standalone_diagram_bar_in_body_is_preserved(tmp_path):
    def draw(page):
        _draw_rows(page, [("Input",), ("|",), ("Output",)], x0=220)
        page.insert_text((50, 114), "|", fontsize=10)  # one glyph alone is not a change-bar run

    plain, extracted, text = _drawn(tmp_path, draw)
    assert extracted == plain
    assert "Input\n|\nOutput" in text and text.splitlines().count("|") == 2


def test_margin_positioned_diagram_wall_keeps_its_bars(tmp_path):
    def draw(page):
        for y, label in zip((90, 106, 122), ("branch alpha", "branch beta", "branch gamma"), strict=True):
            page.insert_text((40, y), "|", fontsize=12, fontname="cour")
            page.insert_text((80, y), label, fontsize=12, fontname="cour")

    plain, extracted, _ = _drawn(tmp_path, draw)
    assert extracted == plain and extracted.splitlines().count("|") == 3


def test_table_associations_round_trip_through_stored_and_queried_payload(tmp_path):
    from qdrant_client import QdrantClient, models

    from rosetta.config import Settings
    from rosetta.ingest.qdrant_io import collection_vector_configs, upsert_chunks

    path = _one_page_pdf(tmp_path / "original-table.pdf", lambda page: _draw_rows(page, _TABLE_ROWS))
    chunks = _pipeline_chunks(path)
    settings = Settings(qdrant_collection="fidelity", dense_dim=2, _env_file=None)
    with closing(QdrantClient(":memory:")) as client:
        client.create_collection("fidelity", vectors_config={"dense": models.VectorParams(size=2, distance=models.Distance.COSINE)},
                                 sparse_vectors_config=collection_vector_configs(2)[1])
        upsert_chunks(client, settings, parse_pdf(path), chunks, [([1.0, 0.0], ([1], [1.0])) for _ in chunks])
        [hit] = client.query_points("fidelity", using="dense", query=[1.0, 0.0], with_payload=True).points
        assert client.retrieve("fidelity", ids=[chunks[0].chunk_id], with_payload=True)[0].payload == hit.payload
    assert hit.id == chunks[0].chunk_id
    assert hit.payload["text"].split("\n")[2:] == ["  ".join(row) for row in _TABLE_ROWS]
    assert (hit.payload["heading_path"], hit.payload["page_start"], hit.payload["page_end"]) == ("Chapter 1 Limits", 0, 0)


# --- Same-page bookmarks: when page text shows their title lines in outline order, each
# same-page bookmark gets its own character range; otherwise the page stays whole.


_MSG_PAGE = (
    "WID101E\nWIDGET TABLE FULL\nExplanation: The widget table has no free slot.\n"
    "See message WID103E for the related limit.\n"
    "WID102E\nWIDGET NAME INVALID\nExplanation: The name has a character outside A-Z.\n"
    "WID103E\nWIDGET LIMIT REACHED\nExplanation: The configured widget limit was reached.\n"
)


def test_same_page_bookmarks_each_get_their_own_section():
    toc = [
        [1, "Widget messages", 1],
        [2, "WID100E to WID199E", 2], [3, "WID101E", 2], [3, "WID102E", 2], [3, "WID103E", 2], [3, "WID104E", 3],
    ]
    pages = ["Overview of widget messages.", "WID100E to WID199E\n" + _MSG_PAGE, "WID104E\nWIDGET OFFLINE\n"]
    sections = outline_sections(_doc(toc, 3), pages)
    prefix = "Widget messages > WID100E to WID199E > "
    assert [(s.heading_path, s.page_start, s.page_end) for s in sections] == [
        ("Widget messages", 0, 1),
        # The range header shares the page with its first child: it folds into WID101E.
        *((prefix + f"WID10{n}E", 1, 2) for n in (1, 2, 3)),
        (prefix + "WID104E", 2, 3),
    ]
    # The shared page is cut exactly once per bookmark: no byte lost or repeated.
    assert "".join(pages[1][s.start_char : s.end_char] for s in sections if s.page_start == 1) == pages[1]
    # A cross-reference is not a definition and does not move the cut.
    entries = [entry for entry in re.split(r"(?m)^(?=WID10\dE$)", _MSG_PAGE) if entry]
    chunks = make_chunks(_doc(toc, 3), pages, ["1", "2", "3"])
    assert [(c.text, c.page_label) for c in chunks[1:4]] == [
        ("WID100E to WID199E\n" + entries[0].strip(), "2"), (entries[1].strip(), "2"), (entries[2].strip(), "2")]
    assert "See message WID103E" in entries[0] and len({c.chunk_id for c in chunks}) == len(chunks) == 5


@pytest.mark.parametrize(
    "page",
    [
        pytest.param("WID101E\nA.\nWID103E\nC.\n", id="a-later-title-line-is-missing"),
        pytest.param("WID101E\nA.\nWID103E\nC.\nWID102E\nB.\n", id="title-lines-out-of-outline-order"),
    ],
)
def test_same_page_bookmarks_fall_back_to_the_whole_page(page):
    toc = [[1, "WID101E", 1], [1, "WID102E", 1], [1, "WID103E", 1]]
    assert [(s.heading_path, s.start_char, s.end_char) for s in outline_sections(_doc(toc), [page])] == [("WID103E", 0, None)]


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
    chunks = make_chunks(_doc([[1, "WID100E", 1], *toc], 2), pages, ["1", "2"])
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
    parsed = _doc(toc, 4)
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
    parsed = _doc([[1, "Chapter 1", 1], [1, "Index", 2], *_LETTERS], 3, text_kind=kind)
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
    chunks = make_chunks(_doc(toc, 2), [page, f"Terms\nIndex\n{_INDEX_1}"], None)
    assert "Intro." in "\n".join(c.text for c in chunks)
    assert len({c.chunk_id for c in chunks}) == len(chunks)


def test_a_title_repeated_whole_at_the_foot_cuts_no_page():
    # The title is printed over two short lines, and the page's foot prints it in one.
    title = "Chapter 2. Stopping widgets"
    page = f"Chapter 2.\nStopping widgets\nStop them all.\n{title}\n"
    chunks = make_chunks(_doc([[1, "Chapter 1", 1], [1, title, 2]], 2), ["Chapter 1\nText.", page], None)
    assert [c.heading_path for c in chunks if "Stop them all." in c.text] == [title]
    # After an index, the text above that foot is not the index's either.
    toc = [[1, "Index", 1], *_LETTERS_1, [1, title, 2]]
    chunks = make_chunks(_doc(toc, 2), [f"Index\n{_INDEX_1}", page], None)
    assert [c.heading_path for c in chunks if "Stop them all." in c.text] == [title]


def test_a_bookmark_title_wrapped_over_lines_still_cuts_its_page():
    long = "Restarting the widget server after a planned stop"
    toc = [[1, "WID101E", 1], [1, long, 1], [1, "WID103E", 1]]
    page = (
        "WID101E\nA.\nRestarting the widget\nis safe.\nRestarting the widget\n \nserver after a planned stop\nB.\n"
        "WID103E\nC.\n"
    )
    sections = outline_sections(_doc(toc, 1), [page])
    assert [(s.heading_path, page[s.start_char : s.end_char]) for s in sections] == [
        ("WID101E", "WID101E\nA.\nRestarting the widget\nis safe.\n"),
        (long, "Restarting the widget\n \nserver after a planned stop\nB.\n"),
        ("WID103E", "WID103E\nC.\n"),
    ]
    # A wrapped title with no text of its own folds into the next bookmark, as a one-line title does.
    bare = outline_sections(_doc(toc, 1), [page.replace("B.\n", "")])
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
    sections = outline_sections(_doc([[1, "WID101E", 1], [1, name, 1]], 1), [page])
    assert [s.heading_path for s in sections] == (["WID101E", name] if cut else [name])
    if cut:
        assert page[sections[1].start_char : sections[1].end_char] == f"{title}\nB.\n"


def test_same_page_split_needs_page_text_and_distinct_headings():
    toc = [[1, "WID101E", 1], [1, "WID102E", 1]]
    page = "WID101E\nA.\nWID102E\nB.\n"
    # Callers without page text keep the page-granular behavior.
    assert [s.heading_path for s in outline_sections(_doc(toc, 1))] == ["WID102E"]
    # Two identical headings on one page would mint one chunk key twice.
    dup = [[1, "Notes", 1], [1, "Notes", 1]]
    assert [s.heading_path for s in outline_sections(_doc(dup, 1), ["Notes\nA.\nNotes\nB.\n"])] == ["Notes"]
    # A piece holding only its own title line folds into the next bookmark.
    bare = outline_sections(_doc(toc, 1), ["WID101E\nWID102E\nB.\n"])
    assert [(s.heading_path, s.start_char) for s in bare] == [("WID102E", 0)]
    split = outline_sections(_doc(toc, 1), [page])
    assert [(s.heading_path, page[s.start_char : s.end_char]) for s in split] == [
        ("WID101E", "WID101E\nA.\n"),
        ("WID102E", "WID102E\nB.\n"),
    ]


def test_same_page_message_bookmarks_end_to_end(tmp_path):
    lines = ["WID101E", "WIDGET TABLE FULL", "Explanation: The widget table has no free slot.",
             "WID102E", "WIDGET NAME INVALID", "Explanation: The name has a character outside A-Z."]

    def draw(page):
        for i, line in enumerate(lines):
            page.insert_text((72, 90 + 18 * i), line, fontsize=11)

    path = _one_page_pdf(tmp_path / "widget-messages.pdf", draw, toc=((1, "WID101E", 1), (1, "WID102E", 1)))
    first, second = _pipeline_chunks(path)
    assert (first.heading_path, first.chunk_type, first.message_ids) == ("WID101E", "message", ["WID101E"])
    assert (second.heading_path, second.chunk_type, second.message_ids) == ("WID102E", "message", ["WID102E"])
    assert (first.text.split("\n", 1)[1], second.text) == ("\n".join(lines[:3]), "\n".join(lines[3:]))


def test_recurring_subsection_titles_do_not_open_pieces():
    """Titles repeated under every entry stay with it, avoiding tiny context-free duplicates."""
    again = [[3, "Restrictions", 2], [3, "Performance implications", 2]]
    toc = [[1, "Macros", 1], [2, "WIDGETA", 2], *again, [2, "WIDGETB", 2], *again, [2, "WIDGETC", 3]]
    pieces = [f"{head}\nRestrictions\nNone.\nPerformance implications\nNone.\n"
              for head in ("WIDGETA\nAllocates a widget.", "WIDGETB\nFrees a widget.")]
    pages = ["Macro overview.", "".join(pieces), "WIDGETC\nResets a widget.\n"]
    shared = [s for s in outline_sections(_doc(toc, 3), pages) if s.page_start == 1]
    assert [(s.heading_path, pages[1][s.start_char : s.end_char]) for s in shared] == [
        ("Macros > WIDGETA", pieces[0]), ("Macros > WIDGETB", pieces[1])]


def test_same_page_bookmarks_keep_outline_order_for_heading_paths():
    toc = [[1, "DD statement", 1], [2, "DEST parameter", 2], [3, "Example of the DEST parameter", 2],
           [2, "DISP parameter", 2], [2, "DLM parameter", 3]]
    dest = "DEST parameter\nRoutes output.\nExample of the DEST parameter\nDEST=NODE1\n"
    disp = "DISP parameter\nSets disposition.\n"
    pages = ["DD statement overview.", dest + disp, "DLM parameter\nDelimiter.\n"]
    shared = [s for s in outline_sections(_doc(toc, 3), pages) if s.page_start == 1]
    assert [(s.heading_path, pages[1][s.start_char : s.end_char]) for s in shared] == [
        ("DD statement > DEST parameter > Example of the DEST parameter", dest), ("DD statement > DISP parameter", disp)]
    # No page text: page-granular, still the last page-mate's real path.
    assert [s.heading_path for s in outline_sections(_doc(toc, 3)) if s.page_start == 1] == ["DD statement > DISP parameter"]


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
    found = [c.message_ids for c in make_chunks(_doc(toc, len(pages)), pages) if text in c.text]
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
    return made.generated_documents(tmp_path_factory.mktemp("generated"))


def _payloads(generated) -> list[dict]:
    from rosetta.ingest.payload import point_payload

    return [point_payload(parsed, c, "v") for parsed, chunks in generated.values() for c in chunks]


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
    """Through the real parse and chunk step, a chunk stores the identifiers its text names and, beyond
    them, exactly the single identifier of its outline leaf. None under a leaf naming two or more
    (range, pair, cross-reference), a leaf cut at the title bound, a parent heading, the lead line of a
    PDF without an outline or the document title."""
    gained = {}
    for kind, (_, chunks) in generated.items():
        for chunk in chunks:
            in_text = {*find_message_ids(chunk.text)}, {*find_members(chunk.text)}
            assert in_text[0] <= {*chunk.message_ids} and in_text[1] <= {*chunk.members}
            if added := {*chunk.message_ids, *chunk.members} - in_text[0] - in_text[1]:
                gained[(kind, chunk.heading_path, chunk.ordinal)] = added
    assert gained == {
        **{("library", name, 0): {name} for name in ("COMMND00", "IEASYS00", "PROG00")},
        **{("manual", f"Messages > {entry}", n): {entry} for entry in ("ZZA500I", "ZZA501E") for n in (1, 2)},
        **{("ranges", "Other messages > XYZ700I", n): {"XYZ700I"} for n in range(1, 6)},
        ("markdown", "עדכון IEASYS02", 1): {"IEASYS02"},
        # A text document's file-name title heads every chunk without an outline leaf.
        **{("member", "SITE-PARMLIB-IEASYS03", c.ordinal): {"IEASYS03"} for c in generated["member"][1]},
    }
    assert len(generated["member"][1]) > 1
    ranges, chunks = generated["ranges"]
    assert {c.heading_path for c in chunks} >= {made.RANGE_CHAPTER, *(f"Other messages > {leaf}" for leaf in made.MULTI_LEAVES)}
    assert ranges.toc_cut == {[title for _, title, _ in ranges.toc].index(made.CUT_LEAF[:200].rsplit(" ", 1)[0])}


def test_a_text_file_name_adds_its_identifier_only_when_it_is_the_title_and_names_one(tmp_path):
    """A name holding two identifiers adds none; a Markdown title from its first heading is not
    the file name and adds none; a file-name title adds its one identifier."""
    body = "\n\n".join(["The invented valve stays shut until the operator opens it."] * 90) + "\n"
    for name, source, expected in [
        ("SITE-IEASYS04-IEASYS05.txt", body, []),
        ("SITE-NOTE-20261209.md", "# IEASYS06 settings\n\n" + body, []),
        ("SITE-PARMLIB-IEASYS07.md", "Text before any heading.\n\n" + body, ["IEASYS07"]),
    ]:
        path = tmp_path / name
        path.write_text(source, encoding="utf-8")
        text = read_text_document(path)
        chunks = make_chunks(text.parsed, list(text.page_texts), None)
        assert len(chunks) > 1
        assert [(set(c.members), c.message_ids) for c in chunks] == [({*expected, *find_members(c.text)}, []) for c in chunks]


def test_a_heading_cut_at_the_title_bound_adds_no_identifier(tmp_path):
    """The Markdown reader bounds a heading as the PDF reader bounds a bookmark, and says so."""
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
    """A manual chunk that names the member makes the filter non-empty, so the relaxed retry never
    runs: the member's own chunk must be admitted by its own name."""
    # The Hebrew procedure names IEASYS00 straight after a one-letter prefix (a Hebrew letter ends a word).
    elsewhere = {"IEASYS00": [(made.HEBREW_STEM, "הכנות"), (made.MANUAL_ID, "Parameters > Choosing a parameter list")]}
    payloads = _payloads(generated)
    member = "SITE-PARMLIB-IEASYS03"  # a plain-text member is found by its own file name: all of its chunks
    for name, own in (("IEASYS00", [(made.LIBRARY_STEM, "IEASYS00")]), ("PROG00", [(made.LIBRARY_STEM, "PROG00")]),
                      ("IEASYS03", [(member, member)] * len(generated["member"][1]))):
        identifiers = parse_query(name.lower())
        assert query_kind(identifiers) == "identifier"
        found = [(d, h) for d, h, _ in _scrolled(payloads, build_filter(identifiers))]
        assert found == sorted([*own, *elsewhere.get(name, [])])


def test_the_readers_see_a_gained_identifier_only_on_its_own_entry(generated):
    """Each reader once: the prefetch filter, the relaxed retry and neighbour packing."""
    payloads = _payloads(generated)
    entry_chunks = [n for n, p in enumerate(payloads) if p["heading_path"] == f"Other messages > {made.SINGLE_ENTRY}"]
    assert len(entry_chunks) == 6
    # Prefetch filter: the entry's id admits all of the entry's chunks and nothing else; a range's
    # end id admits only the chunk whose text names it, never the sections the range heads.
    assert [n for _, _, n in _scrolled(payloads, build_filter(parse_query("xyz700i")))] == entry_chunks
    [(doc_id, heading, n)] = _scrolled(payloads, build_filter(parse_query("XYZ699I")))
    assert (doc_id, heading.split(" > ")[0]) == (made.NO_OUTLINE_ID, "Invented messages without an outline")
    assert "XYZ699I" in payloads[n]["text"]
    # Relaxed retry: an id inside the range that no chunk stores keeps every chunk of the range
    # section whose text names no other id (an end id stored on them would exclude them all).
    relaxed = {n for _, _, n in _scrolled(payloads, build_fallback_filter(parse_query("XYZ450I")))}
    section = [n for n, p in enumerate(payloads) if p["doc_id"] == made.RANGES_ID and p["heading_path"] == made.RANGE_CHAPTER]
    kept = [n for n in section if n in relaxed]
    assert kept == [n for n in section if not payloads[n]["message_ids"]] and len(kept) == 6
    # Neighbour packing: a range entry's id qualifies only the chunk that names it; the single
    # entry's id qualifies every chunk of that entry.
    named = named_identifiers("What does XYZ400I mean?", None)
    assert [n for n in section if _carries(payloads[n], named)] == section[:1]
    named = named_identifiers("What does XYZ700I mean?", None)
    assert [n for n, p in enumerate(payloads) if _carries(p, named)] == entry_chunks
