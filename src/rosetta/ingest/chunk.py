"""Section outline + chunk contract.

One Qdrant point = one chunk. Point id is UUID5 of
    f"{doc_id}|{heading_path}|{page_start}|{ordinal}"
(Qdrant accepts UUID or unsigned int only; sha256 hex is invalid.)
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import pairwise, takewhile
from typing import TYPE_CHECKING

from rosetta.ingest.classify import (
    classify,
    is_bar_block,
    is_bar_row,
    is_heading_row,
    is_table_block,
)
from rosetta.ingest.entries import CODE_LINE_RE as _CODE_ENTRY_RE
from rosetta.ingest.entries import (
    Entry,
    RunningEntries,
    SectionText,
    nonblank,
    running_entries,
    title_lines,
)
from rosetta.ingest.identity import parsed_source_rev
from rosetta.regexes import (
    FRONT_MATTER_RE,
    SKIP_ALWAYS_RE,
    find_members,
    find_message_ids,
)

if TYPE_CHECKING:
    # Annotation-only: ibm_pdf pulls in pymupdf, which the serving agent
    # process must not import transitively (answer.py reuses the unit-span
    # helpers below for prompt packing).
    from rosetta.ingest.ibm_pdf import ParsedDoc

SECTION_MAX_CHARS = 3500
SPLIT_OVERLAP_CHARS = 400
# The whole dense embed input, NFC normalized, in UTF-8 bytes: a byte-level tokenizer takes at most
# one token a byte, so the input and the end token fit an 8,192-token window (_cap_input_bytes).
EMBED_INPUT_MAX_BYTES = 8191
FRONT_MATTER_FRACTION = 0.15
FRONT_MATTER_MIN_PAGES = 2
# Issue #998: total heading_path bound. Elements are already bounded at
# parse (ibm_pdf.TITLE_MAX_CHARS = 200), so at least two whole elements fit;
# tests/test_embed_budget.py proves the worst-case embed text still fits.
HEADING_PATH_MAX_CHARS = 512

_BLANK_SPLIT_RE = re.compile(r"\n\s*\n")


# Code-region detection (issue #79): JCL cards, REXX programs, and
# monospaced console blocks must never be sliced mid-statement. Detection is
# deliberately conservative (line-anchored markers with a 0.6 dominance
# threshold); a missed region falls back to today's paragraph behavior,
# never to an error. A false positive only makes a paragraph atomic, which
# changes nothing below SECTION_MAX_CHARS.
#
# JCL matching runs on lstripped lines: page.get_text() keeps the left pad
# IBM manuals put on examples, so column-0 anchoring would miss real cards.
# A card starting `//` + non-space opens a statement (`//name`, `//*`
# comment); `//` + 2+ spaces continues one (operand column — col-72
# continuation semantics without depending on exact PDF column fidelity);
# `//` + exactly one space is an unnamed op (`// EXEC`, `// DD`), which is
# its own statement, not a continuation.
_JCL_CARD_RE = re.compile(r"^//")
_JCL_STMT_START_RE = re.compile(r"^//\S")
_JCL_UNNAMED_RE = re.compile(r"^//\s\S")
# In-stream data marker: `//name DD *` or `DD DATA` (optionally followed by
# `,DLM=..`). Everything after it (until the next card) is data records.
_JCL_DD_DATA_RE = re.compile(r"^//\S+\s+DD\s+(\*|DATA)(?=[\s,]|$)", re.IGNORECASE)
_REXX_HEADER_RE = re.compile(r"/\*\s*rexx", re.IGNORECASE)
# REXX keyword fallback (issue #216): balanced-comment samples with no
# header carry no unbalanced `/*`, so sample line-initial keywords instead.
# Line-anchored and requiring a code signal (assignment or `;`) beside it:
# manual prose opens lines with "Do not"/"If" too, but without assignments
# it stays prose. A miss still falls back to paragraph behavior.
_REXX_KEYWORD_RE = re.compile(
    r"^\s*(say|do|end|parse|pull|push|queue|exit|return|address|trace|signal"
    r"|call|select|when|otherwise|nop|drop|interpret)\b",
    re.IGNORECASE,
)
_REXX_ASSIGN_RE = re.compile(r"^\s*[A-Za-z_][\w.]*\s*=[^=]")
# The prose veto on the two headerless REXX triggers (_reads_as_prose). Manual prose opens lines
# with "Do not", "Call", "Return" and ends clauses with ";", and mentions "/*" in sentences.
_REXX_VETO_KEYWORDS = (
    r"(?:say|do|end|parse|pull|push|queue|exit|return|address|trace|signal|call|select|when"
    r"|otherwise|nop|drop|interpret|if|then|else|iterate|leave|arg)"
)
# A ";" mid-line before a keyword or an assignment is a statement break, not a clause break.
_REXX_MID_SEMICOLON_RE = re.compile(r";[ \t]*(?:" + _REXX_VETO_KEYWORDS + r"\b|[A-Za-z_][\w.]*[ \t]*=[^=])", re.IGNORECASE)
_SAME_LINE_LITERAL_RE = re.compile(r"'(?:[^'\n]|'')*'|\"(?:[^\"\n]|\"\")*\"")
# A comment opened at a line start and never closed runs to the end of the paragraph.
_OPEN_COMMENT_LINE_RE = re.compile(r"^[ \t]*/\*.*\Z", re.DOTALL | re.MULTILINE)
# Two lower-case letters suffice: a longer run before the stop matches exactly when its last two
# do, and a fixed count cannot backtrack over a long lower-case run.
_SENTENCE_BREAK_RE = re.compile(r"[a-z]{2}[.?!:]\s+[A-Z][a-z]")
# A line that reads as code in any language: braces, a comment delimiter at a line edge, a CLIST
# variable, a JCL card, concatenation or a comparison operator (or a short line ending in ";").
_CODE_LINE_RE = re.compile(r"[{}]|^\s*/\*|\*/\s*$|&[A-Za-z]|^\s*//|\|\||¬=|==")
# A SYSIN-adjacency chain breaks at sentence punctuation (issue #216):
# data records do not end lines with `.`/`?`/`!`/`:`; prose explanations
# do. A missed break only makes prose line-atomic (text preserved); a
# false break restores today's char-slice (status quo, never worse).
_SENTENCE_END_RE = re.compile(r"[.?!:]\s*$")
# Minimum JCL statement-starts before a paragraph is treated as mixed
# prose+JCL (issue #216): one `//see`-style prose line must not flip a
# paragraph; two cards are an example, not a mention.
_MIXED_JCL_MIN_STARTS = 2

# Code-entry detection (issue #591): a line that is exactly a completion code,
# followed within two lines by description text rather than another bare code
# (_CODE_ENTRY_RE, entries.CODE_LINE_RE). System and wait-state entries are both
# bare 3-hex, and which one a bare entry is comes from the section heading, not
# from the line (see _canonical_code).
# A section whose heading names wait states makes its bare 3-hex entries wait
# states. The heading is plain English any code manual uses, so this stays a
# generic-parsing signal rather than a vendor gate; a manual that never says
# "wait state" simply yields completion codes only.
_WAITSTATE_HEADING_RE = re.compile(r"\bwait\s+states?\b", re.IGNORECASE)
# A section whose code entries may run on into later chunks (running_entries): its heading names
# completion codes, abends or wait states. Under any other heading a labelled 3-digit value may be
# a message's return code, so it opens no running entry.
_CODE_ENTRIES_HEADING_RE = re.compile(
    r"\babends?\b|\bwait\s+states?\b|\b(?:completion|system|user)\s+codes?\b", re.IGNORECASE
)
# A code entry's own description label (issue #621). A code line directly
# followed by it is a confirmed entry; a section with none is not a code
# section, so its code-shaped lines (index pages, table cells, module tables,
# return codes) record no system_codes. Plain English, so a manual without the
# label simply stores no codes: optional payload, never an ingest gate.
_ENTRY_LABEL_RE = re.compile(r"^Explanation\s*(?::|$)", re.IGNORECASE)


def _canonical_code(raw: str, wait_state: bool) -> str:
    """Canonical stored form of one entry-start code (issue #591).

    User codes keep the U (`U4038`). A bare 3-hex entry is a completion code
    (`0C4`) unless its section heading names wait states, in which case the
    canonical form is the W-prefix the query parser emits for it (`W064`) —
    the two sides must agree or the filter can never match.
    """
    upper = raw.upper()
    if upper.startswith("U"):
        return upper
    return f"W{upper}" if wait_state else upper


def _nonblank_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def detect_code_region(text: str) -> str | None:
    """Classify a paragraph as code for atomic splitting: "jcl", "rexx",
    "console", or None (prose path). Precedence is JCL, then REXX, then
    console: a `//*` JCL comment line also carries `/*`, so JCL must win.
    REXX needs its header or a line-unbalanced `/*` (a real block comment);
    prose merely mentioning a complete `/*...*/` pair stays prose, and the
    two headerless triggers are vetoed for a paragraph that reads as prose
    (`_reads_as_prose`). Console is sustained indentation without stronger
    markers."""
    lines = _nonblank_lines(text)
    if not lines:
        return None
    stripped = [line.lstrip() for line in lines]
    if sum(1 for line in stripped if _JCL_CARD_RE.match(line)) / len(lines) >= 0.6:
        return "jcl"
    # A DD-instream card makes the whole paragraph JCL even when data
    # records dominate the line count: without this, a 200-line SYSIN
    # block reads as prose and an oversize paragraph would char-slice
    # mid-record. Prose merely mentioning such a card misdetects, but the
    # only consequence is line-wise (never mid-word) overflow splits.
    if any(_JCL_DD_DATA_RE.match(line) for line in stripped):
        return "jcl"
    if _REXX_HEADER_RE.search(text):
        return "rexx"
    if any(line.count("/*") > line.count("*/") for line in lines) and not _reads_as_prose(text):
        return "rexx"
    keyword_lines = sum(1 for line in lines if _REXX_KEYWORD_RE.match(line))
    if (
        keyword_lines >= 2
        and (any(_REXX_ASSIGN_RE.match(line) for line in lines) or ";" in text)
        and not _reads_as_prose(text)
    ):
        return "rexx"
    if sum(1 for line in lines if line[:1].isspace()) / len(lines) >= 0.6:
        return "console"
    return None


def _without_closed_comments(text: str) -> str:
    """`text` with each closed `/* ... */` comment replaced by a blank, in one pass: an opener is
    closed by the nearest `*/` after it, and once an opener has no `*/` after it, no later one
    has. (A lazy comment regex rescans to the end for every unclosed opener.)"""
    parts: list[str] = []
    done = 0
    while (start := text.find("/*", done)) >= 0 and (end := text.find("*/", start + 2)) >= 0:
        parts += (text[done:start], " ")
        done = end + 2
    parts.append(text[done:])
    return "".join(parts)


def _reads_as_prose(text: str) -> bool:
    """The veto on the two headerless REXX triggers (an unbalanced `/*`, two keyword-led lines
    with an assignment or a `;`): with closed comments, a comment opened at a line start, any
    other `/*` and same-line literals removed, the paragraph has a sentence break, at least 85%
    letters and blanks, no assignment line and no mid-line statement `;`. Off when two or more
    lines read as code in any language (`_CODE_LINE_RE`), so code inside prose keeps its
    line-atomic packing. A `/* REXX` header is never vetoed."""
    lines = _nonblank_lines(_SAME_LINE_LITERAL_RE.sub(" ", text))
    code_lines = sum(
        1 for line in lines if _CODE_LINE_RE.search(line) or (line.rstrip().endswith(";") and len(line.split()) <= 6)
    )
    if code_lines >= 2:
        return False
    rest = _OPEN_COMMENT_LINE_RE.sub(" ", _without_closed_comments(text)).replace("/*", " ")
    rest = _SAME_LINE_LITERAL_RE.sub(" ", rest)
    flat = rest.replace("\n", " ")
    if not flat.strip():
        return False
    letters = sum(1 for ch in flat if ch.isalpha() or ch == " ") / len(flat)
    if any(_REXX_ASSIGN_RE.match(line) for line in _nonblank_lines(rest)) or _REXX_MID_SEMICOLON_RE.search(rest):
        return False
    return bool(_SENTENCE_BREAK_RE.search(flat)) and letters >= 0.85


def _is_dd_data_para(text: str) -> bool:
    """True when the paragraph opens a SYSIN in-stream block (a DD */DATA
    card), making following data paragraphs adjacency candidates."""
    return any(_JCL_DD_DATA_RE.match(line.lstrip()) for line in text.splitlines())


def detect_table_region(text: str) -> bool:
    """Column-block test for atomic row splitting (issue #216): a table
    block only when it is NOT code (JCL continuations carry wide indents
    that read as columns) and the shared classify helper agrees. One rule
    per concept: the 0.6 column heuristic lives in classify.is_table_block.
    A block of bar rows is a table before any code rule (classify.is_bar_block)."""
    if is_bar_block(text):
        return True
    if detect_code_region(text) is not None:
        return False
    return is_table_block(text)


def _is_code_entry_start(lines: list[str], idx: int) -> bool:
    """Check if lines[idx] is a code entry start (issue #591).

    A line that is exactly a 3-hex code, followed within two lines by
    description text rather than another bare code. This excludes index runs.
    """
    if idx >= len(lines):
        return False
    if not _CODE_ENTRY_RE.match(lines[idx].strip()):
        return False
    for j in range(idx + 1, min(idx + 3, len(lines))):
        line = lines[j].strip()
        if not line:
            continue
        return not _CODE_ENTRY_RE.match(line)
    return False


def _code_entries(text: str) -> list[tuple[str, bool]] | None:
    """Split a paragraph into code entries (issue #591).

    Returns None if the paragraph doesn't contain code entries. Each code
    entry is atomic; text before the first entry is prose.
    """
    lines = text.splitlines()
    starts = []
    for i, line in enumerate(lines):
        if _CODE_ENTRY_RE.match(line.strip()) and _is_code_entry_start(lines, i):
            starts.append(i)
    if not starts:
        return None
    items: list[tuple[str, bool]] = []
    if starts[0] > 0:
        prefix = "\n".join(lines[: starts[0]]).strip()
        if prefix:
            items.append((prefix, False))
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(lines)
        entry = "\n".join(lines[start:end]).strip()
        if entry:
            items.extend((piece, True) for piece in _cap_entry(entry))
    return items or None


def _cap_entry(entry: str) -> list[str]:
    """Cut a code entry longer than SECTION_MAX_CHARS at line boundaries.

    A code entry is an explanation, not a statement: unlike a JCL card it
    has no internal syntax a line cut would break, and nothing else bounds
    it. Emitted whole, a dump-listing "entry" reached 5,813 chars / 4,081
    tokens and overflowed the 4096-token embed window. The first piece
    keeps the code line with the lines after it, so the entry is still
    detected there; a single line over the cap stays one piece here and is cut by `_cut_line`
    when blocks are built.
    """
    if len(entry) <= SECTION_MAX_CHARS:
        return [entry]
    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for line in entry.splitlines():
        if current and size + 1 + len(line) > SECTION_MAX_CHARS:
            pieces.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + (1 if size else 0)
    if current:
        pieces.append("\n".join(current))
    return [piece for piece in (p.strip() for p in pieces) if piece]


def _extract_system_codes(text: str, wait_state: bool = False) -> list[str]:
    """Every code-entry start in a finished chunk (issue #591).

    A block can hold several entries, so this scans the whole chunk rather
    than reading only the first line: reading line 0 recorded 16% of the
    codes in a real system-codes manual, including missing the issue's own
    0C4 whenever its chunk opened with a neighbouring entry. Detection is
    the same rule the splitter used, so the payload lists exactly the
    entries this chunk contains.
    """
    lines = text.splitlines()
    codes: list[str] = []
    for i, line in enumerate(lines):
        if _CODE_ENTRY_RE.match(line.strip()) and _is_code_entry_start(lines, i):
            code = _canonical_code(line.strip(), wait_state)
            if code not in codes:
                codes.append(code)
    return codes


def _is_code_section(paras: list[tuple[int, str]]) -> bool:
    """True when the section holds a labelled code entry (issue #621).

    Gates `system_codes` per section rather than per entry: a sub-entry
    such as `0C4` inside the `0Cx` entry carries a description but no label
    of its own, and is still a real code. Lines are read across paragraph
    and page breaks so a label that opens the next page still confirms the
    code that closed the previous one.
    """
    lines = [line.strip() for _, para in paras for line in para.splitlines() if line.strip()]
    return any(
        _CODE_ENTRY_RE.match(line) and _ENTRY_LABEL_RE.match(nxt) for line, nxt in pairwise(lines)
    )


@dataclass(frozen=True, slots=True)
class Section:
    heading_path: str
    page_start: int
    page_end: int
    # Sub-page bounds, where a section starts or ends inside a page: char
    # offsets into the text of its first page (start_char) and of its last
    # page (end_char; None is the page's end).
    start_char: int = 0
    end_char: int | None = None
    # The title of the outline entry (a PDF bookmark or a Markdown heading) that heads this
    # section, as the owner stored it; "" when that title was cut (no identifier is read from
    # it). None when no outline entry heads the section (the document title or, in a PDF
    # without an outline, a page's lead line heads it).
    leaf: str | None = None


# Unit-span kinds (issue #368): "atomic" spans (code statements, table
# rows, SYSIN records) snap whole-or-omitted at prompt packing; "prose"
# spans keep the legacy character cut. Two values only — finer taxonomy is
# extraction work (#271), not a prompt-packing concern.
UNIT_ATOMIC = "atomic"
UNIT_PROSE = "prose"
_UNIT_KINDS = frozenset({UNIT_ATOMIC, UNIT_PROSE})

# Payload-size bound on persisted spans: a pathological multi-thousand-line
# block stays servable by falling back to pack-time redetection (the same
# detectors) instead of shipping megabytes of spans per point.
_MAX_STORED_SPANS = 512


@dataclass(frozen=True, slots=True)
class UnitSpan:
    """One atomic-or-prose unit range over stripped chunk text: [start, end)
    char offsets plus the cut rule. Ordered and non-overlapping per chunk."""

    start: int
    end: int
    kind: str


@dataclass(frozen=True, slots=True)
class Chunk:
    chunk_id: str
    doc_id: str
    heading_path: str
    page_start: int
    page_label: str
    chunk_type: str
    text: str
    message_ids: list[str]
    members: list[str]
    ordinal: int
    # System/user/wait-state completion codes (issue #591). Empty for
    # non-code chunks. Not part of identity.
    system_codes: list[str] = field(default_factory=list)
    # Atomic-unit spans for prompt packing (issue #368): ordered ranges
    # over the stripped chunk text. Spans always tile whole items, so every
    # retained prefix is a whole number of units and a table chunk's header
    # (its first unit) ships with any retained row. None means unknown
    # (span list capped, see _MAX_STORED_SPANS) — pack with the shared
    # fallback detector, never char slicing. () means known prose: legacy
    # character truncation still applies. Identity and the four-type
    # chunk_type vocabulary are untouched by this field.
    units: tuple[UnitSpan, ...] | None = None
    # Last physical PDF page the chunk touches, 0-based and inclusive like
    # page_start (issue #271). None only for chunks built outside
    # make_chunks; readers treat it as page_start. Not part of identity.
    page_end: int | None = None
    # The chunk's index in its document's make_chunks output (0..n-1): its place in the
    # document's reading order, across sections and pages. Not the per-section `ordinal` of the
    # chunk key, and not part of identity. None only for chunks built outside make_chunks.
    reading_position: int | None = None
    # The page number printed on the chunk's pages, a range like page_label's, read from the
    # pages (chrome.printed_page_numbers); empty unless every page of the span shows its own.
    printed_page: str = ""
    # The word weights stored as `bm25_headings` when they are not the passage's own: set by the
    # parse worker on the first passage below a heading without text (docs/ingest.md#heading-entries).
    heading_words: tuple[list[int], list[float]] | None = None


_WHITESPACE_RE = re.compile(r"\s+")


def make_chunk_id(source_rev: str, heading_path: str, page_start: int, ordinal: int) -> str:
    """Point-id contract: UUID5 of the chunk key. The key's first segment is
    the source revision (issue #361), not the printed doc_id — two revisions
    sharing a form number must mint distinct point ids, or the second
    writer's upsert silently collides with the first. The UUID5-of-key
    scheme itself never changes (only the key content did, once, in the
    361B migration). Chunk.doc_id (payload, citations, filters) is
    unaffected."""
    key = f"{source_rev}|{heading_path}|{page_start}|{ordinal}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def _clean_title(title: str) -> str:
    return _WHITESPACE_RE.sub(" ", title).strip()


def _title_key(title: str) -> str:
    return _WHITESPACE_RE.sub(" ", title).strip().casefold()


_IDENTIFIER_TITLE_RE = re.compile(r"(?=\S*\d)\S+$")  # one word that holds a digit


def _title_span(text: str, title: str, start: int = 0, alone: bool = False) -> tuple[int, int] | None:
    """Offsets (first, end) of the first lines at or after `start` that print the bookmark title:
    one line that is the title or (unless `alone`) opens with it, or the consecutive lines it
    wraps over (entries.title_lines: whitespace-collapsed, case-insensitive, whole words)."""
    lines: list[tuple[int, int]] = []
    keys: list[str] = []
    offset = above = 0
    for line in text.splitlines(keepends=True):
        if key := _title_key(line):
            above += offset < start
            lines.append((offset, offset + len(line)))
            keys.append(key)
        offset += len(line)
    found = title_lines(keys, title, above, alone=alone)
    return (lines[found[0]][0], lines[found[1] - 1][1]) if found else None


def _page_pieces(
    group: list[tuple[int, str, str]], page_text: str, unique_titles: frozenset[str]
) -> list[tuple[str, int]]:
    """The pieces of a page the kept bookmarks of `group` start on: (heading_path, start_char),
    the first one starting at its bookmark's own title line (0 when the page prints none).

    Only a bookmark whose title occurs once in the outline opens a further piece:
    a message, command or macro name is an addressable entry, while a
    recurring title ("Restrictions", "Syntax", "Examples") is a generic
    subsection label whose text stays with the entry before it. Splitting
    on those produced hundreds of tiny, byte-identical, context-free
    chunks per reference manual.

    `group` holds (level, title, heading_path) in outline order. Each later
    bookmark must be found as its own title line, in order, or the page stays
    one piece under the last bookmark (the pre-split behavior).
    A piece folds into the next one when the next bookmark is deeper (a
    same-page parent's intro stays with its first child, issue #577) or
    when it holds nothing but its own title line. Nothing is split when two
    pieces would share a heading path (the chunk key would collide).
    No other bookmark's text folds into a book's index (_INDEX_PATH), most of which is not stored.
    """
    def span(title: str, path: str, start: int = 0, alone: bool = False) -> tuple[int, int] | None:
        if path.startswith(_INDEX_PATH):
            return _index_span(page_text, title, start)
        return _title_span(page_text, title, start, alone)

    # A line of running text may open with a title such as "Trace"; only an identifier's own line
    # goes on after it ("WID101E WIDGET FULL").
    first = span(group[0][1], group[0][2], alone=_IDENTIFIER_TITLE_RE.match(group[0][1]) is None)
    last = next((path for _, _, path in reversed(group) if not path.startswith(_INDEX_PATH)), group[-1][2])
    whole = [(last, first[0] if first else 0)]
    group = [group[0], *(
        entry for before, entry in pairwise(group)
        if _title_key(entry[1]) in unique_titles or any(e[2].startswith(_INDEX_PATH) for e in (before, entry))
    )]
    spans = [first or (0, 0)]
    for _, title, path in group[1:]:
        found = span(title, path, spans[-1][1] if len(spans) > 1 else 0)
        if found is None:
            return whole
        spans.append(found)
    if len(spans) > 1 and spans[0][1] > spans[1][0]:
        spans[0] = (0, 0)  # the line belongs to a later bookmark: the page top prints no title
        if last.startswith(_INDEX_PATH):
            return whole  # one line cannot open two indexes
        whole = [(last, 0)]
        if any(path.startswith(_INDEX_PATH) for _, _, path in group):
            return whole
    pieces: list[tuple[str, int]] = []
    for idx, (level, title, path) in enumerate(group):
        start = pieces.pop()[1] if pieces and pieces[-1][0] == "" else spans[idx][0]
        if idx + 1 < len(group):
            body = page_text[spans[idx][1] : spans[idx + 1][0]]
            rest = [ln for ln in body.splitlines() if ln.strip() and _title_key(ln) != _title_key(title)]
            if not group[idx + 1][2].startswith(_INDEX_PATH) and (group[idx + 1][0] > level or not rest):
                pieces.append(("", start))
                continue
        if any(p == path for p, _ in pieces):
            return whole
        pieces.append((path, start))
    return pieces if len(pieces) > 1 else whole


def _join_heading_path(titles: list[str]) -> str:
    """`" > "`-joined heading path within HEADING_PATH_MAX_CHARS (issue
    #998): the outermost ancestors are dropped whole until it fits, so the
    leaf and its nearest ancestors stay and no element is cut mid-word."""
    parts = list(titles)
    while len(parts) > 1 and len(" > ".join(parts)) > HEADING_PATH_MAX_CHARS:
        parts.pop(0)
    return " > ".join(parts)


def _named_skip(title: str, page_1based: int, front_matter_limit: int) -> bool:
    """A heading whose section is skipped by name: always-skipped back
    matter anywhere, front matter at or before the limit."""
    return bool(SKIP_ALWAYS_RE.search(title)) or (
        bool(FRONT_MATTER_RE.search(title)) and page_1based <= front_matter_limit
    )


# The bookmarks below a book's index: one a letter, and one each for what sorts before them.
_INDEX_LETTER_RE = re.compile(r"(?:\w|numerics|numbers|symbols|special characters)$", re.IGNORECASE)
# Fewer such bookmarks are the sub-topics of an entry named INDEX as easily as a book's index.
_INDEX_LETTERS_MIN = 3
_INDEX_PATH = "\0index"  # begins no heading path: titles hold no control character
# The pages an index entry names, on a line of their own ("7", "9, 12", "xi", "3-14, B-2"). A lone
# "v" is the bullet of a list as often as a page.
_PAGE = r"(?:\d+(?:[-.]\d+)*|[ivxlcdm]+|[A-Z]{1,2}-\d+)"
_PAGES_LINE_RE = re.compile(rf"(?!v$){_PAGE}(?:\s*[,\u2013-]\s*{_PAGE})*,?$")
_LAST_NUMBER_RE = re.compile(r"\d+(?:[-.]\d+)*$")
# At least this share of an index page's lines name pages or another entry; the others are an
# entry's words, which may wrap. A full page has 0.3 to 0.6, the few lines on an index's last 0.2.
_INDEX_SHARE_MIN = 0.2
# More lines in a row than this without a page are not entries.
_INDEX_WORDS_MAX = 10


def _is_index_line(line: str) -> bool:
    words = line.split()
    return bool(_PAGES_LINE_RE.match(line) or _LAST_NUMBER_RE.match(words[-1])) or words[0].casefold() == "see"


def _reads_as_index(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return bool(lines) and sum(map(_is_index_line, lines)) >= _INDEX_SHARE_MIN * len(lines)


def _index_end(text: str) -> int:
    """Where the index surely still runs on its last page `text`: the end of the last line that names
    pages, before any sentence and any long run of lines that name none."""
    end = offset = words = 0
    for raw in text.splitlines(keepends=True):
        offset += len(raw)
        line = raw.strip()
        if not line:
            continue
        if _is_index_line(line):
            end, words = offset, 0
            continue
        words += 1
        if words > _INDEX_WORDS_MAX or line[-1] in ".:?!":
            break
    return end


def _index_span(text: str, opening: str, start: int = 0) -> tuple[int, int] | None:
    """The one line at or after `start` that prints an index's title right above its first letter
    heading (`opening` is both, one a line). A table's column head may read "Index" too."""
    want = [_title_key(part) for part in opening.split("\n")]
    lines: list[tuple[int, int, str]] = []
    offset = 0
    for line in text.splitlines(keepends=True):
        if offset >= start and line.strip():
            lines.append((offset, offset + len(line), _title_key(line)))
        offset += len(line)
    found = [(a[0], a[1]) for a, b in pairwise(lines) if [a[2], b[2]] == want]
    return found[0] if len(found) == 1 else None


def _index_letters(entries: list[tuple[int, str, int]], n: int) -> list[tuple[str, int]]:
    """The letter headings right below entry `n`, as (title, page), when it is titled as an index and
    has enough of them for a book's; else none."""
    level, title = entries[n][0], _clean_title(entries[n][1])
    if not (title.casefold().endswith("index") and SKIP_ALWAYS_RE.search(title)):
        return []
    below = takewhile(lambda e: e[0] > level and _INDEX_LETTER_RE.match(_clean_title(e[1])), entries[n + 1 :])
    letters = [(_clean_title(name), page) for _, name, page in below]
    return letters if len(letters) >= _INDEX_LETTERS_MIN else []


def _index_start(
    page_texts: list[str], title: str, page: int, letters: list[tuple[str, int]], following: int
) -> tuple[str, int] | None:
    """Where the index titled `title` on 1-based `page` starts, as (the lines that open it, page):
    at its title line; on the next page when that line is not certain, so this page stays whole;
    None when its pages do not read as an index. `following` is the page of the next heading."""
    if not 0 < page <= len(page_texts):
        return None
    opening = f"{title}\n{letters[0][0]}"
    if (span := _index_span(page_texts[page - 1], opening)) and _reads_as_index(page_texts[page - 1][span[0] :]):
        return opening, page
    if page < min(following, letters[-1][1], len(page_texts)) and _reads_as_index(page_texts[page]):
        return "", page + 1
    return None


def _split_index(
    section: Section, page_texts: list[str], path: str, letters: list[tuple[str, int]]
) -> tuple[list[Section], list[int]]:
    """The parts of a book's index section that are stored, under `path`, and the 0-based pages with
    text that is not. Left out is only what reads as the index: up to the page of the last letter
    heading by its lines, after it also by going on with that letter. In doubt the text is stored."""
    letter, last = letters[-1][0][0].casefold(), letters[-1][1] - 1
    bodies: list[tuple[int, int, str]] = []  # page, offset and text of each page that holds any
    for page in range(section.page_start, min(section.page_end, len(page_texts))):
        text = page_texts[page][: section.end_char if page == section.page_end - 1 else None]
        start = section.start_char if page == section.page_start else 0
        if text[start:].strip():
            bodies.append((page, start, text[start:]))
    listed: list[bool] = []
    for page, _, text in bodies:
        goes_on = page <= last or (listed[-1:] == [True] and text.lstrip()[0].casefold() == letter)
        listed.append(goes_on and _reads_as_index(text))
    parts: list[Section] = []
    left_out: list[int] = []
    part: Section | None = None  # the stored part that runs to the section's end so far
    name = _title_key(path.rsplit(" > ", 1)[-1])
    for n, (page, start, text) in enumerate(bodies):
        cut = 0
        if listed[n]:
            cut = len(text) if listed[n + 1 : n + 2] == [True] else _index_end(text)
            if all(_title_key(line) in ("", name) for line in text[cut:].splitlines()):
                cut = len(text)  # nothing but the index's name at the page's foot
        if cut:
            left_out.append(page)
            if part is not None:
                parts.append(replace(part, page_end=bodies[n - 1][0] + 1, end_char=None))
                part = None
        if part is None and cut < len(text):
            part = Section(path, page, section.page_end, start + cut, section.end_char, leaf="")
    return ([*parts, part] if part is not None else parts), left_out


def _leading_sections(
    parsed: ParsedDoc,
    entries: list[tuple[int, str, int]],
    first_kept: int,
    front_matter_limit: int,
) -> list[Section]:
    """Sections under the document title for the pages before the first
    kept entry (issue #1001). No kept section covers them, so they used to
    be dropped whole: one late bookmark lost the body before it. A page is
    skipped only when it is inside the front-matter limit and the entry it
    falls under is skipped by name; un-bookmarked pages (covers, a partial
    or shifted outline) and pages under an empty title are body."""
    sections: list[Section] = []
    run_start: int | None = None
    owner: tuple[str, int] | None = None
    nxt = 0
    for page in range(first_kept + 1):
        while nxt < len(entries) and entries[nxt][2] <= page + 1:
            owner = (_clean_title(entries[nxt][1]), entries[nxt][2])
            nxt += 1
        skipped = (
            page < front_matter_limit
            and owner is not None
            and _named_skip(owner[0], owner[1], front_matter_limit)
        )
        if page < first_kept and not skipped:
            run_start = page if run_start is None else run_start
        elif run_start is not None:
            sections.append(Section(heading_path=parsed.title, page_start=run_start, page_end=page))
            run_start = None
    return sections


def outline_sections(parsed: ParsedDoc, page_texts: list[str] | None = None) -> list[Section]:
    return _read_outline(parsed, page_texts)[0]


def index_pages_left_out(parsed: ParsedDoc, page_texts: list[str]) -> tuple[int, ...]:
    """The 1-based pages whose text, all or part of it, `make_chunks` leaves out as a book's index."""
    return tuple(page + 1 for page in _read_outline(parsed, page_texts)[1])


def _read_outline(parsed: ParsedDoc, page_texts: list[str] | None) -> tuple[list[Section], list[int]]:
    """The document's sections, and the 0-based pages with text left out as a book's index."""
    if not parsed.toc:
        return [Section(heading_path=parsed.title, page_start=0, page_end=parsed.page_count)], []

    front_matter_limit = max(
        FRONT_MATTER_MIN_PAGES, int(FRONT_MATTER_FRACTION * parsed.page_count)
    )
    # Page only: sorted() is stable, so bookmarks sharing a page keep outline
    # (reading) order and the heading stack names their real ancestors.
    order = sorted(range(len(parsed.toc)), key=lambda i: parsed.toc[i][2])
    entries = [parsed.toc[i] for i in order]

    # Issue #577: skipped headings (empty, SKIP_ALWAYS, front matter) produce
    # no section, so they must not bound a kept section either — otherwise a
    # skipped child cuts off its parent and those pages are never chunked.
    # Filter once with the same rules as the main loop, then bound each kept
    # section at the next kept entry of any level.
    kept: list[tuple[int, str, int]] = []
    # Per kept entry: its title when the owner stored it whole (ParsedDoc.toc_cut), else "".
    kept_leaf: list[str] = []
    # The titles skipped by name on each page (0-based): the section before ends above them too.
    skipped_on: dict[int, list[str]] = {}
    # A book's index bounds the section before it like a kept entry; its letter headings go. Per
    # kept entry that is one: its title and letter headings.
    index_at: dict[int, tuple[str, list[tuple[str, int]]]] = {}
    index_until = 0
    for n, (position, (level, raw_title, page_1based)) in enumerate(zip(order, entries, strict=True)):
        title = _clean_title(raw_title)
        if n < index_until:
            continue
        # The author's sections in a text document are never a book's index.
        if page_texts and not parsed.text_kind and (letters := _index_letters(entries, n)):
            after = n + 1 + len(letters)
            following = entries[after][2] if after < len(entries) else parsed.page_count + 1
            # Two indexes that start on one page are not told apart: the second is no index then.
            again = len(kept) - 1 in index_at and kept[-1][2] >= page_1based
            if not again and (opened := _index_start(page_texts, title, page_1based, letters, following)):
                index_at[len(kept)] = (title, letters)
                kept.append((level, *opened))
                kept_leaf.append("")
                index_until = after
                continue
        if not title or _named_skip(title, page_1based, front_matter_limit):
            skipped_on.setdefault(page_1based - 1, []).append(title)
            continue
        kept.append((level, title, page_1based))
        kept_leaf.append("" if position in parsed.toc_cut else title)

    title_counts = Counter(_title_key(title) for _, title, _ in kept)
    unique_titles = frozenset(key for key, n in title_counts.items() if n == 1)
    sections: list[Section] = []
    stack: list[tuple[int, str]] = []
    # Kept bookmarks starting on the current page, in outline order. Before
    # sub-page splitting, every one but the last had an empty page range
    # and was dropped, so a page of several messages was filed under the
    # last message's heading. With the page text available, the page is
    # split at each later bookmark's own title line instead.
    group: list[tuple[int, str, str]] = []
    # The leaf of each heading path in the group; a path met with two different leaves reads as cut.
    leaf_of: dict[str, str] = {}
    first_kept = min(parsed.page_count, max(0, kept[0][2] - 1)) if kept else parsed.page_count
    sections.extend(_leading_sections(parsed, entries, first_kept, front_matter_limit))

    indexes: dict[str, tuple[str, list[tuple[str, int]]]] = {}
    for idx, (level, title, page_1based) in enumerate(kept):

        if idx in index_at:
            heading_path = f"{_INDEX_PATH}{idx}"
            name, letters = index_at[idx]
            indexes[heading_path] = (_join_heading_path([*(t for above, t in stack if above < level), name]), letters)
        else:
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            heading_path = _join_heading_path([t for _, t in stack])
        group.append((level, title, heading_path))
        leaf = kept_leaf[idx]
        leaf_of[heading_path] = leaf if leaf_of.get(heading_path, leaf) == leaf else ""

        start = max(0, page_1based - 1)
        end = parsed.page_count
        for _, _, nxt_page in kept[idx + 1 :]:
            end = max(start, nxt_page - 1)
            break

        if end > start:
            pieces = [(heading_path, 0)]
            if page_texts is not None and start < len(page_texts):
                pieces = _page_pieces(group, page_texts[start], unique_titles)
                top = pieces[0][1]
                for name in skipped_on.get(start, ()) if pieces[0][0] not in indexes else ():
                    # Text under a skipped title stays with this page's first piece, never with
                    # an index.
                    if found := _title_span(page_texts[start][:top], name, alone=True):
                        top = found[0]
                pieces[0] = (pieces[0][0], top)
                if top:
                    # The text above the first title is the end of the section before it. It stays
                    # with this page's first piece when no section reaches the page, or when that
                    # section's heading path heads a piece here (the chunk key would collide).
                    before = sections[-1] if sections else None
                    if (
                        before is not None
                        and before.page_end == start
                        and page_texts[start][:top].strip()
                        and all(path != before.heading_path for path, _ in pieces)
                    ):
                        sections[-1] = replace(before, page_end=start + 1, end_char=top)
                    elif pieces[0][0] in indexes:
                        sections.append(Section(parsed.title, start, start + 1, 0, top))
                    else:
                        pieces[0] = (pieces[0][0], 0)
            for (path, first), (_, nxt) in pairwise(pieces):
                sections.append(Section(path, start, start + 1, first, nxt, leaf=leaf_of[path]))
            path, first = pieces[-1]
            sections.append(Section(path, start, end, first, leaf=leaf_of[path]))
            group = []
            leaf_of = {}

    stored: list[Section] = []
    left_out: list[int] = []
    for section in sections:
        parts = [section]
        if section.heading_path in indexes and page_texts is not None:
            parts, pages = _split_index(section, page_texts, *indexes[section.heading_path])
            left_out += pages
            if parts and stored and stored[-1].heading_path == parts[0].heading_path and stored[-1].page_end > parts[0].page_start:
                # Two indexes of one name meet on a page: one part of it, or the chunk keys collide.
                stored[-1] = replace(stored[-1], page_end=parts[0].page_end, end_char=parts.pop(0).end_char)
        stored += parts
    return stored, left_out


def _split_jcl_statements(text: str) -> list[str]:
    """Group JCL cards into statements on lstripped lines (see the column
    note above): `^//\\S` and one-space unnamed ops (`// EXEC`) open one;
    `^//\\s{2,}` continues the open statement. A bare `//` line whose next
    line carries a parameter (`=`, not blank, not `/`-starting) is an
    extraction-wrapped card (`//` + newline + `ASMBLR=...`, seen in real IBM
    manuals) and rejoins into the true card; without the `=` guard a null
    statement followed by prose or SYSIN data would glue into a phantom
    card, so those stay split. Non-card lines (in-stream SYSIN data, the
    `/*` delimiter) become single-line units of their own: gluing a 20k
    SYSIN block onto its `DD *` card would make one giant atom that no
    window can hold — data lines split between lines, only `//` cards stay
    continuation-atomic."""
    statements: list[str] = []
    current: list[str] = []
    lines = text.splitlines()
    joined: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        nxt_stripped = nxt.lstrip()
        if (
            line.strip() == "//"
            and "=" in nxt
            and nxt.strip()
            and not nxt_stripped.startswith("/")
        ):
            joined.append("//" + nxt_stripped)
            i += 2
        else:
            joined.append(line)
            i += 1
    for line in joined:
        nospace = line.lstrip()
        if _JCL_STMT_START_RE.match(nospace) or _JCL_UNNAMED_RE.match(nospace):
            if current:
                statements.append("\n".join(current))
            current = [line]
        elif _JCL_CARD_RE.match(nospace):
            if not current:
                current = [line]
            else:
                current.append(line)
        else:
            if current:
                statements.append("\n".join(current))
                current = []
            if line.strip():
                statements.append(line)
    if current:
        statements.append("\n".join(current))
    return [s for s in (stmt.rstrip() for stmt in statements) if s.strip()]


def _split_rexx_statements(text: str) -> list[str]:
    """Split a REXX region on `;` and line ends, but never inside `/* */`
    comments (which nest per TSO/E), string literals (with `''` escape
    handling), or before a `,` line-continuation. Comment state tracks
    across lines, and an unterminated comment swallows to the end: fail-safe
    toward fewer, larger statements. A string literal ends at its line end,
    as REXX literals cannot span lines, so a quote left open (an apostrophe
    in a word) never swallows the rest of the region."""
    statements: list[str] = []
    cur: list[str] = []
    in_comment = 0
    quote: str | None = None
    for line in text.splitlines():
        i, n = 0, len(line)
        while i < n:
            two = line[i : i + 2]
            if in_comment:
                if two == "*/":
                    cur.append("*/")
                    i += 2
                    in_comment -= 1
                elif two == "/*":
                    # TSO/E nests block comments: only the matching close
                    # exits, so a `;` inside the outer comment never splits.
                    cur.append("/*")
                    i += 2
                    in_comment += 1
                else:
                    cur.append(line[i])
                    i += 1
            elif quote is not None:
                cur.append(line[i])
                i += 1
                if line[i - 1] == quote:
                    if line[i : i + 1] == quote:
                        cur.append(quote)
                        i += 1
                    else:
                        quote = None
            elif two == "/*":
                cur.append("/*")
                i += 2
                in_comment = 1
            elif line[i] in "\"'":
                quote = line[i]
                cur.append(line[i])
                i += 1
            elif line[i] == ";":
                cur.append(";")
                i += 1
                statements.append("".join(cur))
                cur = []
            else:
                cur.append(line[i])
                i += 1
        quote = None  # a REXX literal never continues past its line end
        if not in_comment:
            joined = "".join(cur)
            if joined.strip().endswith(","):
                cur.append("\n")
            elif joined.strip():
                statements.append(joined)
                cur = []
        else:
            cur.append("\n")
    tail = "".join(cur)
    if tail.strip():
        statements.append(tail)
    return [s.rstrip() for s in statements if s.strip()]


def _mixed_jcl_items(para: str) -> list[tuple[str, bool]]:
    """Split a mixed prose+JCL paragraph (issue #216): runs of `//` cards
    expand to atomic JCL statements, prose runs stay single blobs with
    original newlines. Fewer than _MIXED_JCL_MIN_STARTS statement-starts
    passes the paragraph through untouched (byte-identical prose path)."""
    lstripped = [line.lstrip() for line in para.splitlines()]
    starts = sum(
        1
        for line in lstripped
        if _JCL_STMT_START_RE.match(line) or _JCL_UNNAMED_RE.match(line)
    )
    if starts < _MIXED_JCL_MIN_STARTS:
        return [(para, False)]
    items: list[tuple[str, bool]] = []
    run: list[str] = []
    prose: list[str] = []

    def flush_prose() -> None:
        if prose:
            items.append(("\n".join(prose), False))
            prose.clear()

    for line in para.splitlines():
        if _JCL_CARD_RE.match(line.lstrip()):
            flush_prose()
            run.append(line)
        else:
            if run:
                items.extend((s, True) for s in _split_jcl_statements("\n".join(run)))
                run.clear()
            prose.append(line)
    if run:
        items.extend((s, True) for s in _split_jcl_statements("\n".join(run)))
    flush_prose()
    return [(t, a) for (t, a) in items if t.strip()] or [(para, False)]


def _block_span(items: list[tuple[int, str, bool]]) -> tuple[int, int]:
    """Min/max page over the items composing one block (issue #216: chunk
    labels span every page a block touches, not just its first page)."""
    pages = [p for (p, _, _) in items]
    return (min(pages), max(pages))


def _code_statements(text: str) -> list[str] | None:
    """Statement units for a code region, or None for the prose path.
    Console blocks split between lines; JCL/REXX split at statement
    boundaries. Empty results fall back to prose (never an empty expansion).
    """
    return _region_statements(text)[1]


def _region_statements(text: str) -> tuple[str | None, list[str] | None]:
    """`_code_statements` with the region's kind (`detect_code_region`) beside it."""
    kind = detect_code_region(text)
    if kind is None:
        return None, None
    if kind == "jcl":
        statements = _split_jcl_statements(text)
    elif kind == "rexx":
        statements = _split_rexx_statements(text)
    else:
        statements = [line for line in text.splitlines() if line.strip()]
    return kind, statements or None


def _join_items(
    items: list[tuple[int, str, bool]], breaks: frozenset[int] = frozenset()
) -> tuple[str, list[int]]:
    """Join accumulated items: adjacent atomic (code-statement) items share
    a single newline so listings keep their shape and exact-card sparse
    matches are not diluted by blank lines; every other boundary keeps the
    historical double newline, as does the boundary before a position in
    `breaks` (a bar table's first row keeps the blank line that ends the one
    before it). Returns the text plus each item's start offset (for the
    overlap walk). Prose-only currents join exactly as before, byte for byte."""
    parts: list[str] = []
    offsets: list[int] = []
    pos = 0
    for idx, (_, text, atomic) in enumerate(items):
        if idx:
            sep = "\n" if (atomic and items[idx - 1][2] and idx not in breaks) else "\n\n"
            parts.append(sep)
            pos += len(sep)
        offsets.append(pos)
        parts.append(text)
        pos += len(text)
    return "".join(parts), offsets


def _overlap_seed(
    items: list[tuple[int, str, bool]], joined: str, offsets: list[int]
) -> list[tuple[int, str, bool]]:
    """Overlap seed for the next accumulation: the last SPLIT_OVERLAP_CHARS of the block, from
    the first word start at or after that tail's start (at most one partial word, and the blanks
    after it, leave it; a tail holding no word start stays as it is), unless that tail would cut
    inside an atomic (code) statement — then back off to whole trailing items, possibly empty."""
    tail_start = len(joined) - SPLIT_OVERLAP_CHARS
    if tail_start <= 0:
        return [(items[-1][0], joined, False)]
    for idx, (page_idx, text, atomic) in enumerate(items):
        if offsets[idx] <= tail_start < offsets[idx] + len(text) and atomic and tail_start > offsets[idx]:
            return [(p, t, a) for (p, t, a) in items[idx + 1 :]]
    start = tail_start
    if not joined[start - 1].isspace():
        while start < len(joined) and not joined[start].isspace():
            start += 1
    while start < len(joined) and joined[start].isspace():
        start += 1
    if start == len(joined):
        start = tail_start
    return [(items[-1][0], joined[start:], False)]


def _item_spans(
    items: list[tuple[int, str, bool]], offsets: list[int]
) -> tuple[UnitSpan, ...]:
    """Unit spans for one joined block (issue #368): each item's range from
    the join offsets, kinded by the item's atomic flag. Spans tile whole
    items, so any prefix cut at a span end keeps whole units only."""
    return tuple(
        UnitSpan(
            start=offsets[idx],
            end=offsets[idx] + len(text),
            kind=UNIT_ATOMIC if atomic else UNIT_PROSE,
        )
        for idx, (_, text, atomic) in enumerate(items)
    )


def _locate_parts(
    stripped: str, parts: list[tuple[str, str]]
) -> tuple[UnitSpan, ...] | None:
    """Locate ordered (part, kind) substrings as spans over `stripped`.
    None when a part is not found in order (defensive: the caller falls
    back to legacy char treatment rather than inventing boundaries)."""
    spans: list[UnitSpan] = []
    cursor = 0
    for part, kind in parts:
        pos = stripped.find(part, cursor)
        if pos < 0:
            return None
        spans.append(UnitSpan(start=pos, end=pos + len(part), kind=kind))
        cursor = pos + len(part)
    return tuple(spans)


def units_for_text(text: str) -> tuple[UnitSpan, ...]:
    """Pack-time fallback detector for legacy points without persisted spans
    (issue #368): the SAME splitters the chunker uses, run on the stripped
    hit text, so no second divergent parser exists. () means prose (legacy
    char rules) or an unlocatable layout (defensive legacy, never invented
    boundaries). Persisted spans always win when present."""
    stripped = text.strip()
    if not stripped:
        return ()
    statements = None if is_bar_block(stripped) else _code_statements(stripped)
    if statements:
        return _locate_parts(stripped, [(s, UNIT_ATOMIC) for s in statements]) or ()
    if detect_table_region(stripped):
        rows = _nonblank_lines(stripped)
        return _locate_parts(stripped, [(r, UNIT_ATOMIC) for r in rows]) or ()
    items = _mixed_jcl_items(stripped)
    if len(items) > 1 or items[0][1]:
        located = _locate_parts(
            stripped, [(t, UNIT_ATOMIC if a else UNIT_PROSE) for (t, a) in items]
        )
        return located or ()
    return ()


def _line_spans(piece: str) -> tuple[UnitSpan, ...]:
    """One atomic span per line of a cut piece, over the piece's stripped text (the form the
    packer reads), so packing keeps or drops whole lines (cards), never part of one."""
    lead = len(piece) - len(piece.lstrip())
    limit = len(piece.strip())
    spans: list[UnitSpan] = []
    offset = 0
    for line in piece.split("\n"):
        start, end = max(0, offset - lead), min(limit, offset + len(line) - lead)
        if end > start:
            spans.append(UnitSpan(start, end, UNIT_ATOMIC))
        offset += len(line) + 1
    return tuple(spans)


# Where a line longer than the cap may be cut when no blank is near: after one of these.
_LINE_CUT_DELIMITERS = ",;)(=|"


def _cut_index(text: str, low: int, high: int, line_ends: bool) -> int:
    """Where to cut `text` within the window [low, high): with `line_ends`, after its last line
    end; else at the end of its last run of blanks; else after the last of
    `_LINE_CUT_DELIMITERS` (a JCL operand, a REXX clause, a bar cell); else at `high` (a run with
    none of them, such as a hex string)."""
    window = text[low:high]
    line_end = window.rfind("\n") if line_ends else -1
    if line_end >= 0:
        return low + line_end + 1
    blank = None
    for blank in _WHITESPACE_RE.finditer(window):
        pass
    if blank is not None:
        return low + blank.end()
    delimiter = max(window.rfind(d) for d in _LINE_CUT_DELIMITERS)
    return low + delimiter + 1 if delimiter >= 0 else high


def _cut_line(line: str, line_ends: bool = False) -> list[str]:
    """A line (with `line_ends`, a prose paragraph) longer than SECTION_MAX_CHARS in pieces of at
    most SECTION_MAX_CHARS, in order and together the text, each cut by `_cut_index` in the second
    half of the window: with `line_ends` (an oversize prose paragraph) at a line end first, so no
    line is cut in two when one ends there."""
    pieces: list[str] = []
    start = 0
    while len(line) - start > SECTION_MAX_CHARS:
        cut = _cut_index(line, start + SECTION_MAX_CHARS // 2, start + SECTION_MAX_CHARS, line_ends)
        pieces.append(line[start:cut])
        start = cut
    pieces.append(line[start:])
    return pieces


def _nfc_bytes(text: str) -> int:
    return len(unicodedata.normalize("NFC", text).encode("utf-8"))


def _cap_input_bytes(
    blocks: list[tuple[int, int, str, tuple[UnitSpan, ...]]], prefix_bytes: int
) -> list[tuple[int, int, str, tuple[UnitSpan, ...]]]:
    """Blocks whose dense embed input (`prefix_bytes` of header, title and heading path, then the
    body) is at most EMBED_INPUT_MAX_BYTES once NFC normalized, as the embedder's tokenizer reads
    it. A body that would pass it (pointed Hebrew, presentation forms, long titles and headings)
    is cut at a character boundary by `_cut_index` in the second half of the longest prefix that
    fits, line end first, and never between a letter and its marks unless a run of marks fills
    that half; the pieces keep the block's
    pages and the parts of its spans they hold. Text a byte-level tokenizer reads takes at most
    one token a byte, so such an input fits an 8,192-token window with its end token. Labels too
    long for any body leave the body whole: the input goes to the endpoint whole, unless the
    ingest's input bound (`embed_max_input_chars`, off by default) refuses it first."""
    budget = EMBED_INPUT_MAX_BYTES - prefix_bytes
    capped: list[tuple[int, int, str, tuple[UnitSpan, ...]]] = []
    for page_start, page_end, text, spans in blocks:
        if _nfc_bytes(text) <= budget:
            capped.append((page_start, page_end, text, spans))
            continue
        cuts: list[tuple[int, int]] = []
        start = 0
        while _nfc_bytes(text[start:]) > budget:
            # The longest prefix that fits, measured on the substring itself: the NFC form of a
            # run is not the sum of its characters' (marks compose with and reorder around their
            # neighbours), so every size here is of the text as it is cut. text[start:end] fits;
            # text[start:over] does not.
            end, over = start, len(text)
            while over - end > 1:
                mid = (end + over) // 2
                end, over = (mid, over) if _nfc_bytes(text[start:mid]) <= budget else (end, mid)
            if end == start:
                # Not one character fits beside the labels (only labels given on the command line
                # are unbounded): the rest stays whole.
                break
            low = start + (end - start) // 2
            cut = _cut_index(text, low, end, line_ends=True)
            # A mark stays with its letter: the cut backs off over marks within the window's
            # second half; a run of marks that fills it is cut where the window put the cut. A
            # shorter prefix never takes more bytes, so the cut fits.
            back = cut
            while back - 1 > low and unicodedata.combining(text[back]):
                back -= 1
            if not unicodedata.combining(text[back]):
                cut = back
            cuts.append((start, cut))
            start = cut
        cuts.append((start, len(text)))
        for a, b in cuts:
            piece = text[a:b]
            lead = len(piece) - len(piece.lstrip())
            body = piece.strip()
            if not body:
                continue
            offset = a + lead
            kept = tuple(
                UnitSpan(max(s.start, offset) - offset, min(s.end, offset + len(body)) - offset, s.kind)
                for s in spans
                if min(s.end, offset + len(body)) > max(s.start, offset)
            )
            capped.append((page_start, page_end, body, kept))
    return capped


def _cut_atomic(text: str, carry_first: bool) -> list[tuple[str, tuple[UnitSpan, ...]]]:
    """Pieces of an atomic item longer than SECTION_MAX_CHARS, each at most SECTION_MAX_CHARS,
    cut between lines and never inside one: a JCL statement at card ends, a REXX statement at
    line ends. With `carry_first` (a JCL statement) each piece after the first opens with a copy
    of the statement's first card, which names the statement (`//STEPLIB DD`, `//STEP01
    EXEC`), when that card is at most a quarter of the cap and fits beside the piece's first
    line; the copy is the only text a piece repeats. Every piece stores one atomic span per line,
    the carried card first; past _MAX_STORED_SPANS packing redetects instead (`_stored_spans`).
    A line longer than the cap is cut by `_cut_line` into pieces of its own, which store no spans:
    like an oversize prose slice, a piece of a line is no whole unit."""
    lines = text.split("\n")
    head = lines[0]
    carry = carry_first and len(head) <= SECTION_MAX_CHARS // 4
    pieces: list[tuple[str, tuple[UnitSpan, ...]]] = []
    current: list[str] = []
    size = 0

    def flush() -> None:
        nonlocal current, size
        if current:
            piece = "\n".join(current)
            pieces.append((piece, _line_spans(piece)))
        current, size = [], 0

    for n, line in enumerate(lines):
        if len(line) > SECTION_MAX_CHARS:
            flush()
            pieces.extend((piece, ()) for piece in _cut_line(line))
            continue
        if current and size + 1 + len(line) > SECTION_MAX_CHARS:
            flush()
        if not current and n and pieces and carry and len(head) + 1 + len(line) <= SECTION_MAX_CHARS:
            current, size = [head], len(head)
        size += len(line) + (1 if current else 0)
        current.append(line)
    flush()
    return pieces


def _build_blocks(
    paras: list[tuple[int, str]],
    code_section: bool = True,
    fresh: list[int] | None = None,
) -> list[tuple[int, int, str, tuple[UnitSpan, ...]]]:
    """Split paragraphs into capped blocks with page spans AND unit spans.

    Returns (page_start, page_end, text, spans): the page span covers every
    page the block's items touch (issue #216); spans tile the block's items
    in join order (issue #368). Oversize prose slices carry () — their
    interior was char-cut at ingest, so no whole-unit claim is possible.
    Code entries split only in a code section (see _is_code_section): bare
    numbers in a dump listing or a table are not entries. `fresh` takes, per block, how many
    of its non-blank characters no earlier block holds: overlaps and carried headers are not
    counted, so the counts of a section add up to its text (see _entry_marks).
    """
    blocks: list[tuple[int, int, str, tuple[UnitSpan, ...]]] = []
    fresh = [] if fresh is None else fresh
    stored = -1  # the last item an earlier block holds whole
    # Expand structured paragraphs into atomic items; prose passes through
    # untouched. Item shape: (page_idx, text, atomic).
    items: list[tuple[int, str, bool]] = []
    # Tables with a header row (_table_headers): row item -> table (its header's item), table ->
    # header row, and the item of each bar paragraph's first row.
    table_of: dict[int, int] = {}
    header_of: dict[int, str] = {}
    para_start: set[int] = set()
    # Items that are table rows: a row within SECTION_MAX_CHARS is never cut; a longer one is.
    row_items: set[int] = set()
    # Items that are JCL statements: a piece after the first of a cut one carries its first card.
    jcl_items: set[int] = set()
    dd_data_open = False
    for page_idx, para in paras:
        # A paragraph of bar rows is a table before any code rule; a bar row standing alone in its
        # paragraph (a blank line ends a table) takes the column rule only and is otherwise chunked
        # as any paragraph, except that a code rule claims it as one row, never cut.
        lone_bar = len(lines := _nonblank_lines(para)) == 1 and is_bar_row(lines[0])
        bar_table = is_bar_block(para) and not lone_bar
        if lone_bar:
            table_region = detect_code_region(para) is None and is_table_block(para, bar_rows=False)
        else:
            table_region = detect_table_region(para)
        region, statements = (None, None) if bar_table else _region_statements(para)
        if lone_bar and statements:
            statements = [para.strip()]
            row_items.add(len(items))
        if statements:
            if region == "jcl":
                jcl_items.update(range(len(items), len(items) + len(statements)))
            items.extend((page_idx, statement, True) for statement in statements)
            dd_data_open = _is_dd_data_para(para)
        elif not bar_table and code_section and (code_items := _code_entries(para)) is not None:
            items.extend((page_idx, text, atomic) for text, atomic in code_items)
            dd_data_open = False
        elif table_region:
            # Table rows are atomic like code statements: overflow splits
            # at row boundaries and the overlap backs off to whole rows.
            # One line is one row (wrapped-row detection is unreliable);
            # separator/dash lines stay glued by accumulation.
            rows = _nonblank_lines(para)
            _table_headers(rows, len(items), table_of, header_of)
            if bar_table:
                para_start.add(len(items))
            row_items.update(range(len(items), len(items) + len(rows)))
            items.extend((page_idx, line, True) for line in rows)
            dd_data_open = False
        elif dd_data_open and _nonblank_lines(para):
            data_lines = _nonblank_lines(para)
            if any(_SENTENCE_END_RE.search(line) for line in data_lines):
                # Prose explanation after the SYSIN block: the adjacency
                # chain ends here (status-quo prose path for this para).
                items.append((page_idx, para, False))
                dd_data_open = False
            else:
                # SYSIN data adjacency (issue #216): records following a
                # DD */DATA card split between lines, never mid-record —
                # even across page/paragraph boundaries.
                items.extend((page_idx, line, True) for line in data_lines)
        else:
            for t, a in _mixed_jcl_items(para):
                if a:
                    jcl_items.add(len(items))
                items.append((page_idx, t, a))
            dd_data_open = False
    current: list[tuple[int, str, bool]] = []
    # The item index of each entry of `current`; None for an overlap fragment or a carried header.
    current_ix: list[int | None] = []
    current_len = 0

    def breaks(ix: list[int | None]) -> frozenset[int]:
        return frozenset(pos for pos, i in enumerate(ix) if pos and i in para_start)

    def count_fresh() -> None:
        nonlocal stored
        new = [i for i in current_ix if i is not None and i > stored]
        fresh.append(sum(nonblank(items[i][1]) for i in new))
        stored = max(new, default=stored)

    for index, (page_idx, text, atomic) in enumerate(items):
        if len(text) > SECTION_MAX_CHARS:
            if current:
                joined, offsets = _join_items(current, breaks(current_ix))
                span = _block_span(current)
                blocks.append((span[0], span[1], joined, _item_spans(current, offsets)))
                count_fresh()
                current, current_ix, current_len = [], [], 0
            stored = index
            if atomic and index not in row_items:
                # A statement longer than the section cap is cut between its lines, a line longer
                # than the cap at a blank or a delimiter (_cut_atomic); the overlap chain restarts
                # after it rather than seeding from a piece.
                whole_item, done = "".join(text.split()), 0
                for piece, spans in _cut_atomic(text, index in jcl_items):
                    blocks.append((page_idx, page_idx, piece, spans))
                    letters = "".join(piece.split())
                    if not whole_item.startswith(letters, done):  # opens with the statement's first card
                        letters = "".join(piece.partition("\n")[2].split())
                    fresh.append(len(letters))
                    done += len(letters)
            else:
                # Prose over the cap is cut at its last line end in each window, else as a line is,
                # a remainder under the overlap joining the piece before it;
                # a table row over the cap is cut as a line is (_cut_line): a whole row over the
                # packing cap could never reach an answer. Each piece of a data row opens with its
                # table's header when the two fit the overlap-seeded bound.
                table = table_of.get(index)
                header = header_of[table] if table is not None and table != index else None
                parts = _cut_line(text, line_ends=index not in row_items)
                if index not in row_items and header is None and len(parts) > 1 and len(parts[-1]) < SPLIT_OVERLAP_CHARS:
                    # A remainder shorter than the overlap joins the piece before it (at most
                    # SECTION_MAX_CHARS + 399) rather than standing alone as a fragment.
                    parts[-2:] = [parts[-2] + parts[-1]]
                for piece in parts:
                    fresh.append(nonblank(piece))
                    if header is not None and len(header) + 1 + len(piece) <= SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS:
                        piece = f"{header}\n{piece}"
                    blocks.append((page_idx, page_idx, piece, ()))
            continue
        if current_len + len(text) > SECTION_MAX_CHARS and current:
            joined, offsets = _join_items(current, breaks(current_ix))
            seed = _overlap_seed(current, joined, offsets)
            # A backoff seed is whole trailing items; a blind tail is a fragment of none, unless it
            # starts on (or in the separator before) a row of a table with a header: then it is
            # that row and the items after it.
            whole = seed == current[len(current) - len(seed):]
            seed_ix = current_ix[len(current_ix) - len(seed):] if whole else [None] * len(seed)
            if not whole:
                tail_start = len(joined) - len(seed[0][1])
                first = next((n for n, off in enumerate(offsets) if off >= tail_start), None)
                if first is not None and offsets[first] - tail_start <= 2 and current_ix[first] in table_of:
                    seed, seed_ix = current[first:], current_ix[first:]
            # The overlap never opens a block with rows of a table this item is not part of.
            while seed and (lead := seed_ix[0]) is not None and lead in table_of and table_of[lead] != table_of.get(index):
                seed, seed_ix = seed[1:], seed_ix[1:]
            if seed and (seed == current or (len(seed) == 1 and seed[0][1] == joined)):
                # The seed is the whole block (a block no longer than the overlap): stored alone it
                # would be stored again, whole, as the next block's opening. It takes the item
                # instead (at most 400 + 2 + 3,500 chars). A table whose rows the seed drops keeps
                # its own block.
                current.append((page_idx, text, atomic))
                current_ix.append(index)
                current_len += len(text) + 2
                continue
            span = _block_span(current)
            blocks.append((span[0], span[1], joined, _item_spans(current, offsets)))
            count_fresh()
            if len(seed) == 1 and not seed[0][2]:
                # Historical blind-tail seed: exact legacy accounting.
                current = [seed[0], (page_idx, text, atomic)]
                current_len = len(seed[0][1]) + len(text) + 2
            else:
                # Code backoff seed (possibly empty): quirk-consistent.
                current = [*seed, (page_idx, text, atomic)]
                current_len = sum(len(t) for _, t, _ in current) + 2 * len(current)
            current_ix = [*seed_ix, index]
        else:
            current.append((page_idx, text, atomic))
            current_ix.append(index)
            current_len += len(text) + 2
            if len(current) > 1:
                continue
            # A row after an oversize row emitted alone opens a block of its own.
        # A block that opens on a data row of a table with a header opens with that header.
        opener = current_ix[0] if current_ix[0] is not None else index
        table = table_of.get(opener)
        if table is not None and table != opener:
            current, current_ix, current_len = _with_header(
                current, current_ix, current_len, header_of[table], breaks
            )

    if current:
        joined, offsets = _join_items(current, breaks(current_ix))
        span = _block_span(current)
        blocks.append((span[0], span[1], joined, _item_spans(current, offsets)))
        count_fresh()
    return blocks


def _table_headers(
    rows: list[str], start: int, table_of: dict[int, int], header_of: dict[int, str]
) -> None:
    """Record the tables with a header row among a table paragraph's rows, `rows`, the first of
    them item `start`: `table_of` maps each row's item to its table's (its header's) item and
    `header_of` that item to the header row.

    A blank line ends a table: nothing joins across paragraphs. Consecutive bar rows
    (classify.is_bar_row) are one table whose header is its first row, as the Word tool and
    Markdown write it; a run of one row (the tool writes a step table one row per paragraph)
    has no data under its header and is not recorded. A column table's header is its first row
    when that row names table headings (classify.is_heading_row: the row the PDF extractor
    admits a table under), and its table is the whole paragraph. Any other table has no header:
    nothing is carried."""
    if not is_bar_row(rows[0]) and is_heading_row(rows[0]):
        header_of[start] = rows[0]
        table_of.update((start + offset, start) for offset in range(len(rows)))
        return
    run: list[int] = []
    for offset, row in enumerate([*rows, ""]):
        if is_bar_row(row):
            run.append(start + offset)
            continue
        if len(run) > 1:
            header_of[run[0]] = rows[run[0] - start]
            table_of.update((item, run[0]) for item in run)
        run = []


def _with_header(
    current: list[tuple[int, str, bool]],
    current_ix: list[int | None],
    current_len: int,
    header: str,
    breaks: Callable[[list[int | None]], frozenset[int]],
) -> tuple[list[tuple[int, str, bool]], list[int | None], int]:
    """A block that opens inside a table opens with the table's header row, unless one of its
    lines already is that row. Its page is the next item's, so the block's pages and key stay the
    rows' own. When the header and the overlap seed would pass the overlap-seeded bound
    (SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS), the seed goes; when the header and the row alone
    would, the block stays as it was."""
    if any(header in text.split("\n") for _, text, _ in current):
        return current, current_ix, current_len
    bound = SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS
    for keep in (len(current), 1):
        candidate = [(current[-keep][0], header, True), *current[-keep:]]
        candidate_ix = [None, *current_ix[-keep:]]
        if len(_join_items(candidate, breaks(candidate_ix))[0]) <= bound:
            return candidate, candidate_ix, sum(len(t) for _, t, _ in candidate) + 2 * len(candidate)
    return current, current_ix, current_len


def _split_blocks(paras: list[tuple[int, str]]) -> list[tuple[int, int, str]]:
    """Split paragraphs into capped (page_start, page_end, text) blocks.
    Compatibility projection of _build_blocks: unit spans ride the rich
    internal only, so existing block-shape assertions are untouched."""
    return [(start, end, text) for (start, end, text, _) in _build_blocks(paras)]


# No-TOC fallback sectioning (issue #216): books without bookmarks no
# longer collapse to one giant whole-document section. A new section opens
# at a heading-like page lead (numbered headings, Chapter/Appendix/Section
# leads) or when the current run reaches FALLBACK_MAX_PAGES — whichever
# comes first, so over-eager heading matches cannot strand giant runs and
# missing headings cannot collapse the book. Deterministic in the input:
# same pages in, same sections (and ordinals) out.
_FALLBACK_HEADING_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)+\s+\S|(?:chapter|appendix|section)\b)", re.IGNORECASE
)
FALLBACK_MAX_PAGES = 10
_FALLBACK_HEADING_CHARS = 100


def fallback_sections(page_texts: list[str], title: str) -> list[Section]:
    """Windowed sections for documents without a table of contents."""
    sections: list[Section] = []
    start = 0
    heading_path = title
    for idx, page_text in enumerate(page_texts):
        if idx > start:
            lead = ""
            for line in page_text.splitlines():
                if line.strip():
                    lead = line.strip()
                    break
            new_heading = bool(lead and _FALLBACK_HEADING_RE.match(lead))
            window_full = idx - start >= FALLBACK_MAX_PAGES
            if new_heading or window_full:
                if idx > start:
                    sections.append(
                        Section(heading_path=heading_path, page_start=start, page_end=idx)
                    )
                start = idx
                heading_path = (
                    title
                    if not new_heading
                    else f"{title} > {_clean_title(lead)[:_FALLBACK_HEADING_CHARS]}"
                )
    sections.append(
        Section(heading_path=heading_path, page_start=start, page_end=len(page_texts))
    )
    return [s for s in sections if s.page_end > s.page_start]


_LABEL_TOKEN_RE = re.compile(r"\d+|[A-Za-z]+|[^\dA-Za-z]+")
_ROMAN_RE = re.compile(r"(?:m{0,3})(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})")
_ROMAN_VALUES = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}


def _roman_value(token: str) -> int | None:
    """Value of a one-case roman numeral ('xii', 'XIV'), else None."""
    if not (token.islower() or token.isupper()) or not _ROMAN_RE.fullmatch(token.lower()):
        return None
    values = [_ROMAN_VALUES[ch] for ch in token.lower()]
    return sum(-v if v < nxt else v for v, nxt in zip(values, [*values[1:], 0], strict=True))


def _label_advances(prev: str, cur: str) -> bool:
    """True when printed label `cur` provably follows `prev` (issue #1020).

    The labels must have the same shape (digit, letter and separator runs
    in the same places), and at the first differing run both must be
    numbers that grow: decimal, one-case roman numerals, or single letters
    of one case ('A-9' -> 'B-1'). Anything else (a restarted rule, a repeated
    folio, a style change such as 'xii' -> '1-1') proves nothing."""
    a, b = _LABEL_TOKEN_RE.findall(prev), _LABEL_TOKEN_RE.findall(cur)
    if len(a) != len(b):
        return False
    for x, y in zip(a, b, strict=True):
        if x == y:
            continue
        if x.isdigit() and y.isdigit():
            return int(y) > int(x)
        rx, ry = _roman_value(x), _roman_value(y)
        if rx is not None and ry is not None and x.islower() == y.islower():
            return ry > rx
        single = len(x) == len(y) == 1 and x.isalpha() and y.isalpha()
        return single and x.islower() == y.islower() and y > x
    return False


def _page_label_range(labels: list[str | None]) -> str:
    """Printed-label range for a chunk's physical page span, or '' when the
    printed labels cannot honestly locate the whole span (issue #271).

    '' when any page in the span is unlabeled (a surviving label would
    understate the span) or when any page's label does not advance on the
    previous one (issue #1020): a repeated folio (every page 'A-') locates
    nothing, and a restarted /PageLabels rule (1,2,3,1,2,3) stored '2–1' or a
    short '1–2' for five pages. The citation then falls back to the physical
    PDF pages (page_start/page_end). A printed label is never invented for
    an unlabeled page."""
    present = [lbl for lbl in labels if lbl]
    if not present or len(present) != len(labels):
        return ""
    first, last = present[0], present[-1]
    if len(present) == 1:
        return first
    if not all(_label_advances(a, b) for a, b in pairwise(present)):
        return ""
    return f"{first}\u2013{last}"


def _leaf_identifiers(leaf: str | None) -> tuple[list[str], list[str]]:
    """The identifier a section's own outline leaf names, as (message ids, members), when it
    names exactly one; otherwise nothing.

    A member library's chunks are headed by the member's name, which its text seldom
    repeats, and a message entry's later chunks by the entry's id: the chunk carries that
    identifier too. A leaf naming two or more ("IEE messages (IEE400I - IEE699I)", "IEA502I
    and IEA503I", "IEA520I (see IEA521I)") heads many entries or a cross-reference, so it
    adds none. Only a real outline leaf stored whole counts (Section.leaf), or, for a chunk
    with no outline leaf of its own, a text document's title taken from its file name
    (ParsedDoc.title_from_name): never a PDF's title, a page's lead line standing in for a
    heading in a PDF without an outline, a parent heading, or a cut title. Text, ids, ordinals and chunk_type do not depend on this; system_codes stay read
    from the text alone."""
    if not leaf:
        return [], []
    message_ids, members = find_message_ids(leaf), find_members(leaf)
    if len({*message_ids, *members}) != 1:
        return [], []
    return message_ids, members


def _entry_marks(
    parsed: ParsedDoc, page_texts: list[str], sections: list[tuple[Section, list[tuple[int, str]], bool]]
) -> RunningEntries:
    """The entry running at each place of the document (entries.running_entries), from the
    outline titles, the text and each section's code gate. None runs in a text document or a PDF
    without an outline: nothing there says where a list of entries ends and another subject begins."""
    if parsed.text_kind or not parsed.toc:
        return RunningEntries([0] * len(sections), [], [])
    titles: dict[int, list[tuple[str, str | None]]] = {}
    for position, (_, raw_title, page_1based) in enumerate(parsed.toc):
        title = _clean_title(raw_title)
        if title:
            named = [] if position in parsed.toc_cut else _leaf_identifiers(title)[0]
            titles.setdefault(max(0, page_1based - 1), []).append((title, named[0] if named else None))
    return running_entries(
        page_texts,
        [
            SectionText(
                paras,
                partial(_canonical_code, wait_state=bool(_WAITSTATE_HEADING_RE.search(section.heading_path)))
                if code_section and _CODE_ENTRIES_HEADING_RE.search(section.heading_path)
                else None,
                sum(1 for line in page_texts[section.page_start][: section.start_char].splitlines() if line.strip())
                if paras[0][0] == section.page_start
                else 0,
            )
            for section, paras, code_section in sections
        ],
        titles,
    )


def _running_message(entry: Entry | None) -> tuple[str, ...]:
    return (entry.name,) if entry is not None and entry.kind == "message" else ()


def _fresh_after_cap(
    blocks: list[tuple[int, int, str, tuple[UnitSpan, ...]]],
    capped: list[tuple[int, int, str, tuple[UnitSpan, ...]]],
    fresh: list[int],
) -> list[int]:
    """`fresh` (_build_blocks) for the pieces `_cap_input_bytes` cut the blocks into."""
    if len(capped) == len(blocks):
        return fresh
    counts: list[int] = []
    pieces = iter(capped)
    for (_, _, text, _), new in zip(blocks, fresh, strict=True):
        left = nonblank(text)
        while left:
            size = nonblank(next(pieces)[2])
            counts.append(min(size, max(0, new - left + size)))
            left -= size
    return counts


def make_chunks(
    parsed: ParsedDoc, page_texts: list[str], page_labels: list[str | None] | None = None,
    printed_pages: list[int | None] | None = None,
) -> list[Chunk]:
    doc_id = parsed.doc_id or parsed.path.stem
    # Chunk identity keys on the source revision (issue #361): the payload
    # doc_id stays the printed family key for citations and filters.
    revision = parsed_source_rev(parsed)
    labels = page_labels or [None] * parsed.page_count
    chunks: list[Chunk] = []

    sections = (
        outline_sections(parsed, page_texts) if parsed.toc else fallback_sections(page_texts, parsed.title)
    )
    filled: list[tuple[Section, list[tuple[int, str]], bool]] = []
    for section in sections:
        body_pages = list(page_texts[section.page_start : section.page_end])
        if body_pages:  # the end first: both bounds may lie on one page
            body_pages[-1] = body_pages[-1][: section.end_char]
            body_pages[0] = body_pages[0][section.start_char :]
        paras: list[tuple[int, str]] = []
        for offset, page_text in enumerate(body_pages):
            for para in _BLANK_SPLIT_RE.split(page_text):
                if para.strip():
                    paras.append((section.page_start + offset, para.strip()))
        if paras:
            filled.append((section, paras, _is_code_section(paras)))
    running = _entry_marks(parsed, page_texts, filled)
    for number, (section, paras, code_section) in enumerate(filled):
        # A wait-state section's bare 3-hex entries canonicalize
        # to the W-form the query parser emits for them, so both sides agree.
        wait_state = bool(_WAITSTATE_HEADING_RE.search(section.heading_path))
        fresh: list[int] = []
        blocks = _build_blocks(paras, code_section, fresh)
        # The recipe is the embedder's own; imported here because embed_text imports Chunk.
        from rosetta.ingest.embed_text import build_embed_text

        prefix = build_embed_text(parsed.product, parsed.version, doc_id, parsed.title, section.heading_path, "-")
        capped = _cap_input_bytes(blocks, _nfc_bytes(prefix) - 1)
        fresh = _fresh_after_cap(blocks, capped, fresh)
        offset = 0  # of the first character no earlier chunk of the section holds
        leaf_message_ids, leaf_members = _leaf_identifiers(
            section.leaf if section.leaf is not None
            else parsed.title if parsed.title_from_name
            else None
        )
        for ordinal, (page_start, page_end, text, spans) in enumerate(capped):
            # The entry this chunk's own text continues, read where that text starts: an
            # overlap alone continues nothing.
            entry = running.at(number, offset) if fresh[ordinal] else None
            offset += fresh[ordinal]
            # UUID pins the span start: the deterministic chunk key contract
            # (revision|heading|page|ordinal) carries the source revision, so
            # same-form-number revisions never share point ids.
            chunk_id = make_chunk_id(revision, section.heading_path, page_start, ordinal)
            # One entry per physical page in the span; a page past the end of
            # the label list is unlabeled, never silently dropped (#271).
            span_labels = [
                labels[idx] if idx < len(labels) else None for idx in range(page_start, page_end + 1)
            ]
            label = _page_label_range(span_labels)
            # Issue #591: every code entry this block carries, canonicalized
            # for its section. The alias spelling stays out of `text` on
            # purpose (see _extract_system_codes) so unit spans stay aligned
            # and the stored text is the manual's own words. Only a code
            # section records them (#621) or splits on them.
            system_codes = _extract_system_codes(text, wait_state) if code_section else []
            if entry is not None and entry.kind == "code" and entry.name not in system_codes:
                system_codes = [entry.name, *system_codes]
            chunks.append(
                Chunk(
                    chunk_id=chunk_id,
                    doc_id=doc_id,
                    heading_path=section.heading_path,
                    page_start=page_start,
                    page_label=label,
                    chunk_type=classify(text, code=detect_code_region(text) in ("jcl", "rexx")),
                    text=text,
                    message_ids=sorted({
                        *find_message_ids(text), *leaf_message_ids, *_running_message(entry),
                    }),
                    members=sorted({*find_members(text), *leaf_members}),
                    system_codes=system_codes,
                    ordinal=ordinal,
                    units=_stored_spans(spans),
                    page_end=page_end,
                    reading_position=len(chunks),
                    printed_page=_page_label_range([
                        None if n is None else str(n)
                        for n in (printed_pages or [])[page_start : page_end + 1]
                    ]),
                )
            )

    return chunks


def _stored_spans(spans: tuple[UnitSpan, ...]) -> tuple[UnitSpan, ...] | None:
    """Persisted-span projection (issue #368): all-prose blocks store () —
    known prose, legacy char rules at pack. Blocks with atomic units store
    their spans, or None past _MAX_STORED_SPANS (pack redetects with the
    same detectors instead of shipping unbounded payloads)."""
    if not any(s.kind == UNIT_ATOMIC for s in spans):
        return ()
    if len(spans) > _MAX_STORED_SPANS:
        return None
    return spans
