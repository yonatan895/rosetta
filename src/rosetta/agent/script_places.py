# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The first places of a request for a script (docs/retrieval.md section 7i, off by default).

The site's own guidance, a script from its shelf of approved scripts and a whole example from a
manual, each known by a stored folder label or by the form of its text. No model call; a site
without such folders gets the manual example alone.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Collection, Iterable
from hashlib import sha256
from itertools import pairwise
from typing import Final

from qdrant_client import models

from rosetta.agent.answer_expand import reading_order
from rosetta.agent.script_order import ScriptLanguage, languages_of
from rosetta.agent.script_request import ScriptRequest
from rosetta.config import Settings
from rosetta.ingest.chunk import (
    UNIT_ATOMIC,
    UNIT_PROSE,
    UnitSpan,
    _join_items,
    _overlap_seed,
    units_for_text,
)
from rosetta.ports import DenseUnavailable, Embedder
from rosetta.retrieve.filters import build_scope_filter
from rosetta.retrieve.index_door import PassageReader
from rosetta.retrieve.query import (
    RRF_WEIGHTS_NL,
    ScriptPlace,
    SearchHit,
    _build_prefetch_requests,
    _dense_search_params,
    hit_from_payload,
    retrieve_payload_fields,
    rrf_fuse,
    sparse_query_text,
    word_reader,
)

log = logging.getLogger(__name__)

# The product label a document gets from its folder: house/guidance/<date>/, site/scripts-rexx/<date>/.
GUIDANCE_LABEL: Final = "guidance"
SHELF_LABELS: Final[dict[ScriptLanguage, str]] = {
    "JCL": "scripts-jcl", "REXX": "scripts-rexx", "HLASM": "scripts-hlasm", "C": "scripts-c",
}
GUIDANCE_PLACES: Final = 2
# A shelf script further from the request than this is of another kind, and a model copies what it is shown.
SHELF_CLOSENESS: Final = 0.7
# A shelf script is one excerpt, whole, or not placed at all. The document's text, title and fence lines
# counted: with every line 80 characters long that is 145 lines.
SHELF_MAX_CHARS: Final = 12_000
_SHELF_READ: Final = 8
# Why a script is not placed (accepted 2026-12-25): the digest says that a text differs, never where.
NOT_ITS_FILE: Final = (
    "its text in the index does not equal the file; possible causes: blank lines, blanks at line ends, a table or long text"
    " above the script, heading marks or repeated headings, no closed code block")
# The excerpts in the first places, by kind: in the terminal response and, as `rag.*`, on the turn's span.
SCRIPT_COUNTS: Final = ("script_guidance", "script_shelf", "script_example")
_KINDS: Final[tuple[ScriptPlace, ...]] = ("guidance", "shelf", "example")
_GUIDANCE_READ: Final = 40
_EXAMPLE_READ: Final = 100

# ---- a whole example, by the form of its text -------------------------------------------------

_JCL_RE: Final = re.compile(r"(?m)^//(?:[A-Z@#$][\w@#$.]*)?[ \t]+(JOB|EXEC|DD)\b")
# A statement whose blanks became line ends: a name alone, its operation on the next line.
_JCL_TORN_RE: Final = re.compile(r"(?m)^//[A-Z@#$][\w@#$.]*[ \t]*$")
_REXX_HEADER_RE: Final = re.compile(r"(?i)/\*[^/]{0,120}\brexx\b")
_REXX_ARGUMENT_RE: Final = re.compile(r"(?im)^\s*(?:parse\s+(?:upper\s+)?)?arg\s+\w")
_REXX_ALONE_RE: Final = re.compile(r"(?im)^\s*(?:say|parse|address|exit|signal|queue|call\s+\w+)\b")
_REXX_CLAUSE_RE: Final = re.compile(
    r"(?im)^\s*(?:(?:say|parse|arg|pull|do|end|if|else|select|when|otherwise|exit|return|call|signal|address|numeric"
    r"|trace|queue|push|drop|iterate|leave|interpret)\b|/\*|['\"][^'\"\n]+['\"]|[\w@#$!?.]+\s*=\s*\S)")
_REXX_BLOCK_RE: Final = re.compile(r"(?im)(?:^\s*|\bthen\s+|\belse\s+)(?:do|select)\b")
_HLASM_LINE_RE: Final = re.compile(
    r"(?m)^(?:[A-Z@#$&][\w@#$&]{0,62})?[ \t]+(?!JOB\b|EXEC\b|DD\b)[A-Z@#$][A-Z0-9@#$]{0,7}[ \t]+(?=\S*[,(='*])\S+")
