"""Citation shape enforcement: keep only well-formed citations from the hit set.

Shape: `<doc id> <title>, <heading path>, p. <page>`. The doc id is an IBM doc
number or a filename stem, so shape checks also take the supplied doc ids.
"""

from __future__ import annotations

import re
import string
from collections.abc import Callable
from collections.abc import Set as AbstractSet

# docno, title, heading path, page (printed label, `PDF n[–m]` or `n[–m] (PDF page n[–m])`)
CITATION_LINE_RE = re.compile(
    r"^\s*(?P<doc_id>[A-Z]{2,4}\d{2}-\d{4}(?:-\d{2})?)\s+(?P<title>.+?),\s+"
    r"(?P<heading>.+?),\s+p\.\s+(?P<page>.+?)\s*$"
)

# ReDoS guard: horizontal whitespace only and no adjacent whitespace stars, so
# the scan stays linear on newline or space floods.
CITATIONS_HEADER_RE = re.compile(
    r"^[^\S\r\n]*(?:#{1,6}[^\S\r\n]*)?[*_`]*Citations?[*_`]*:[*_`]*[^\S\r\n]*$",
    re.IGNORECASE | re.MULTILINE,
)
# The canonical header with text on its own line: a citation there counts when it is supplied.
_HEADER_WITH_CITE_RE = re.compile(
    r"^[^\S\r\n]*(?:#{1,6}[^\S\r\n]*)?[*_`]*Citations?[*_`]*:[*_`]*[^\S\r\n]*(?P<cite>\S.*)$",
    re.IGNORECASE,
)
_CITATION_ALIAS_HEADER_RE = re.compile(
    r"^\s*(?:#{1,6}\s*)?[*_`]*(?:Sources?|References?)[*_`]*:[*_`]*\s*$",
    re.IGNORECASE,
)

# A discrete marker prefix, not a char-set lstrip, so "- **cite**" leaves whole pairs.
_MARKER_RE = re.compile(r"^(?:[-*•]\s+|\d+[.)]\s+|\[\d+\]:?\s*)+")

# Excerpt numbers that a model writes beside a citation: [4], [#4], [4, 7], one or more in a row.
_BESIDE_RE = re.compile(r"\[#?\d{1,9}(?:,[ \t]?#?\d{1,9}){0,15}\]")
_NUMBERS_AHEAD_RE = re.compile(rf"(?:{_BESIDE_RE.pattern}:?\s*)+")

_WRAP_CHARS = "`\"'*_"
_WRAP_PAIRS = {"\u201c": "\u201d", "\u2018": "\u2019"}

# Docno-led heading-path fragments the model copies from excerpts: not
# citations (no page tail) but read as one, so they are rejected too.
_DOCNO_LED_RE = re.compile(r"^[A-Z]{2,4}\d{2}-\d{4}(?:-\d{2})?\s+\S")

# An unsupplied filename-stem identity followed by the citation tail.
_GENERIC_STEM_LED_RE = re.compile(r"^[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)+\s+")

_CITATION_TAIL_RE = re.compile(r"^\S.*?,\s+.+?,\s+p\.\s+.+?\s*$")

# ReDoS guard: what both patterns above need, looked for in one pass. On a line without a page they
# try every comma, which takes seconds for a long list.
_COMMA_RE = re.compile(r",\s")
_PAGE_RE = re.compile(r",\s+p\.\s+.")


def _known_doc_led(candidate: str, doc_ids: AbstractSet[str]) -> str | None:
    """Remainder after a supplied doc id that leads `candidate`, else None."""
    for doc_id in doc_ids:
        if doc_id and candidate.startswith(doc_id + " "):
            return candidate[len(doc_id) + 1 :]
    return None


def is_citation_shaped(candidate: str, doc_ids: AbstractSet[str] = frozenset()) -> bool:
    """Citation shape led by an IBM doc number, a supplied doc id or any filename stem."""
    comma = _COMMA_RE.search(candidate)
    if comma is None or _PAGE_RE.search(candidate, comma.end() + 1) is None:
        return False
    if CITATION_LINE_RE.match(candidate):
        return True
    rest = _known_doc_led(candidate, doc_ids)
    if rest is not None and _CITATION_TAIL_RE.match(rest):
        return True
    led = _GENERIC_STEM_LED_RE.match(candidate)
    return led is not None and bool(_CITATION_TAIL_RE.match(candidate[led.end() :]))


def _is_docno_led_fragment(candidate: str, doc_ids: AbstractSet[str]) -> bool:
    led = bool(_DOCNO_LED_RE.match(candidate)) or _known_doc_led(candidate, doc_ids) is not None
    return led and " > " in candidate and candidate[-1:] not in (".", "!", "?")


