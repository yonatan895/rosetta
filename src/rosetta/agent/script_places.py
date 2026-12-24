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
from collections import Counter
from collections.abc import Collection, Iterable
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
from rosetta.ports import AsyncQdrantReader, DenseUnavailable, Embedder
from rosetta.retrieve.filters import build_scope_filter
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
    request: ScriptRequest, product: str | None, version: str | None, settings: Settings,
) -> list[SearchHit]:
    """The passages for the first places, in their order: up to two sections of guidance and, for a new
    script in a known language, the approved script and the manual example. One question vector, one batch
    of searches and one read of the script found. A caller's product or version bounds them like every
    search. A failure is raised."""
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
    language = request.language if request.kind == "new" else None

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

    # Marked with its kind, which the prompt builder labels it by.
    places = [hit.as_placed("guidance")
              for hit in _of_language(_ranked(0, _GUIDANCE_READ * 2), request.language)[:GUIDANCE_PLACES]]
    if language is not None:
        if vector is not None and found[-1]:
            script = await _whole_script(client, collection, found[-1][0], fields, language)
            places += [] if script is None else [script]
        places += [hit.as_placed("example") for hit in _ranked(each, _EXAMPLE_READ)
                   if is_whole_example(language, hit.text)][:1]
    return places


def _of_language(hits: list[SearchHit], language: ScriptLanguage | None) -> list[SearchHit]:
    """Guidance for the language first, by the words of its title and heading; then what names none of
    the four. What is for another language is left out."""
    named = [(hit, languages_of(f"{hit.title} {hit.heading}")) for hit in hits]
    return [hit for hit, of in named if language in of] + [hit for hit, of in named if not of]


# ---- an approved script, whole ----------------------------------------------------------------


async def _whole_script(
    client: AsyncQdrantReader, collection: str, point: models.ScoredPoint, fields: tuple[str, ...],
    language: ScriptLanguage,
) -> SearchHit | None:
    """The found script as one excerpt, or None and one warning: a part of an approved script, or one
    with a line out of its column, is not one."""
    revision = str((point.payload or {}).get("source_rev") or "")
    records, more = await client.scroll(
        collection, limit=_SHELF_READ, with_payload=[*fields, "source_rev"],
        scroll_filter=models.Filter(must=[
            models.FieldCondition(key="source_rev", match=models.MatchValue(value=revision))]))
    text: str | None = None
    ordered = reading_order(revision, records) if more is None else None
    if ordered:
        text = _joined([hit_from_payload(str(r.id), r.payload or {}, point.score) for r in ordered])
    if more is not None or (text is not None and len(text) > SHELF_MAX_CHARS):
        _not_placed("too long", str(point.id))
        return None
    lines = None if text is None else _fenced(text)
    if not ordered or text is None or lines is None or not _as_written(language, lines):
        _not_placed("not certain to be as written", str(point.id))
        return None
    first, last = ordered[0].payload or {}, ordered[-1].payload or {}
    hit = hit_from_payload(str(ordered[0].id), {
        **first, "text": text, "page_end": last.get("page_end"), "units": []}, point.score)
    return hit.as_placed("shelf", tuple(str(r.id) for r in ordered))


def _not_placed(reason: str, passage: str) -> None:
    log.warning("approved script not placed (%s); passage %s", reason, passage)


def _joined(passages: list[SearchHit]) -> str | None:
    """The text that consecutive passages of a document were split from, without what the splitter
    repeats at a seam: that opening is computed as the splitter computes it. None when a passage does
    not open with it. Blank lines inside code are not stored, so they are not here either."""
    text = passages[0].text
    for before, after in pairwise(passages):
        if before.heading != after.heading:
            text += f"\n\n{after.text}"
            continue
        spans = _spans(before)
        opening = _join_items(_overlap_seed(
            [(0, before.text[s.start:s.end], s.kind == UNIT_ATOMIC) for s in spans],
            before.text, [s.start for s in spans]))[0]
        if not after.text.startswith(opening):
            return None
        fresh = len(opening)
        if opening:
            gap = re.match(r"\n{1,2}", after.text[fresh:])
            if gap is None:
                return None
            fresh += gap.end()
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


