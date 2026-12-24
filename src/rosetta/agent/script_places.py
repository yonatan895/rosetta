# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The first places of a request for a script (docs/retrieval.md section 7i, off by default).

The site's own guidance, a script from its shelf of approved scripts and a whole example from a
manual, each known by a stored folder label or by the form of its text. No model call; a site
without such folders gets the manual example alone.
"""

from __future__ import annotations

import asyncio
import re
from typing import Final, Literal

from qdrant_client import models

from rosetta.agent.answer_expand import reading_order
from rosetta.config import Settings
from rosetta.ports import AsyncQdrantReader, DenseUnavailable, Embedder
from rosetta.retrieve.filters import build_scope_filter
from rosetta.retrieve.query import (
    RRF_WEIGHTS_NL,
    SearchHit,
    _build_prefetch_requests,
    _dense_search_params,
    hit_from_payload,
    retrieve_payload_fields,
    rrf_fuse,
    sparse_query_text,
    word_reader,
)

type ScriptLanguage = Literal["JCL", "REXX", "HLASM", "C"]

# The product label a document gets from its folder: house/guidance/<date>/, site/scripts-rexx/<date>/.
GUIDANCE_LABEL: Final = "guidance"
SHELF_LABELS: Final[dict[ScriptLanguage, str]] = {
    "JCL": "scripts-jcl", "REXX": "scripts-rexx", "HLASM": "scripts-hlasm", "C": "scripts-c",
}
GUIDANCE_PLACES: Final = 2
# A shelf script further from the request than this is of another kind, and a model copies what it is shown.
SHELF_CLOSENESS: Final = 0.7
# A shelf script is sent whole or not at all: at most this many passages.
SHELF_PASSAGES: Final = 4
# The passages placed, by kind: in the terminal response and, as `rag.*`, on the turn's span.
SCRIPT_COUNTS: Final = ("script_guidance", "script_shelf", "script_example")
_GUIDANCE_READ: Final = 40
_EXAMPLE_READ: Final = 100

# ASCII boundaries, so a Hebrew prefix letter written straight before a name leaves it readable; an
# operand (CLASS=C) or a part of a name is none.
_BEFORE: Final = r"(?<![A-Za-z0-9=,('\"&./@#$-])"
_AFTER: Final = r"(?![A-Za-z0-9+#'/=(]|[.:-][A-Za-z0-9])"
_LANGUAGE_RE: Final = re.compile(
    _BEFORE + r"(?:(?P<JCL>(?i:jcl))|(?P<REXX>(?i:rexx|edit\s+macro))|(?P<HLASM>(?i:hlasm|assembler))"
    r"|(?P<C>(?i:metal\s?c|in\s+c|c\s+(?:program|function|routine|code))|C))" + _AFTER)
# A job that is asked for is JCL, also when what it runs is named ("write a job that assembles an HLASM program").
_ASKED_JOB_RE: Final = re.compile(
    r"(?i)\b(?:write|create|build|make|prepare|generate|code|need|want|give\s+me)\s+(?:me\s+)?(?:an?|the)\s+"
    r"(?:(?!rexx|clist)\w+\s+){0,2}(?:job|proc)" + _AFTER)
# Read only when no language is named: the words and operands of a job.
_JOB_RE: Final = re.compile(
    _BEFORE + r"(?i:jobs?|procs?)(?!\s+(?:log|output|name|number|id)s?\b)" + _AFTER + r"|\bPGM=")


def named_language(text: str) -> ScriptLanguage | None:
    """The language a request names first, a job that is asked for being JCL; without one, JCL when it
    speaks of a job."""
    match = _LANGUAGE_RE.search(text)
    asked = _ASKED_JOB_RE.search(text)
    if match is None or (asked and asked.start() < match.start()):
        return "JCL" if asked or _JOB_RE.search(text) else None
    return match.lastgroup  # type: ignore[return-value]


def search_text(text: str, language: ScriptLanguage | None) -> str:
    """What a request for a script is searched by: its own words, and an example in its language."""
    return text if language is None else f"{text} {language} example"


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
                and len(_REXX_BLOCK_RE.findall(text)) == len(re.findall(r"(?im)^\s*end\b", text)))
    if language == "HLASM":
        return (len(_HLASM_LINE_RE.findall(text)) >= 8 and _HLASM_OPENS_RE.search(text) is not None
                and _HLASM_RETURNS_RE.search(text) is not None)
    return (text.count("{") == text.count("}") and _C_FUNCTION_RE.search(text) is not None
            and _NOT_C_RE.search(text) is None)


# ---- reading the store -------------------------------------------------------------------------


async def read_places(
    client: AsyncQdrantReader, embedder: Embedder, collection: str, text: str, *,
    language: ScriptLanguage | None, product: str | None, version: str | None, settings: Settings,
) -> tuple[list[SearchHit], dict[str, int]]:
    """The passages for the first places, in their order (up to two sections of guidance, the approved
    script, the manual example), and how many of each. One question vector, one batch of searches and
    one read of the script found. A caller's product or version bounds them like every search. A
    failure is raised."""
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

    def _labelled(*labels: str) -> models.FieldCondition:
        return models.FieldCondition(key="product", match=models.MatchAny(any=list(labels)))

    def _pair(flt: models.Filter, limit: int) -> list[models.QueryRequest]:
        by_vector, by_words = _build_prefetch_requests(
            vector, indices, values, flt, limit, _dense_search_params(settings), fields)
        return [by_words] if vector is None else [by_vector, by_words]

    requests = _pair(models.Filter(must=[*held, _labelled(GUIDANCE_LABEL)]), _GUIDANCE_READ)
    each = len(requests)
    if language is not None:
        requests += _pair(models.Filter(
            must=list(held), must_not=[_labelled(GUIDANCE_LABEL, *SHELF_LABELS.values())]), _EXAMPLE_READ)
        if vector is not None:
            # Closeness is the vector's alone: without one no script is close enough to be sent.
            closest = _build_prefetch_requests(
                vector, indices, values, models.Filter(must=[*held, _labelled(SHELF_LABELS[language])]),
                1, _dense_search_params(settings), (*fields, "source_rev"))[0]
            closest.score_threshold = SHELF_CLOSENESS
            requests.append(closest)
    found = [r.points for r in await word_reader(client, settings).query_batch_points(collection, requests=requests)]

    def _ranked(start: int, limit: int) -> list[SearchHit]:
        dense, sparse = found[start:start + each] if each == 2 else ([], found[start])
        return rrf_fuse(dense, sparse, RRF_WEIGHTS_NL, settings.rrf_k, limit)

    guidance = _of_language(_ranked(0, _GUIDANCE_READ * 2), language)[:GUIDANCE_PLACES]
    script: list[SearchHit] = []
    example: list[SearchHit] = []
    if language is not None:
        example = [hit for hit in _ranked(each, _EXAMPLE_READ) if is_whole_example(language, hit.text)][:1]
        if vector is not None and found[-1]:
            script = await _whole_script(client, collection, found[-1][0], fields)
    counts = dict(zip(SCRIPT_COUNTS, map(len, (guidance, script, example)), strict=True))
    return [*guidance, *script, *example], counts


def _of_language(hits: list[SearchHit], language: ScriptLanguage | None) -> list[SearchHit]:
    """Guidance for the language first, by the words of its title and heading; then what names none of
    the four. What is for another language is left out."""
    named = [(hit, languages_of(f"{hit.title} {hit.heading}")) for hit in hits]
    if language is None:
        return [hit for hit, _ in named]
    return [hit for hit, of in named if language in of] + [hit for hit, of in named if not of]


def languages_of(label: str) -> frozenset[str]:
    """The languages a title or heading names."""
    return frozenset(m.lastgroup for m in _LANGUAGE_RE.finditer(label) if m.lastgroup)


async def _whole_script(
    client: AsyncQdrantReader, collection: str, point: models.ScoredPoint, fields: tuple[str, ...],
) -> list[SearchHit]:
    """Every passage of the found script in reading order; none when it is longer than SHELF_PASSAGES
    or its order is not certain, since a part of an approved script is not one."""
    revision = str((point.payload or {}).get("source_rev") or "")
    records, more = await client.scroll(
        collection, limit=SHELF_PASSAGES, with_payload=[*fields, "source_rev"],
        scroll_filter=models.Filter(must=[
            models.FieldCondition(key="source_rev", match=models.MatchValue(value=revision))]))
    ordered = None if more is not None else reading_order(revision, records)
    return [hit_from_payload(str(r.id), r.payload or {}, point.score) for r in ordered or ()]


def in_first_places(places: list[SearchHit], hits: list[SearchHit]) -> list[SearchHit]:
    """The places in front of the turn's excerpts, in place of as many of the last ones: the list
    never grows."""
    held = {hit.chunk_id for hit in places}
    return (places + [hit for hit in hits if hit.chunk_id not in held])[:len(hits)]