def normalize_citation_line(line: str) -> str:
    """Peel markers, quotes, markup, links and brackets to the bare citation candidate.

    Shared by both citation paths so a wrapped cite cannot pass one and leak via the other."""
    candidate = line.strip()
    # Fixed point (a fixed depth lets deep wrapping escape); each pass shrinks the line.
    for _ in range(len(candidate) + 1):
        before = candidate
        candidate = _MARKER_RE.sub("", candidate)
        if candidate.startswith(">"):
            candidate = candidate.lstrip(">").strip()
        if len(candidate) >= 2 and candidate[0] == candidate[-1] and candidate[0] in _WRAP_CHARS:
            candidate = candidate[1:-1].strip()
        if len(candidate) >= 2 and _WRAP_PAIRS.get(candidate[0]) == candidate[-1]:
            candidate = candidate[1:-1].strip()
        if candidate.startswith("[") and candidate.endswith(")"):
            idx = candidate.find("](")
            if idx != -1:
                candidate = candidate[1:idx]
        if candidate.startswith("<") and candidate.endswith(">"):
            candidate = candidate[1:-1].strip()
        if candidate.startswith("(") and candidate.endswith(")"):
            # "(2) Guide ..., p. 25 (PDF page 47)" is not wrapped: its first parenthesis closes
            # before the next one opens.
            opens, closes = candidate.find("(", 1), candidate.find(")")
            if closes == len(candidate) - 1 or -1 < opens < closes:
                candidate = candidate[1:-1].strip()
        if candidate == before:
            break
    return candidate


_normalize_citation_line = normalize_citation_line