def _fenced(text: str) -> list[str] | None:
    """The lines inside the text's code blocks; None without one or with one that is not closed."""
    lines: list[str] = []
    fence, blocks = "", 0
    for line in text.split("\n"):
        mark = re.match(r" {0,3}(`{3,}|~{3,})", line)
        if fence:
            if mark and mark.group(1).startswith(fence) and not line[mark.end():].strip():
                fence = ""
            else:
                lines.append(line)
        elif mark:
            fence, blocks = mark.group(1), blocks + 1
    return lines if blocks and not fence else None


_IN_STREAM_RE: Final = re.compile(r"^//\S*[ \t]+DD[ \t]+(?:\*|DATA\b)")
# Character constants, escaped quotes and closed comments: no quote in them opens a string.
_C_APART_RE: Final = re.compile(r"'(?:\\.|[^'\\\n])+'|\\.|/\*.*?\*/")
_C_BROKEN_RE: Final = re.compile(r"(?:^\s*#|//).*;\s*$")
# The operations that programs use most.
_OPERATIONS: Final = frozenset(["A", "AFI", "AG", "AGF", "AGFI", "AGHI", "AGR", "AH", "AHI", "AL", "ALR", "AP", "AR", "ASI", "B", "BAL", "BALR", "BAKR", "BAS", "BASR", "BASSM", "BC", "BCR", "BCT", "BCTR", "BE", "BER", "BH", "BHE", "BL", "BLE", "BM", "BNE", "BNER", "BNH", "BNL", "BNM", "BNO", "BNP", "BNZ", "BNZR", "BO", "BP", "BR", "BRAS", "BRASL", "BRC", "BRCL", "BRCT", "BRU", "BSM", "BXH", "BXLE", "BZ", "BZR", "C", "CDS", "CDSG", "CFI", "CG", "CGR", "CH", "CHI", "CL", "CLC", "CLCL", "CLCLE", "CLG", "CLGR", "CLI", "CLIY", "CLM", "CLR", "CP", "CR", "CS", "CSG", "CVB", "CVBG", "CVD", "CVDG", "D", "DP", "DR", "DSG", "DSGR", "ED", "EDMK", "EPSW", "EX", "EXRL", "IC", "ICM", "IILF", "IPM", "J", "JAS", "JASL", "JC", "JCT", "JE", "JH", "JHE", "JL", "JLE", "JLU", "JM", "JNE", "JNH", "JNL", "JNM", "JNO", "JNOP", "JNP", "JNZ", "JO", "JP", "JU", "JZ", "L", "LA", "LAE", "LAM", "LARL", "LAY", "LB", "LCR", "LG", "LGF", "LGFI", "LGFR", "LGH", "LGHI", "LGR", "LH", "LHI", "LLC", "LLGC", "LLGF", "LLGFR", "LLGT", "LLGTR", "LLH", "LM", "LMG", "LNR", "LPR", "LR", "LRL", "LT", "LTG", "LTGR", "LTR", "LY", "M", "MH", "MHI", "MP", "MR", "MS", "MSG", "MSR", "MVC", "MVCIN", "MVCL", "MVCLE", "MVHI", "MVI", "MVIY", "MVN", "MVO", "MVZ", "N", "NC", "NG", "NGR", "NI", "NILF", "NILH", "NILL", "NOP", "NOPR", "NR", "O", "OC", "OG", "OGR", "OI", "OILF", "OILH", "OILL", "OR", "PACK", "PKA", "PR", "S", "SAC", "SAM24", "SAM31", "SAM64", "SAR", "SG", "SGR", "SH", "SL", "SLA", "SLDA", "SLDL", "SLG", "SLGR", "SLL", "SLLG", "SLR", "SP", "SPM", "SR", "SRA", "SRDA", "SRDL", "SRL", "SRLG", "SRP", "SRST", "ST", "STAM", "STC", "STCK", "STCKE", "STCKF", "STCM", "STG", "STH", "STM", "STMG", "STY", "SVC", "TM", "TMY", "TP", "TR", "TRE", "TROT", "TRT", "TRTR", "UNPK", "UNPKA", "X", "XC", "XG", "XGR", "XI", "XR", "ZAP", "ACTR", "AGO", "AIF", "AMODE", "ANOP", "CCW", "CNOP", "COM", "COPY", "CSECT", "CXD", "DC", "DROP", "DS", "DSECT", "DXD", "EJECT", "END", "ENTRY", "EQU", "EXTRN", "GBLA", "GBLB", "GBLC", "ICTL", "ISEQ", "LCLA", "LCLB", "LCLC", "LOCTR", "LTORG", "MACRO", "MEND", "MEXIT", "MNOTE", "OPSYN", "ORG", "POP", "PRINT", "PUNCH", "PUSH", "REPRO", "RMODE", "RSECT", "SETA", "SETB", "SETC", "SPACE", "START", "TITLE", "USING", "WXTRN", "ABEND", "ACB", "ALESERV", "ATTACH", "ATTACHX", "BLDL", "CALL", "CEEDSA", "CEECAA", "CEEENTRY", "CEEPPA", "CEETERM", "CLOSE", "CSVQUERY", "DCB", "DCBD", "DELETE", "DEQ", "DETACH", "DEVTYPE", "DSPSERV", "DYNALLOC", "ENQ", "ESTAE", "ESTAEX", "ESPIE", "EXLST", "FIND", "FREEMAIN", "GENCB", "GET", "GETMAIN", "IARV64", "IDENTIFY", "LINK", "LINKX", "LOAD", "MODCB", "MODESET", "NOTE", "OBTAIN", "OPEN", "POINT", "POST", "PUT", "PUTX", "RDJFCB", "READ", "RETURN", "RPL", "SAVE", "SETRP", "SHOWCB", "SNAP", "SNAPX", "STAX", "STCKCONV", "STIMER", "STIMERM", "STORAGE", "STOW", "SWAREQ", "SYNADAF", "SYNCH", "SYSSTATE", "TESTCB", "TIME", "TPUT", "TGET", "TTIMER", "WAIT", "WRITE", "WTL", "WTO", "WTOR", "XCTL", "XCTLX", "YREGS", "ASMDREG", "CVT", "IEFTIOT1", "IHADCB", "IHAPSA", "IKJTCB"])


