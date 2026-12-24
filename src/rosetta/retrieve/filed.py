# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Whether the served index holds an exact identifier at all (docs/retrieval.md section 3d).

The answer is about the whole collection, never a product or version, and errs one way: "absent"
only when no stored payload and no indexed word carries the identifier in any spelling known here,
no text states a range that covers it or prints a form with variable characters that could stand for
it, and no read was cut at its limit. The word index
proves it: the bm25 leg holds every word of every chunk, and a sparse search returns exactly the
points that share a word with it. Anything else is "filed" or "unknown", which claim nothing.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from itertools import combinations
from string import ascii_lowercase, ascii_uppercase
from typing import Literal

from qdrant_client import models

from rosetta.ports import BatchReader, Embedder

type NamedFamily = Literal["message_id", "system_code", "doc_number"]
type Verdict = Literal["filed", "absent", "unknown"]

# Chunks read to look for a range or a spelling of several words. A full page is a cut read.
READ_LIMIT = 128
# Filed neighbours that show a word nobody called a message to be one: distinct ids of its prefix.
NEIGHBOURS = 3
_READ_FIELDS = ["doc_id", "title", "heading_path", "text", "message_ids"]
_WIDEST_NUMBER = 5
_USER_CODES = 4096
_SUFFIXES = ("", *ascii_uppercase)
_SEVERITIES = ("", "I", "E", "W", "A", "D", "S")
_MESSAGE = re.compile(r"([A-Z]+)(\d+)([A-Z]?)")
_DASH = r"\-\N{HYPHEN}\N{NON-BREAKING HYPHEN}\N{EN DASH}\N{EM DASH}"
# "IEE012A - IEE195I", "ICE127I / through ICE133I"; a dash that opens the next line is a list's.
_THROUGH = rf"(?:[ \t]*[{_DASH}]\s*|\s+(?:to|through|thru)\s+)"
# What a text that holds a bare number says when the number is a completion code.
_OF_CODES = re.compile(
    r"abend|(?:completion|system|user)\s+codes?|אבנד|קודי?\s+(?:ה?סיום|ה?מערכת|ה?משתמש)", re.IGNORECASE)
# The letters manuals print for a character that varies, where any letter would find other identifiers.
_MARKS = "xnyzstcm"
_SECOND_MARKS = "xny"
_CAPITAL_MARK = re.compile("X|NN|YY")
# A form of a message or a manual's number: its first letter never varies and is a capital.
_LED_BY_A_CAPITAL = r"(?<!\w)[A-Z]\w+"
# Points that hold a manual's form letters. More than this many and its number cannot be decided.
BESIDE_LIMIT = 5000


@dataclass(frozen=True)
class NamedIdentifier:
    """An identifier as a question names it: `value` in the form the payload keeps (a completion
    code without its S, a form number with or without its edition). `cued`: a word beside it says
    what it is ("message IEF999I"); otherwise the index itself has to know its family."""

    family: NamedFamily
    value: str
    cued: bool = False


@dataclass(frozen=True)
class _Spelling:
    """What to look for: payload values, words that are the identifier, words whose text has to be
    read (`covers` decides), and words that show its family exists (`known` decides)."""

    field: str
    values: list[str]
    words: list[str]
    read: list[str]
    covers: Callable[[str], bool]
    near: list[str]
    known: Callable[[Sequence[models.ScoredPoint]], bool]
    # Words with variable characters that could stand for it, whether a text prints one (`stands`), and
    # words one of which the same text must hold too.
    forms: Sequence[str]
    stands: Callable[[str], bool]
    beside: Sequence[str] = ()