_HLASM_OPENS_RE: Final = re.compile(
    r"(?m)^[A-Z@#$][\w@#$]*[ \t]+(?:CSECT|RSECT|START|CEEENTRY|AMODE)\b|\bSTM?G?[ \t]+R?14,R?12,|\bSAVE[ \t]+\(14|\bBAKR\b")
_HLASM_RETURNS_RE: Final = re.compile(r"\bBR[ \t]+R?14\b|\bPR\b|\bRETURN[ \t]+\(|\bCEETERM\b|\bBSM[ \t]+0,")
_C_FUNCTION_RE: Final = re.compile(
    r"(?m)^\s*(?:(?:static|extern|unsigned|signed|const|struct\s+\w+|void|int|char|long|short|double|float|size_t|FILE)[ *]+)+"
    r"\w+\s*\([^;{}]*\)\s*\{|(?m:^)\s*main\s*\([^;{}]*\)\s*\{")
_NOT_C_RE: Final = re.compile(r"\bcout\b|\bstd::|\bclass\s+\w+\s*[:{]|::~?\w+\s*\(|\bpublic:|\bEND-EXEC\b")
# What no exec holds: a PL/I declaration, or a PL/I procedure with options or arguments. REXX too writes `name: procedure`.
_PLI_RE: Final = re.compile(
    r"(?im)^[ \t]*(?:[\w@#$]+[ \t]*:[ \t]*(?:proc\b|procedure[ \t]*(?:options\b|\())|(?:dcl|declare)[ \t]+[\w@#$(])")
# Dots for a part that the manual leaves out.
_LEFT_OUT_RE: Final = re.compile(r"(?m)^[ \t]*(?:\.[ \t]*|:[ \t]*|\.{3}[ \t]*)$")


def is_whole_example(language: ScriptLanguage, text: str) -> bool:
    """Whether a passage holds a script of the language from its opening to its end, its lines as they
    were written. Told from the form alone: which manual it stands in, or what it does, is not asked."""
    if _LEFT_OUT_RE.search(text):
        return False
    if language == "JCL":
        operations = _JCL_RE.findall(text)
        return (len(operations) >= 3 and "EXEC" in operations and "DD" in operations
                and _JCL_TORN_RE.search(text) is None)
    if language == "REXX":
        return ((_REXX_HEADER_RE.search(text) is not None
                 or (_REXX_ARGUMENT_RE.search(text) is not None and len(_REXX_ALONE_RE.findall(text)) >= 3))
                and re.search(r"(?i)\b(?:exit|return)\b", text) is not None
                and len(_REXX_CLAUSE_RE.findall(text)) >= 8
                and len(_REXX_BLOCK_RE.findall(text)) == len(re.findall(r"(?im)^\s*end\b", text))
                and _C_FUNCTION_RE.search(text) is None and _PLI_RE.search(text) is None)  # each may speak of REXX
    if language == "HLASM":
        return (len(_HLASM_LINE_RE.findall(text)) >= 8 and _HLASM_OPENS_RE.search(text) is not None
                and _HLASM_RETURNS_RE.search(text) is not None)
    return (text.count("{") == text.count("}") and _C_FUNCTION_RE.search(text) is not None
            and _NOT_C_RE.search(text) is None)


# ---- reading the store -------------------------------------------------------------------------


