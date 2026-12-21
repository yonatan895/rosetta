"""The embedded string's bound, by construction, and what it means in tokens.

The dense embed input is the header ("product version doc_id"), the title, the heading path, the
optional contextual prefix and the body, one per line (`embed_text.build_embed_text`). Each part
is bounded where it is made:
- body: at most SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS + 2 = 3,902 characters for every input
  (an overlap seed, its separator and an item at the cap; no chunk passes it, by the property
  test in tests/test_chunk_ibm_shape.py);
- title: ibm_pdf.TITLE_MAX_CHARS (200), which text documents share;
- heading path: chunk.HEADING_PATH_MAX_CHARS (512);
- contextual prefix: Settings.context_max_chars (500), only with contextual embedding on;
- header: product, version and doc_id, each at most 255 characters, a corpus path segment or a
  file stem under the file-system name bound (a text document's doc_id is at most 100).
  Assumption: labels given on the ingest command line are no longer (no code bounds them).
So no dense input passes EMBED_INPUT_MAX_CHARS = 5,885 characters.

Tokens. Assumption: the embedding model's tokenizer is byte-level BPE without byte fallback (the
Qwen3-Embedding tokenizer: NFC normalizer, byte-level pre-tokenizer, BPE), so each token covers
at least one byte of the NFC-normalized UTF-8 text: an input takes at most as many tokens as it
has bytes, plus the one end token the server appends. The chunker also holds every dense input
without the contextual prefix to chunk.EMBED_INPUT_MAX_BYTES = 8,191 NFC bytes, whatever the
script (chunk._cap_input_bytes cuts a body that would pass it), so any such input takes at most
8,191 tokens and the end token: inside an 8,192-token window (assumed for the production
embedder). ASCII is one byte per character, so the character bound alone already gives at most
5,886 tokens there. Not proven here: an input with the contextual prefix (off by default; it can
add up to four bytes per character of Settings.context_max_chars) outside ASCII, and the local
development profile's 4,096-token window (serve/profiles.QWEN3_EMBED_06B), where the largest
real manual input measured 3,507 tokens.

This replaces an earlier premise, a floor of 1.9 characters per token against a 4,096-token
window, which real manual chunks break (down to about one character per token: each digit is a
token), and a body bound taken from the longest body measured, which the chunker now bounds."""

from __future__ import annotations

from pathlib import Path

from rosetta.config import Settings
from rosetta.ingest.chunk import (
    HEADING_PATH_MAX_CHARS,
    SECTION_MAX_CHARS,
    SPLIT_OVERLAP_CHARS,
    make_chunks,
)
from rosetta.ingest.embed_text import build_embed_text
from rosetta.ingest.ibm_pdf import TITLE_MAX_CHARS, ParsedDoc

SEPARATOR_LEN = 2  # "\n\n"
MAX_BODY_CHARS = SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS + SEPARATOR_LEN
LABEL_MAX_CHARS = 255  # product, version, doc_id: a path segment or a file stem
HEADER_MAX_CHARS = 3 * LABEL_MAX_CHARS + 2
CONTEXT_MAX_CHARS = Settings(_env_file=None).context_max_chars
EMBED_INPUT_MAX_CHARS = (
    HEADER_MAX_CHARS + TITLE_MAX_CHARS + HEADING_PATH_MAX_CHARS + CONTEXT_MAX_CHARS + MAX_BODY_CHARS + 4
)
END_TOKENS = 1
EMBED_WINDOW_TOKENS = 8192

# Maximal realistic (not adversarial) header fields, in real manual shapes.
PRODUCT = "z/OS"
VERSION = "3.2"
DOC_ID = "SA23-1380-70"
TITLE = "z/OS MVS Initialization and Tuning Reference for Sysplex and Parallel Sysplex Environments"
HEADING_PATH = (
    "Chapter 1 System parameters > IEASYSxx (system initialization parameters) "
    "> LFAREA (large frame area) > Syntax and parameter values"
)

_UNIT = (
    "IEASYSxx LFAREA=(NNN,K,M),XCFAS=NO,PROGxx=APF ADD DSNAME=SYS1.USER.LINKLST,"
    "VOLUME=VOL123,CSVSYSINFO=YES,ALLOC=(xx),SVC=nnn,GRSCNFxx=CONFLICT,OPI=1,EXIT=01 "
)


def _syntax_dense(length: int) -> str:
    """JCL-like filler, the tokenizer-entropy worst case; no blank lines, so one paragraph."""
    repeated = _UNIT * (length // len(_UNIT) + 1)
    return repeated[:length].rstrip()


def _worst_case_pages() -> list[str]:
    # para1 accumulates alone; para2 at SECTION_MAX_CHARS flushes it and seeds a block of
    # tail(400) + "\n\n" + para2. The overlap keeps all 400 chars only when a word starts exactly
    # where the tail starts, so para1 is the longest prefix up to 3,000 chars that puts one there.
    dense = _syntax_dense(3000)
    end = next(
        n for n in range(len(dense), 0, -1)
        if dense[n - SPLIT_OVERLAP_CHARS - 1] == " " and " " not in (dense[n - SPLIT_OVERLAP_CHARS], dense[n - 1])
    )
    return [dense[:end], _syntax_dense(SECTION_MAX_CHARS)]


def _worst_case_embed_text() -> tuple[str, str]:
    pages = _worst_case_pages()
    parsed = ParsedDoc(
        path=Path(f"{DOC_ID}.pdf"), sha256="0" * 64, doc_id=DOC_ID, title=TITLE, product=PRODUCT,
        version=VERSION, vendor="IBM", toc=[[1, "Worst case", 1]], page_count=len(pages),
    )
    chunks = make_chunks(parsed, pages, [None] * len(pages))
    assert chunks, "the worst case must produce chunks"

    longest = max(chunks, key=lambda c: len(c.text))
    embed_text = build_embed_text(PRODUCT, VERSION, DOC_ID, TITLE, HEADING_PATH, longest.text)
    return embed_text, longest.text


def test_the_worst_case_body_reaches_the_bound_and_its_input_stays_inside_it():
    """The worst case must actually reach the worst body size, else the bound asserts pass
    vacuously."""
    embed_text, body = _worst_case_embed_text()
    assert SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS <= len(body) <= MAX_BODY_CHARS
    assert len(embed_text) <= EMBED_INPUT_MAX_CHARS
    with_prefix = build_embed_text(
        PRODUCT, VERSION, DOC_ID, TITLE, HEADING_PATH, body, context="x" * CONTEXT_MAX_CHARS
    )
    assert len(with_prefix) <= EMBED_INPUT_MAX_CHARS


def test_every_part_at_its_bound_makes_the_stated_input_bound_and_ascii_fits_the_window():
    """The recipe joins exactly the parts counted above: with every part at its bound the input
    is EMBED_INPUT_MAX_CHARS long, and an ASCII input that long fits the window in tokens."""
    longest = build_embed_text(
        "p" * LABEL_MAX_CHARS, "v" * LABEL_MAX_CHARS, "d" * LABEL_MAX_CHARS,
        "t" * TITLE_MAX_CHARS, "h" * HEADING_PATH_MAX_CHARS, "b" * MAX_BODY_CHARS,
        context="x" * CONTEXT_MAX_CHARS,
    )
    assert longest.isascii() and len(longest) == EMBED_INPUT_MAX_CHARS
    # Byte-level BPE: tokens <= UTF-8 bytes (+ the end token); ASCII: bytes == characters.
    assert len(longest.encode("utf-8")) + END_TOKENS <= EMBED_WINDOW_TOKENS