def _variable(body: str, fixed: int, letters: int, ends: Iterable[str] = ("",)) -> set[str]:
    """`body` in lower case with one or two runs of characters printed as a variable letter: IOAx711I,
    IEFxxxI, IEA49nnI, ZZQxnnnI. The first `fixed` characters never vary. One run takes any letter
    outside the first `letters` characters and a usual one there; so do two runs."""
    body, places, found = body.lower(), range(fixed, len(body) + 1), set[str]()
    closing = list(dict.fromkeys(end.lower() for end in ends))
    few = [end for end in closing if end in ("", *"ieawds", *"xnty")] or closing
    runs = list(combinations(places, 2))
    for low, high in runs:
        for mark in _MARKS if low < letters else ascii_lowercase:
            head = body[:low] + mark * (high - low) + body[high:]
            found.update(head + end for end in closing)
            for start, stop in runs:
                if start >= high and mark in _MARKS:
                    found.update(head[:start] + other * (stop - start) + head[stop:] + end
                                 for other in _SECOND_MARKS if start > high or other != mark for end in few)
    return found


def _printed(forms: set[str], word: str = r"\w+") -> Callable[[str], bool]:
    """Whether a text prints one of the forms as a form: the index folds case, and a variable
    character is a small letter, an X, or an N or Y written more than once."""

    def stands(text: str) -> bool:
        return any(one.lower() in forms and (not one.isupper() or _CAPITAL_MARK.search(one) is not None)
                   for one in re.findall(word, text))

    return stands


def _wild(prefix: str, digits: str, endings: Iterable[str]) -> list[str]:
    """The family forms manuals print, from the right: IEA49xx, ARC12nnI. At least one digit stays."""
    ends = list(endings)
    return [f"{prefix}{digits[:-n]}{mark * n}{end}"
            for n in range(1, len(digits)) for mark in "xn" for end in ends]


def _in_range(prefix: str, number: int, of: int, base: int = 10) -> Callable[[str], bool]:
    """Whether a text states a range that covers the number. One over nine tenths of all `of` numbers
    there can be names a whole volume or family, not its members, and covers nothing."""
    digit = r"\d" if base == 10 else "[0-9A-F]"
    one = rf"{prefix}({digit}{{2,{_WIDEST_NUMBER}}})[A-Z]?"
    stated = re.compile(
        rf"(?<!\w){one}{_THROUGH}(?:{prefix})?({digit}{{2,{_WIDEST_NUMBER}}})[A-Z]?(?!\w)", re.IGNORECASE)

    def covers(text: str) -> bool:
        ranges = ((int(match[1], base), int(match[2], base)) for match in stated.finditer(text))
        return any(low <= number <= high and high - low < 0.9 * of for low, high in ranges)

    return covers


def _block_ends(number: int, width: int) -> list[int]:
    """The numbers a printed range that covers this one begins or ends with, when it is a round one."""
    ends: set[int] = set()
    for power in range(1, width):
        block = 10 ** power
        low = number - number % block
        ends |= {low, low + 1, low + block - 1}
    return sorted(ends)


def _message(value: str) -> _Spelling:
    match = _MESSAGE.fullmatch(value)
    if match is None:
        raise ValueError("not a message identifier")
    prefix, digits, suffix = match.groups()
    number, width = int(digits), len(digits)
    bare = str(number)
    widths = [bare.zfill(n) for n in range(max(2, len(bare)), _WIDEST_NUMBER + 1)]
    ids = [f"{prefix}{n}{end}" for n in widths for end in _SUFFIXES]
    parted = [f"{n}{suffix}" for n in widths] if suffix else []
    hundred = number - number % 100
    # As written, and without the zeros a console adds.
    forms = set[str]().union(*(
        _variable(prefix + n, 1, len(prefix), _SUFFIXES) for n in {digits, bare.zfill(min(3, width))}))

    def known(points: Sequence[models.ScoredPoint]) -> bool:
        stored = {i for p in points for i in (p.payload or {}).get("message_ids") or ()}
        return sum(1 for i in stored if (m := _MESSAGE.fullmatch(i)) and m[1] == prefix) >= NEIGHBOURS

    return _Spelling(
        field="message_ids", values=ids,
        words=[*ids, *parted, *_wild(prefix, digits, dict.fromkeys(("", "I", suffix)))],
        read=[f"{prefix}{str(n).zfill(width)}{end}" for n in _block_ends(number, width)
              for end in dict.fromkeys((*_SEVERITIES, suffix))],
        covers=_in_range(prefix, number, 10 ** width),
        near=[f"{prefix}{str(n).zfill(width)}{end}" for n in range(hundred, hundred + 100)
              for end in dict.fromkeys((*_SEVERITIES[:5], suffix))],
        known=known, forms=sorted(forms), stands=_printed(forms, _LED_BY_A_CAPITAL),
    )