async def read_places(
    client: PassageReader, embedder: Embedder, collection: str, text: str, *,
    request: ScriptRequest, product: str | None, version: str | None, settings: Settings,
) -> list[SearchHit]:
    """The passages for the first places, in their order: up to two sections of guidance and, for a new
    script in a known language, the approved script and the manual example. Two languages share the room of one:
    each gets a section of guidance and its approved script, or a manual example where it has none.
    One question vector, one batch of searches and one read of each script found. A caller's product or
    version bounds them like every search. A failure is raised."""
    def _vector() -> list[float] | None:
        try:
            return embedder.dense_query([text])[0]
        except DenseUnavailable:
            return None

    vector, [(indices, values)] = await asyncio.gather(
        asyncio.to_thread(_vector), asyncio.to_thread(embedder.sparse_query, [sparse_query_text(settings, text)]))
    fields = retrieve_payload_fields(settings)
    scope = build_scope_filter(product=product, version=version)
    held = [scope] if scope else []
    languages = request.languages if request.kind == "new" else ()

    def _labelled(*labels: str) -> models.FieldCondition:
        return models.FieldCondition(key="product", match=models.MatchAny(any=list(labels)))

    def _pair(flt: models.Filter, limit: int) -> list[models.QueryRequest]:
        by_vector, by_words = _build_prefetch_requests(
            vector, indices, values, flt, limit, _dense_search_params(settings), fields)
        return [by_words] if vector is None else [by_vector, by_words]

    requests = _pair(models.Filter(must=[*held, _labelled(GUIDANCE_LABEL)]), _GUIDANCE_READ)
    each = len(requests)
    if languages:
        requests += _pair(models.Filter(
            must=list(held), must_not=[_labelled(GUIDANCE_LABEL, *SHELF_LABELS.values())]), _EXAMPLE_READ)
    # Closeness is the vector's alone: without one no script is close enough to be sent.
    for language in languages if vector is not None else ():
        closest = _build_prefetch_requests(
            vector, indices, values, models.Filter(must=[*held, _labelled(SHELF_LABELS[language])]),
            1, _dense_search_params(settings), (*fields, "source_rev"))[0]
        closest.score_threshold = SHELF_CLOSENESS
        requests.append(closest)
    found = [r.points for r in await word_reader(client, settings).query_batch_points(collection, requests=requests)]

    def _ranked(start: int, limit: int) -> list[SearchHit]:
        dense, sparse = found[start:start + each] if each == 2 else ([], found[start])
        return rrf_fuse(dense, sparse, RRF_WEIGHTS_NL, settings.rrf_k, limit)

    def _label(of: Collection[str]) -> str:
        return ", ".join(language for language in languages if language in of) if len(languages) == 2 else ""

    # Marked with its kind, which the prompt builder labels it by, and with its language where the request names two.
    places = [hit.as_placed("guidance", languages=_label(_named_by(hit)))
              for hit in _of_languages(_ranked(0, _GUIDANCE_READ * 2), request.languages)]
    scripts: dict[ScriptLanguage, SearchHit] = {}
    for language, points in zip(languages, found[2 * each:], strict=False):
        if points and (script := await whole_script(client, collection, points[0], fields, points[0].score)):
            scripts[language] = script.as_placed("shelf", script.parts(), _label({language}))
    scripts = _in_the_room_of_one(scripts)
    places += scripts.values()
    examples = _ranked(each, _EXAMPLE_READ) if languages else []
    for language in languages:
        if len(languages) == 1 or language not in scripts:
            taken = {place.chunk_id for place in places}
            places += [hit.as_placed("example", languages=_label({language})) for hit in examples
                       if hit.chunk_id not in taken and is_whole_example(language, hit.text)][:1]
    return places


def _named_by(hit: SearchHit) -> frozenset[str]:
    return languages_of(f"{hit.title} {hit.heading}")


