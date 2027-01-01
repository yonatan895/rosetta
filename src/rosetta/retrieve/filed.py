# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Whether the served index holds an exact identifier at all (docs/retrieval.md section 3d).

The answer is about the whole collection, never a product or version, and errs one way: "absent"
only when no stored payload and no indexed word carries the identifier in any spelling known here,
no text states a range or list of numbers that holds it or prints a form with a fixed digit that could
stand for it, and no read was cut at its limit. The word index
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

from rosetta.ports import Embedder
from rosetta.retrieve.index_door import PassageReader

type NamedFamily = Literal["message_id", "system_code", "doc_number"]
type Verdict = Literal["filed", "absent", "unknown"]

# Chunks read to look for a range or a spelling of several words. A full page is a cut read.
READ_LIMIT = 128
# Filed neighbours that show a word nobody called a message to be one: distinct ids of its prefix.
NEIGHBOURS = 3
_READ_FIELDS = ["doc_id", "title", "heading_path", "text", "message_ids"]
_WIDEST_NUMBER = 5
_SUFFIXES = ("", *ascii_uppercase)
_SEVERITIES = ("", "I", "E", "W", "A", "D", "S")
_MESSAGE = re.compile(r"([A-Z]+)(\d+)([A-Z]?)")
_DASH = r"\-\N{HYPHEN}\N{NON-BREAKING HYPHEN}\N{EN DASH}\N{EM DASH}"
# "IEE012A - IEE195I", "ICE127I / through ICE133I"; a dash that opens the next line is a list's.
_THROUGH = rf"(?:[ \t]*[{_DASH}]\s*|\s+(?:to|through|thru)\s+)"
# What a text that holds a bare number says when the number is a completion code.
_OF_CODES = re.compile(
    r"abend|(?:completion|system|user)\s+codes?|אבנד|קודי?\s+(?:ה?סיום|ה?מערכת|ה?משתמש)", re.IGNORECASE)
# The letters manuals print for a character that varies: the usual ones, and two side by side.
_MARKS = "xnyzstcm"
_MARK_PAIRS = (("x", "n"), ("x", "y"), ("x", "s"), ("n", "x"), ("n", "s"), ("s", "n"), ("m", "n"), ("m", "s"))
_FORM_ENDS = ("", "i", "e", "w", "a", "d", "s", "x", "n", "t", "y", "c", "l", "m")
_CAPITAL_MARK = re.compile("X|NN|YY")
# A form of a message or a manual's number: its first letter never varies and is a capital.
_LED_BY_A_CAPITAL = r"(?<!\w)[A-Z]\w+"
# Points that hold a manual's form letters or a message's prefix. More than this many: not decided.
BESIDE_LIMIT = 5000
# A range is found by its ends: every number this near, and the round ones of the whole width.
_RANGE_REACH = 1000
# A range of manuals names the volumes of one title.
_BOOK_RANGE_REACH = 30


@dataclass(frozen=True)
class NamedIdentifier:
    """An identifier as a question names it: `value` in the form the payload keeps (a completion
    code without its S, a form number with or without its edition). `cued`: a word beside it says
    what it is ("message IEF999I"); otherwise the index itself has to know its family."""

    family: NamedFamily
    value: str
    cued: bool = False


@dataclass(frozen=True)
class _Read:
    """Texts to read before a name is called absent: those with one of `words`, and with one of `beside`
    when it is given. `documents` says whether a text documents the name."""

    words: Sequence[str]
    documents: Callable[[str], bool]
    beside: Sequence[str] = ()


@dataclass(frozen=True)
class _Spelling:
    """What to look for: payload values, words that are the identifier, words that show its family
    exists (`known` decides), and the texts to read last."""

    field: str
    values: list[str]
    words: list[str]
    near: list[str]
    known: Callable[[Sequence[models.ScoredPoint]], bool]
    reads: list[_Read]


def _variable(body: str, fixed: int, letters: int, end: str | None = None) -> set[str]:
    """`body` in lower case with characters printed as a variable letter: one run of them (IOAx711I,
    IEA49nnI), or two (IGC0xnnn, IOAx03nE). The first `fixed` characters never vary, and the first
    `letters` only with a usual letter. `end`: its type letter, which may be any; None: it has none.
    At least one digit stays: a form without one names a whole prefix and documents no message."""
    body, found = body.lower(), set[str]()
    ends = ("",) if end is None else tuple(dict.fromkeys((*_FORM_ENDS, end.lower())))
    few = ("",) if end is None else tuple(dict.fromkeys(("", "i", end.lower())))
    runs = list(combinations(range(fixed, len(body) + 1), 2))
    for low, high in runs:
        for mark in ascii_lowercase if low >= letters else _MARKS:
            found.update(body[:low] + mark * (high - low) + body[high:] + last
                         for last in (ends if mark in _MARKS else few))
        for start, stop in runs:
            for first, second in _MARK_PAIRS if start == high else _MARK_PAIRS[:2] if start > high else ():
                form = body[:low] + first * (high - low) + body[high:start] + second * (stop - start) + body[stop:]
                found.update(form + last for last in ends)
    return {form for form in found if any(char.isdigit() for char in form)}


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