def _code(value: str) -> _Spelling:
    kind = value[0] if value[0] in "UW" and len(value) > 3 else "S"
    code = value if kind == "S" else value[1:]
    plain = code.lstrip("0") or "0"
    families = [*_wild("", code, ("",)), *(["X" + code[1:]] if kind == "S" else [])]
    base = 10 if kind == "U" else 16
    number, width = int(code, base), len(code)
    ends = [code[:-1] + end for end in ("0", "1", "9" if base == 10 else "F")]
    if kind == "U":
        ends += [str(n).zfill(width) for n in _block_ends(number, width)]
    ranged = _in_range(f"{kind}?", number, _USER_CODES if kind == "U" else base ** width, base)
    # A bare number or family is everywhere: it counts in a text that speaks of codes.
    bare = re.compile(rf"(?<!\w)(?:0*{plain}|{'|'.join(families)})(?!\w)", re.IGNORECASE)

    def covers(text: str) -> bool:
        return _OF_CODES.search(text) is not None and (bare.search(text) is not None or ranged(text))

    alone = set[str]().union(*(_variable(form, 0, 0) for form in {code, code.zfill(4)}))
    led = _printed({f"{kind.lower()}{form}" for form in alone})
    unled = _printed(alone)

    def stands(text: str) -> bool:
        return led(text) or (_OF_CODES.search(text) is not None and unled(text))

    return _Spelling(
        field="system_codes", values=[value],
        words=[f"{kind}{form}" for form in (code, plain, *families)],
        read=list(dict.fromkeys([
            code, plain, *families, *(f"{lead}{end}" for end in ends for lead in ("", kind))])),
        covers=covers, near=[], known=lambda _points: False,
        forms=sorted({*alone, *(f"{kind.lower()}{form}" for form in alone)}), stands=stands,
    )


def _document(value: str) -> _Spelling:
    form, number = value.split("-")[:2]
    stem = f"{form}-{number}"
    printed = re.compile(rf"(?<!\w){form}[\s{_DASH}]*{number}(?!\d)", re.IGNORECASE)
    numbers, series = _variable(number, 0, 0), _variable(form, 1, len(form) - 2)
    joined = {*(form.lower() + n for n in numbers), *(s + number for s in series)}
    parted = re.compile(rf"(?<!\w)([A-Z][A-Za-z]{{1,3}}\w\w)[\s{_DASH}]*(\w{{4}})(?!\w)")

    def stands(text: str) -> bool:
        return any(
            (s.lower() in series and (n == number or n.lower() in numbers)) or (s == form and n.lower() in numbers)
            for s, n in parted.findall(text))
    return _Spelling(
        field="doc_id", values=[stem, *(f"{stem}-{n:02d}" for n in range(100))],
        words=[f"{form}{number}", *(f"{form}{number}{n:02d}" for n in range(100))],
        read=[number], covers=lambda text: printed.search(text) is not None,
        near=[form], known=bool, forms=sorted({number, *numbers, *joined}), stands=stands,
        beside=sorted({form.lower(), *series, *joined}),
    )


_SPELLINGS: dict[NamedFamily, Callable[[str], _Spelling]] = {
    "message_id": _message, "system_code": _code, "doc_number": _document,
}