def _of_languages(hits: list[SearchHit], languages: tuple[ScriptLanguage, ...]) -> list[SearchHit]:
    """Guidance for the languages first, by the words of its title and heading, as much for each; then what names none of
    the four. What is for another language is left out."""
    own = {hit.chunk_id: hit for language in languages
           for hit in [hit for hit in hits if language in _named_by(hit)][:GUIDANCE_PLACES // len(languages)]}
    return [*own.values(), *(hit for hit in hits if not _named_by(hit))][:GUIDANCE_PLACES]


def _in_the_room_of_one(scripts: dict[ScriptLanguage, SearchHit]) -> dict[ScriptLanguage, SearchHit]:
    """The approved scripts, the closer one first, where they fit together into the room of one; else the shorter one alone:
    nothing says which of the two languages is wanted, and a part of a script is none."""
    if (sum(len(script.text) for script in scripts.values()) <= SHELF_MAX_CHARS
            and sum(len(script.parts()) for script in scripts.values()) <= _SHELF_READ):
        return dict(sorted(scripts.items(), key=lambda item: -item[1].score))
    (language, shorter), (_, longer) = sorted(scripts.items(), key=lambda item: len(item[1].text))
    _not_placed("no room beside the approved script in the other language", longer.chunk_id)
    return {language: shorter}


# ---- an approved script, whole ----------------------------------------------------------------


async def whole_script(
    client: PassageReader, collection: str, point: models.ScoredPoint | models.Record,
    fields: tuple[str, ...], score: float,
) -> SearchHit | None:
    """The script that a passage belongs to as one excerpt, or None and one warning: a part of an approved
    script, or a text that is not shown to be the one of its file, is not one."""
    revision = str((point.payload or {}).get("source_rev") or "")
    records, more = await client.scroll(
        collection, limit=_SHELF_READ, with_payload=[*fields, "source_rev", "sha256"],
        scroll_filter=models.Filter(must=[
            models.FieldCondition(key="source_rev", match=models.MatchValue(value=revision))]))
    ordered = (reading_order(revision, records) if more is None else None) or []
    passages = [hit_from_payload(str(r.id), r.payload or {}, score) for r in ordered]
    joined = _joined(passages) if passages else None
    if more is not None:
        _not_placed(f"it has more than {_SHELF_READ} passages in the index", str(point.id))
        return None
    if joined is not None and len(joined) > SHELF_MAX_CHARS:
        _not_placed("too long", str(point.id))
        return None
    text = joined and _proven(joined, passages, str((ordered[0].payload or {}).get("sha256")))
    if not text:
        _not_placed(NOT_ITS_FILE, str(point.id))
        return None
    if len(text) > SHELF_MAX_CHARS:  # the heading marks count too
        _not_placed("too long", str(point.id))
        return None
    first, last = ordered[0].payload or {}, ordered[-1].payload or {}
    hit = hit_from_payload(str(ordered[0].id), {
        **first, "text": text, "page_end": last.get("page_end"), "units": []}, score)
    return hit.as_placed("shelf", tuple(str(r.id) for r in ordered))


def _not_placed(reason: str, passage: str) -> None:
    log.warning("approved script not placed (%s); passage %s", reason, passage)


def _joined(passages: list[SearchHit]) -> str:
    """The text that consecutive passages of a document were split from, without what the splitter
    repeats at a seam: that opening is computed as the splitter computes it. A passage that does not open with it is
    taken whole: the pieces of a block longer than a passage repeat nothing. Most blank lines inside code are not stored,
    so they are not here either; some are here that the file does not have."""
    text = passages[0].text
    for before, after in pairwise(passages):
        if before.heading != after.heading:
            text += f"\n\n{after.text}"
            continue
        spans = _spans(before)
        opening = _join_items(_overlap_seed(
            [(0, before.text[s.start:s.end], s.kind == UNIT_ATOMIC) for s in spans],
            before.text, [s.start for s in spans]))[0]
        gap = re.match(r"\n{1,2}", after.text[len(opening):]) if after.text.startswith(opening) else None
        if opening and gap is None:
            text += f"\n\n{after.text}"
            continue
        fresh = len(opening) + (gap.end() if opening and gap else 0)
        statement = any(s.start == fresh and s.kind == UNIT_ATOMIC for s in _spans(after))
        text += ("\n" if statement and spans[-1].kind == UNIT_ATOMIC else "\n\n") + after.text[fresh:]
    return text


def _spans(hit: SearchHit) -> tuple[UnitSpan, ...]:
    """The passage's units over its text as stored, blanks at its start included."""
    if hit.units:
        return tuple(UnitSpan(start, end, kind) for start, end, kind in hit.units)
    lead = len(hit.text) - len(hit.text.lstrip())
    found = units_for_text(hit.text) if hit.units is None else ()
    return tuple(UnitSpan(s.start + lead, s.end + lead, s.kind) for s in found) or (
        UnitSpan(0, len(hit.text), UNIT_PROSE),)


def _proven(joined: str, passages: list[SearchHit], digest: str) -> str | None:
    """The text of a document's file, from the joined text of its passages, or None when it is not shown to be that. The
    index keeps no heading marks, line ends or byte order mark, it breaks some lines after a semicolon and it puts blank
    lines around some blocks. These are put back or taken out, and the digest of the file, stored with every passage, says
    whether the result is the file: a line that is lost, moved or changed gives another digest. At most four texts are
    tried, each in eight forms; the text returned is the one whose digest matched, its lines ended by LF."""
    for text in dict.fromkeys(form for spaced in _fewer_blank_lines(joined) for form in (spaced, _mended(spaced))):
        lines = _file_lines(text, passages)
        forms = (start + end.join(lines) + last for start in ("", "\N{ZERO WIDTH NO-BREAK SPACE}")
                 for end in ("\n", "\r\n") for last in ("", end))
        if lines and any(sha256(form.encode()).hexdigest() == digest for form in forms):
            return "\n".join(lines)
    return None


def _fewer_blank_lines(text: str) -> list[str]:
    """The text, and the text without the blank lines in its code blocks."""
    lines = text.split("\n")
    return [text, "\n".join(line for line, code in zip(lines, _in_code(lines), strict=True) if line or not code)]


def _in_code(lines: list[str]) -> list[bool]:
    """For each line whether it stands in a closed code block, the lines of the fence included."""
    inside = [False] * len(lines)
    fence, start = "", 0
    for number, line in enumerate(lines):
        mark = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if mark is None:
            continue
        if not fence:
            fence, start = mark.group(1), number
        elif mark.group(1).startswith(fence) and not line[mark.end():].strip():
            inside[start:number + 1] = [True] * (number + 1 - start)
            fence = ""
    return inside if not fence else [False] * len(lines)


def _file_lines(text: str, passages: list[SearchHit]) -> list[str]:
    """The text's lines with the marks of the title and the headings, which the reader takes off; none for
    a text without a closed code block."""
    marked = [("# ", passages[0].title)]
    above: list[str] = []
    for hit in passages:
        path = hit.heading.split(" > ")
        same = next((n for n, (a, b) in enumerate(zip(above, path, strict=False)) if a != b), min(len(above), len(path)))
        marked += [("#" * (n + 2) + " ", path[n]) for n in range(same, len(path))]
        above = path
    lines = text.split("\n")
    code = _in_code(lines)
    for number, line in enumerate(lines):
        if not code[number] and (at := next((n for n, (_, name) in enumerate(marked) if name == line), None)) is not None:
            lines[number] = marked[at][0] + line
            del marked[:at + 1]
    return lines if any(code) else []


def _mended(text: str) -> str:
    """The text with the lines put together that the splitter may have broken after a semicolon: the rest of
    a "for", a remark, or what stood one blank behind. A wrong guess fails the proof."""
    lines: list[str] = []
    for line in text.split("\n"):
        before = lines[-1] if lines else ""
        indent, above = (len(each) - len(each.lstrip()) for each in (line, before))
        if before.endswith(";") and (before.count("(") > before.count(")") or (
                indent != above and (indent == 1 or line.lstrip().startswith("/*")))):
            lines[-1] += line
        else:
            lines.append(line)
    return "\n".join(lines)


# ---- in the prompt -----------------------------------------------------------------------------


def in_first_places(
    places: list[SearchHit], hits: list[SearchHit],
) -> tuple[list[SearchHit], list[SearchHit]]:
    """The places that have room, and the turn's excerpts without as many of the last ones as those places
    have stored passages."""
    kept: list[SearchHit] = []
    held: set[str] = set()
    for place in places:
        script = place.placed_as() == "shelf"
        # A script the prompt has no room for is left out there: one ordinary excerpt always stays by it.
        if len(held) + len(place.parts()) + script <= len(hits):
            kept.append(place)
            held.update(place.parts())
        elif script:
            _not_placed("no room among the excerpts", place.chunk_id)
    return kept, [hit for hit in hits if hit.chunk_id not in held][:len(hits) - len(held)]


def in_front(places: list[SearchHit], hits: list[SearchHit]) -> list[SearchHit]:
    """The places, then the turn's excerpts without a passage that a place holds."""
    held = {part for place in places for part in place.parts()}
    return [*places, *(hit for hit in hits if hit.chunk_id not in held)]


def place_counts(hits: Iterable[SearchHit]) -> dict[str, int]:
    """How many of the hits stand in a first place, by kind."""
    kinds = [hit.placed_as() for hit in hits]
    return {name: kinds.count(kind) for name, kind in zip(SCRIPT_COUNTS, _KINDS, strict=True)}


def counts_in_prompt(hits: list[SearchHit], packed: Collection[str], timings: dict[str, int]) -> dict[str, int]:
    """'timings' with the counts of the places that the prompt holds, for a turn that read places: a script
    that a small window has no room for is left out whole."""
    if SCRIPT_COUNTS[0] not in timings:
        return timings
    held = [hit for hit in hits if hit.chunk_id in packed]
    for hit in hits:
        if hit.placed_as() == "shelf" and hit.chunk_id not in packed:
            _not_placed("no room in the prompt", hit.chunk_id)
    return {**timings, **place_counts(held)}