def _in_range(kind: str, number: int, base: int) -> Callable[[str], bool]:
    """Whether a text states a range of completion codes that holds the number."""
    digit = r"\d" if base == 10 else "[0-9A-F]"
    end = rf"{kind}?({digit}{{2,{_WIDEST_NUMBER}}})"
    stated = re.compile(rf"(?<!\w){end}{_THROUGH}{end}(?!\w)", re.IGNORECASE)
    return lambda text: any(int(low, base) <= number <= int(high, base) for low, high in stated.findall(text))


def _in_numbers(prefix: str, numbers: Iterable[str]) -> Callable[[str], bool]:
    """Whether a text that names the prefix prints the number, bare or in a range: "EEQX100E to EEQX503E",
    "IST1052 - 1056I", or "IKJ" in one cell and "52300-52599" or "100-1FF" in another. An end without the
    prefix has the number's own width."""
    named = re.compile(rf"(?<!\w){prefix}(?![A-Za-z_])")
    before, after = r"(?<![\w-])(?<!\d[.,])", r"(?![\w-]|[.,]\d)"
    end = rf"(\$?{prefix})?(\d{{2,{_WIDEST_NUMBER}}})[A-Z]?"
    stated = re.compile(f"{before}{end}{_THROUGH}{end}{after}")
    alone = [(digits, re.compile(f"{before}{digits}[A-Z]?{after}"),
              re.compile(rf"{before}(\d[0-9A-F]{{{len(digits) - 1}}}){_THROUGH}([0-9A-F]{{{len(digits)}}}){after}"))
             for digits in numbers]

    def documents(text: str) -> bool:
        if named.search(text) is None:
            return False
        for first, low, second, high in stated.findall(text):
            if any(int(low) <= int(digits) <= int(high) and (first or second or len(low) == len(high) == len(digits))
                   for digits, _, _ in alone):
                return True
        return any(
            bare.search(text) is not None or any(low <= digits <= high for low, high in hexadecimal.findall(text))
            for digits, bare, hexadecimal in alone)

    return documents


def _range_ends(prefix: str, digits: str, suffix: str) -> tuple[list[str], list[str]]:
    """The words of a range that holds the number: its low end or the prefix alone, and its high end."""
    number, width = int(digits), len(digits)
    unit = max(100, 10 ** (width - 2))
    ends = {n: tuple(dict.fromkeys((*_SEVERITIES, suffix)))
            for n in range(max(0, number - _RANGE_REACH), min(10 ** width, number + _RANGE_REACH + 1))}
    ends |= {n: _SUFFIXES for start in range(0, 10 ** width, unit) for n in (start, start + 1, start + unit - 1)}
    low = [f"{prefix}{str(n).zfill(width)}{end}" for n, letters in ends.items() if n <= number for end in letters]
    high = [f"{lead}{str(n).zfill(width)}{end}" for n, letters in ends.items() if n >= number
            for lead, few in ((prefix, letters), ("", dict.fromkeys(("", "I", suffix)))) for end in few]
    step = 16 ** (width - 2)
    return [prefix, *low], [*high, *(f"{n:0{width}x}" for n in range(step - 1, 16 ** width, step))]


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
    written = sorted({digits, bare.zfill(min(3, width))})
    forms = set[str]().union(*(_variable(prefix + n, 1, len(prefix), suffix) for n in written))
    ranges = [_range_ends(prefix, n, suffix) for n in written]

    def known(points: Sequence[models.ScoredPoint]) -> bool:
        stored = {i for p in points for i in (p.payload or {}).get("message_ids") or ()}
        return sum(1 for i in stored if (m := _MESSAGE.fullmatch(i)) and m[1] == prefix) >= NEIGHBOURS

    return _Spelling(
        field="message_ids", values=ids,
        words=[*ids, *parted],
        near=[f"{prefix}{str(n).zfill(width)}{end}" for n in range(hundred, hundred + 100)
              for end in dict.fromkeys((*_SEVERITIES[:5], suffix))],
        known=known,
        reads=[_Read(sorted(forms), _printed(forms, _LED_BY_A_CAPITAL)),
               *(_Read(high, _in_numbers(prefix, written), low) for low, high in ranges)],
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
        ends += [str(n).zfill(width) for block in (10, 100, 1000) for low in (number - number % block,)
                 for n in (low, low + 1, low + block - 1)]
    ranged = _in_range(kind, number, base)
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
        near=[], known=lambda _points: False,
        reads=[
            _Read(list(dict.fromkeys([
                code, plain, *families, *(f"{lead}{end}" for end in ends for lead in ("", kind))])), covers),
            _Read(sorted({*alone, *(f"{kind.lower()}{form}" for form in alone)}), stands)],
    )