def _as_written(language: ScriptLanguage, lines: list[str]) -> bool:
    """Whether each line surely says what it was written to say. The store keeps neither a blank line in
    code nor the blanks before the line after it: an instruction then stands where a label belongs, and a
    control statement in column 1. And it may break a line after a semicolon, which matters where the rest
    was a comment, a string or a directive. REXX and C give columns no meaning."""
    if language == "JCL":
        first: bool | None = None
        for line in lines:
            if line.startswith(("//", "/*")):
                first = None
            elif first is None:
                first = line[:1].isspace()
            elif first and not line[:1].isspace():
                return False
        return True
    if language == "C":
        return not any(_C_BROKEN_RE.search(rest) or rest.count('"') % 2
                       for rest in (_C_APART_RE.sub("", line) for line in lines))
    if language != "HLASM":
        return True
    indented = [line for line in lines if line[:1].isspace() and line.strip()]
    used = {line.split()[0].upper() for line in indented}
    at = Counter(len(line) - len(line.lstrip()) for line in indented).most_common(1)
    continued = False
    for line in lines:
        if line.startswith(("*", ".*", "//", "/*")):
            continued = False
            continue
        if line.rstrip().endswith(";"):
            return False
        if not line[:1].isspace():
            words = line.split()
            if continued or len(words) < 2 or words[1].upper() not in _OPERATIONS | used:
                return False
            # A label may have the name of an operation. What follows then stands where the others' operations do.
            if words[0].upper() in _OPERATIONS and [line.index(words[1], len(words[0]))] != [n for n, _ in at]:
                return False
        continued = len(line) > 71 and not line[71].isspace()
    return True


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