# Dash forms read as one when a listed citation is matched to the supplied ones.
DASH_FORMS = dict.fromkeys(
    map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"), "-")
_CITE_EDGE = string.whitespace + "\xa0.,;:"
# The two forms of a cite that name a PDF page (retrieve.query.format_citation), dash forms
# already read as one.
_PDF_PAGE_RE = re.compile(
    r"(?P<lead>.*, p\. )(?:(?P<printed>[0-9-]+) \(PDF page (?P<pdf>[0-9-]+)\)|PDF (?P<only>[0-9-]+))")


def supplied_matcher(allowed: AbstractSet[str]) -> Callable[[str], str | None]:
    """The supplied citation a listed one stands for, else None: the same string, or the only
    supplied citation it equals once dash forms, surrounding white space and closing punctuation
    are set aside. Two such citations, or any other difference, match nothing.

    A supplied citation that names both pages, `p. 25 (PDF page 47)`, is also meant by either page
    alone (`p. 25`, `p. 47`, `p. PDF 47`) and by both written another way, unless that text can
    mean another supplied citation of the same document, title and heading too."""

    def form(cite: str) -> str:
        return cite.strip().rstrip(_CITE_EDGE).translate(DASH_FORMS)

    by_form: dict[str, str | None] = {}
    for cite in allowed:
        key = form(cite)
        by_form[key] = None if key in by_form else cite
    meant: dict[str, set[str | None]] = {}  # None: a citation the short form is refused for
    for key, supplied in by_form.items():
        if (m := _PDF_PAGE_RE.fullmatch(key)) is None:
            continue
        if m["only"]:
            meant.setdefault(m["lead"] + m["only"], set()).add(None)
            continue
        printed, pdf = m["printed"], m["pdf"]
        for page in (printed, pdf, f"PDF {pdf}", f"{printed} (PDF {pdf})", f"{printed}, PDF page {pdf}"):
            meant.setdefault(m["lead"] + page, set()).add(supplied)
    for key, cites in meant.items():
        by_form.setdefault(key, cites.pop() if len(cites) == 1 else None)

    def match(candidate: str) -> str | None:
        if candidate in allowed:
            return candidate
        # Punctuation after a wrapped citation hides the wrap from the first peel.
        return by_form.get(form(normalize_citation_line(candidate.rstrip(_CITE_EDGE))))

    return match


def header_line_citation(line: str, match: Callable[[str], str | None]) -> str | None:
    """The citation, as written, that shares its line with the `Citations:` header; None unless
    `match` (supplied_matcher) finds it supplied, so an invented one stays a shown line."""
    found = _HEADER_WITH_CITE_RE.match(line)
    if found is None:
        return None
    candidate = normalize_citation_line(found["cite"])
    return candidate if match(candidate) is not None else None


def _without_numbers_beside(candidate: str) -> str:
    """A normalized candidate without the excerpt numbers before and behind it."""
    while True:
        ahead = _NUMBERS_AHEAD_RE.match(candidate)
        start, end = ahead.end() if ahead else 0, len(candidate.rstrip(_CITE_EDGE))
        while (opens := candidate.rfind("[", start, end)) >= 0 and _BESIDE_RE.fullmatch(candidate, opens, end):
            end = opens
            while end > start and candidate[end - 1] in _CITE_EDGE:
                end -= 1
        bare = normalize_citation_line(candidate[start:end])
        if bare == candidate:
            return bare
        candidate = bare


def without_numbers_beside_citations(text: str, allowed: AbstractSet[str], doc_ids: AbstractSet[str]) -> str:
    """`text` with the excerpt numbers taken off each line that only without them is a supplied citation, or looks like
    a citation. They name no page: the words do."""
    match = supplied_matcher(allowed)
    lines = text.splitlines(keepends=True)
    for at, line in enumerate(lines):
        if "]" not in line:
            continue
        header = _HEADER_WITH_CITE_RE.match(line)
        start = header.start("cite") if header else 0
        written = normalize_citation_line(line[start:])
        if match(written) is not None:
            continue
        bare = _without_numbers_beside(written)
        if match(bare) is not None or is_citation_shaped(bare, doc_ids):
            lines[at] = line[:start] + bare + line[len(line.rstrip()):]
    return "".join(lines)


def extract_body_and_citations(
    text: str,
    doc_ids: AbstractSet[str] = frozenset(),
    allowed: AbstractSet[str] = frozenset(),
) -> tuple[str, list[str]]:
    """Separate prose from citations after Citations:, Sources: or References:.

    Citations: also takes bulleted lines; alias headers only citation-shaped ones. A supplied
    citation on the header's own line counts, opens no section and stays in the prose. The
    citations are returned as the model wrote them.
    """
    match = supplied_matcher(allowed)
    body_lines: list[str] = []
    raw_citation_lines: list[str] = []
    in_citations = False
    allow_bullets = False
    pending_header: str | None = None
    block_has_cites = False

    for line in text.splitlines():
        canonical = bool(CITATIONS_HEADER_RE.match(line))
        if canonical or _CITATION_ALIAS_HEADER_RE.match(line):
            in_citations = True
            allow_bullets = canonical
            pending_header = None if canonical else line
            block_has_cites = False
            continue
        first = header_line_citation(line, match)
        if first is not None:
            raw_citation_lines.append(first)
        if in_citations:
            raw = line.strip()
            if not raw:
                if block_has_cites:
                    in_citations = False
                continue
            is_bullet = bool(_MARKER_RE.match(raw))
            stripped = _normalize_citation_line(raw)
            is_cite = match(stripped) is not None or is_citation_shaped(stripped, doc_ids)

            if is_cite or (allow_bullets and is_bullet):
                raw_citation_lines.append(stripped)
                pending_header = None
                block_has_cites = True
                continue
            in_citations = False
            if pending_header is not None:
                body_lines.append(pending_header)
                pending_header = None
            body_lines.append(line)
            continue
        body_lines.append(line)

    return "\n".join(body_lines), raw_citation_lines


def extract_trailing_citations(
    text: str, allowed: AbstractSet[str], doc_ids: AbstractSet[str] = frozenset()
) -> tuple[str, list[str]]:
    """Separate a standalone bibliography tail, unmapped attempts included, in order.

    The caller validates each; an ordinary prose line ends the scan.
    """
    match = supplied_matcher(allowed)
    lines = text.splitlines()
    attempts: list[str] = []
    while lines:
        if not lines[-1].strip():
            lines.pop()
            continue
        candidate = normalize_citation_line(lines[-1])
        if match(candidate) is None and not is_citation_shaped(candidate, doc_ids):
            break
        attempts.append(candidate)
        lines.pop()
    return "\n".join(lines), list(reversed(attempts))


def split_unauthorized_citations(
    text: str, allowed: AbstractSet[str], doc_ids: AbstractSet[str] = frozenset()
) -> tuple[str, list[str]]:
    """(kept_text, rejected): the classifier behind the rejection counters. `rejected` holds the
    standalone citation-shaped lines not in the hit set, and doc-id-led fragments; `kept_text`
    is the rest, which the body and decline tests read. Nothing is removed from the shown answer
    (docs/agent.md#5-citation-validation).

    Mid-sentence mentions are never rejected."""
    kept: list[str] = []
    rejected: list[str] = []
    for line in text.splitlines():
        candidate = _normalize_citation_line(line)
        if candidate in allowed:
            kept.append(line)
            continue
        if is_citation_shaped(candidate, doc_ids) or _is_docno_led_fragment(candidate, doc_ids):
            rejected.append(candidate)
            continue
        kept.append(line)
    return "\n".join(kept), rejected


__all__ = [
    "CITATION_LINE_RE",
    "DASH_FORMS",
    "extract_body_and_citations",
    "extract_trailing_citations",
    "header_line_citation",
    "is_citation_shaped",
    "normalize_citation_line",
    "split_unauthorized_citations",
    "supplied_matcher",
    "without_numbers_beside_citations",
]