def _document(value: str) -> _Spelling:
    form, number = value.split("-")[:2]
    stem = f"{form}-{number}"
    printed = re.compile(rf"(?<!\w){form}[\s{_DASH}]*{number}(?!\d)", re.IGNORECASE)
    end = r"(\d{4})(?:-\d\d)?"
    stated = re.compile(rf"(?<!\w){form}[\s{_DASH}]*{end}{_THROUGH}(?:{form}[\s{_DASH}]*)?{end}(?!\w)", re.IGNORECASE)
    # The number, or the high end of a range that holds it.
    ends = [f"{n:04d}" for n in range(int(number), min(10_000, int(number) + _BOOK_RANGE_REACH + 1))]
    numbers, series = _variable(number, 0, 0), _variable(form, 1, len(form) - 2)
    joined = {*(form.lower() + n for n in numbers), *(s + number for s in series)}
    parted = re.compile(rf"(?<!\w)([A-Z][A-Za-z]{{1,3}}\w\w)[\s{_DASH}]*(\w{{4}})(?!\w)")

    def stands(text: str) -> bool:
        return any(
            (s.lower() in series and (n == number or n.lower() in numbers)) or (s == form and n.lower() in numbers)
            for s, n in parted.findall(text))

    def covers(text: str) -> bool:
        return printed.search(text) is not None or any(low <= number <= high for low, high in stated.findall(text))

    return _Spelling(
        field="doc_id", values=[stem, *(f"{stem}-{n:02d}" for n in range(100))],
        words=[f"{form}{number}", *(f"{form}{number}{n:02d}" for n in range(100))],
        near=[form], known=bool,
        reads=[_Read(ends, covers, [form]),
               _Read(sorted({number, *numbers, *joined}), stands, sorted({form.lower(), *series, *joined}))],
    )


_SPELLINGS: dict[NamedFamily, Callable[[str], _Spelling]] = {
    "message_id": _message, "system_code": _code, "doc_number": _document,
}


def _text(point: models.ScoredPoint) -> str:
    payload = point.payload or {}
    return "\n".join(str(payload.get(key) or "") for key in ("doc_id", "title", "heading_path", "text"))


async def read_filed(
    client: PassageReader, embedder: Embedder, collection: str, names: Sequence[NamedIdentifier],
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
    # A word that nothing in the question calls an identifier counts only in a family the index knows.
    doubted = [i for i in left if not names[i].cued and spelled[i].near]
    family = await found(await by_words(
        [spelled[i].near for i in doubted], READ_LIMIT, _READ_FIELDS)) if doubted else []
    known = {i for i, points in zip(doubted, family, strict=True) if spelled[i].known(points)}
    reads = [(i, read) for i in left if names[i].cued or i in known for read in spelled[i].reads]
    if not reads:
        return verdicts
    texts = await by_words([read.words for _, read in reads], READ_LIMIT, _READ_FIELDS)
    joined = [at_read for at_read, (_, read) in enumerate(reads) if read.beside]
    beside = await by_words([reads[at_read][1].beside for at_read in joined], BESIDE_LIMIT) if joined else []
    for at_read, words in zip(joined, beside, strict=True):
        texts[at_read] = texts[at_read].model_copy(update={"prefetch": [
            models.Prefetch(query=words.query, using=words.using, limit=BESIDE_LIMIT)]})
    beyond = [words.model_copy(update={"limit": 1, "offset": BESIDE_LIMIT}) for words in beside]
    last = await found([*texts, *beyond])
    cut = {at_read for at_read, points in enumerate(last[:len(reads)]) if len(points) >= READ_LIMIT}
    cut |= {at_read for at_read, points in zip(joined, last[len(reads):], strict=True) if points}
    for i in {i for i, _ in reads}:
        own = [at_read for at_read, (name, _) in enumerate(reads) if name == i]
        if any(reads[at_read][1].documents(_text(point)) for at_read in own for point in last[at_read]):
            verdicts[i] = "filed"
        elif cut.isdisjoint(own):
            verdicts[i] = "absent"
    return verdicts