def _text(point: models.ScoredPoint) -> str:
    payload = point.payload or {}
    return "\n".join(str(payload.get(key) or "") for key in ("doc_id", "title", "heading_path", "text"))


async def read_filed(
    client: BatchReader, embedder: Embedder, collection: str, names: Sequence[NamedIdentifier],
) -> list[Verdict]:
    """One verdict for each name, in order, from at most three requests over the whole collection. Any
    failure is raised: a caller that catches it knows nothing."""

    async def by_words(
        wanted: Sequence[Sequence[str]], limit: int, fields: list[str] | None = None,
    ) -> list[models.QueryRequest]:
        vectors = await asyncio.to_thread(embedder.sparse_query, [" ".join(words) for words in wanted])
        if len(vectors) != len(wanted) or not all(indices for indices, _ in vectors):
            raise ValueError("the word encoder read no word")
        return [
            models.QueryRequest(
                query=models.SparseVector(indices=list(indices), values=list(values)),
                using="bm25", limit=limit, with_payload=fields or False)
            for indices, values in vectors
        ]

    async def found(requests: list[models.QueryRequest]) -> list[list[models.ScoredPoint]]:
        answers = await client.query_batch_points(collection, requests=requests)
        if len(answers) != len(requests):
            raise ValueError("a batch answered in part")
        return [list(answer.points) for answer in answers]

    spelled = [_SPELLINGS[name.family](name.value) for name in names]
    if not spelled:
        return []
    stored = [
        models.QueryRequest(
            filter=models.Filter(must=[
                models.FieldCondition(key=s.field, match=models.MatchAny(any=s.values))]),
            limit=1, with_payload=False)
        for s in spelled
    ]
    first = await found([*stored, *await by_words([s.words for s in spelled], 1)])
    at = len(spelled)
    left = [i for i in range(at) if not first[i] and not first[at + i]]
    verdicts: list[Verdict] = ["unknown" if i in left else "filed" for i in range(at)]
    if not left:
        return verdicts
    doubted = [i for i in left if not names[i].cued and spelled[i].near]
    second = await found([
        *await by_words([spelled[i].read for i in left], READ_LIMIT, _READ_FIELDS),
        *(await by_words([spelled[i].near for i in doubted], READ_LIMIT, _READ_FIELDS) if doubted else []),
    ])
    near = dict(zip(doubted, second[len(left):], strict=True))
    for i, points in zip(left, second[:len(left)], strict=True):
        spelling = spelled[i]
        if any(spelling.covers(_text(point)) for point in (*points, *near.get(i, ()))):
            verdicts[i] = "filed"
        elif len(points) < READ_LIMIT and (names[i].cued or spelling.known(near.get(i, ()))):
            verdicts[i] = "absent"
    # Only what would be claimed is looked up in every form that could stand for it.
    claimed = [i for i in left if verdicts[i] == "absent"]
    if not claimed:
        return verdicts
    printed = await by_words([spelled[i].forms for i in claimed], READ_LIMIT, _READ_FIELDS)
    crowded = [i for i in claimed if spelled[i].beside]
    beside = await by_words([spelled[i].beside for i in crowded], BESIDE_LIMIT) if crowded else []
    for i, words in zip(crowded, beside, strict=True):
        at_form = claimed.index(i)
        printed[at_form] = printed[at_form].model_copy(update={"prefetch": [
            models.Prefetch(query=words.query, using=words.using, limit=BESIDE_LIMIT)]})
    beyond = [words.model_copy(update={"limit": 1, "offset": BESIDE_LIMIT}) for words in beside]
    third = await found([*printed, *beyond])
    cut = {i for i, points in zip(crowded, third[len(claimed):], strict=True) if points}
    for i, points in zip(claimed, third[:len(claimed)], strict=True):
        if any(spelled[i].stands(_text(point)) for point in points):
            verdicts[i] = "filed"
        elif len(points) >= READ_LIMIT or i in cut:
            verdicts[i] = "unknown"
    return verdicts
