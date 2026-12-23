"""The strings each chunk embeds, and the digest stored for the dense one: an extraction-rules
module (`rules_version._RULE_MODULES`), so an edit to the recipe, to which leg takes the
contextual prefix, to the words the BM25 encoder reads, or to the digest moves the extraction
rules version, and a collection is never resumed with two recipes in it. It imports only rule
modules and the standard library."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from typing import Any

from rosetta.ingest.chunk import Chunk


def build_embed_text(
    product: str | None,
    version: str | None,
    doc_id: str,
    title: str,
    heading_path: str,
    body: str,
    context: str | None = None,
) -> str:
    """Embed this string, not the body alone (architecture.md section 4.2).
    The optional contextual prefix sits between the heading path
    and the body so the chunk's own terms keep the tail position."""
    header = " ".join(p for p in (product, version, doc_id) if p)
    return "\n".join(p for p in (header, title, heading_path, context, body) if p)


def chunk_embed_text(
    chunk: Chunk,
    product: str | None,
    version: str | None,
    title: str,
    context: str | None = None,
) -> str:
    return build_embed_text(
        product, version, chunk.doc_id, title, chunk.heading_path, chunk.text,
        context=context,
    )


def dense_embed_input(
    chunk: Chunk, product: str | None, version: str | None, title: str, context: str | None
) -> str:
    """The exact string the dense leg embeds for one chunk: the recipe with the contextual prefix
    when one was used. The embed call and the stored digest both take it from here."""
    return chunk_embed_text(chunk, product, version, title, context=context)


def sparse_embed_input(chunk: Chunk, product: str | None, version: str | None, title: str) -> str:
    """The sparse (BM25) leg never takes the contextual prefix: it must keep matching the raw
    terms operators type, never model prose."""
    return chunk_embed_text(chunk, product, version, title)


def embedded_version(payload: Mapping[str, Any]) -> str | None:
    """The version in a stored point's embedded header: its `version`, or `embedded_version`
    where the stored release differs from the label that was embedded."""
    return payload.get("embedded_version", payload.get("version")) or None


# Words the BM25 encoder drops as English filler that are operators and conditions in JCL, REXX and
# command syntax. Only the spelling in capitals is a term; DO, WHEN and WHERE are not listed, because
# a question typed in capitals holds them as filler.
_KEPT_IN_CAPITALS_RE = re.compile(r"\b(IF|THEN|WHILE|UNTIL|AND|OR|NOT|NO|ON|OFF|ALL|ANY|HAVING)\b")
_DATA_SET_RE = re.compile(r"\b(?:data(?:\s+|-)sets?|(dataset)s?)\b", re.IGNORECASE)
# Python's \w holds Hebrew letters, so a prefix written against a name is one word with it.
_HEBREW_JUNCTION_RE = re.compile("(?<=[א-ת])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])(?=[א-ת])")


def bm25_text(text: str) -> str:
    """The text the BM25 encoder reads, for a stored chunk and for a question alike: every encode
    call goes through here, or the two sides stop matching. A Hebrew letter that touches a Latin
    letter or a digit is parted from it; the listed words in capitals gain an underscore, which
    takes them off the encoder's list of dropped words; "data set" and "dataset" each gain the
    other spelling. The dense leg, the stored text and the hash mode never see it."""
    text = _HEBREW_JUNCTION_RE.sub(" ", text)
    text = _KEPT_IN_CAPITALS_RE.sub(r"\1_", text)
    return _DATA_SET_RE.sub(lambda m: m[0] + (" data set " if m[1] else " dataset "), text)


def headings_without_text(chunks: list[Chunk]) -> dict[str, str]:
    """Chunk id -> heading path, for the first passage below each heading that holds no text of its
    own; when several such headings open on one passage, the deepest, whose path holds the others'.
    `chunks` is one document's, in reading order."""
    with_text = {chunk.heading_path for chunk in chunks}
    seen: set[str] = set()
    entries: dict[str, str] = {}
    for chunk in chunks:
        above = chunk.heading_path
        while " > " in above:
            above = above.rsplit(" > ", 1)[0]
            if above in with_text or above in seen:
                break
            seen.add(above)
            entries.setdefault(chunk.chunk_id, above)
    return entries


def heading_entry_input(
    heading: str, product: str | None, version: str | None, doc_id: str, title: str
) -> str:
    """The words of a heading's entry: the recipe of a passage without a body."""
    return build_embed_text(product, version, doc_id, title, heading, "")


def stronger_words(
    passage: tuple[list[int], list[float]], entry: tuple[list[int], list[float]]
) -> tuple[list[int], list[float]]:
    """Each word at the larger of its two weights. An entry's words are all in its passage (header,
    title and the start of the heading path), so both word vectors hold the same words on every
    point and the server derives the same document frequencies from either."""
    weights = dict(zip(*passage, strict=True))
    for word, weight in zip(*entry, strict=True):
        weights[word] = max(weight, weights.get(word, 0.0))
    return list(weights), list(weights.values())


def dense_input_sha256(text: str) -> str:
    """Stored as `dense_input_sha256`: SHA-256, 64 lower-case hex, of the UTF-8 bytes of
    `dense_embed_input`'s string. Anything an embedder adds after it (a server-side prefix,
    truncation, pooling) is not bound."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
