"""The user's message versus the retrieval query, derived without a model call.

A long message searches its prose lines plus identifiers, so a raw paste never
reaches the embedder whole, and is elided head-and-tail around a visible marker
when over its prompt share. Nothing here logs any part of the message.
"""

from __future__ import annotations

import re
import string
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from rosetta import limits
from rosetta.agent.tokenizer import estimate_tokens
from rosetta.config import Settings
from rosetta.regexes import DOCNO_RE, MEMBER_RE, MSG_RE
from rosetta.retrieve.filters import (
    LETTERED_NUMBER_RE,
    find_members_folded,
    find_query_system_codes,
    member_text,
    parse_query,
    without_data_set_names,
    without_step_names,
)
from rosetta.zos_names import names_apart

if TYPE_CHECKING:
    from rosetta.ports import Tokenizer

# Message share of the prompt tokens left after fixed content; the rest is for excerpts.
MESSAGE_WINDOW_SHARE = 0.5
# Identifiers appended to the derived retrieval query, across all families.
MAX_DERIVED_IDENTIFIERS = limits.held("search.message_identifiers", 12)
# A prose line: at least this many tokens, this fraction plain words, not mostly capitals.
PROSE_MIN_TOKENS = 3
PROSE_WORD_FRACTION = 0.7
# A hex-dump line (this fraction hex words) contributes no identifiers.
HEX_LINE_FRACTION = 0.5
_HEX_WORD = re.compile(r"[0-9A-Fa-f]{4,}")
# Max characters per token of any tokenizer, bounding the first cut's remote count.
_MAX_CHARS_PER_TOKEN = 8
_FIT_ROUNDS = 4
_WORD = re.compile(r"[^\W\d_]+(?:['’-][^\W\d_]+)*")
# In a line that asks, the Hebrew hyphen (the maqaf, "־") joins a word's parts as "-" does.
_ASKING_WORD = re.compile(r"[^\W\d_]+(?:['’־-][^\W\d_]+)*")
# A question mark, or a Hebrew question or request word ("אי אפשר" is "impossible").
_ASKS_RE = re.compile(
    r"\?|(?<!\w)ו?(?:מה|מהו|מהי|מי|איך|כיצד|למה|מדוע|מתי|איפה|היכן|האם|איזה|איזו|כמה"
    r"|(?<!אי )אפשר|הסבר|הסבירי|תסביר|תסבירי|תבדוק|תבדקי|תעזור|תעזרי|עזרה|תראה|תראי|תן|תני)(?!\w)"
)
# How a line of code or output opens: a comment, JCL, a REXX instruction or assignment, a time
# stamp or date, the system log's record type, a job or message id. The leading signs are taken
# once and never given back (the possessive "*+"), so a line of signs is read in linear time.
_PASTED_OPENING_RE = re.compile(
    r"(?:[+$@.\[(<\s]|-(?!-))*+(?://|/\*|\*|--|#"
    r"|(?:say|call|exit|return|queue|push|parse|pull|address|trace)\b|[a-z][\w.$#@]*\s*="
    r"|\d{1,2}[:.]\d{2}[:.]\d{2}|\d{4}[-./]\d{2}|[a-z]{1,2}\s+\d{7}"
    r"|(?:\d{1,4}\s+)?[a-z$#@]{2}[a-z0-9$#@]*(?:\d{3}|\d{2}[a-z]\b))",
    re.IGNORECASE | re.ASCII,
)
# The id of the message that a question opens with. In a console log a time stamp, a job id or a "+" stands before it.
_ASKED_ABOUT_RE = re.compile(r"\A\s*\$?" + MSG_RE.pattern + r"(?=[\s,:-])", re.IGNORECASE)
_EDGE_PUNCTUATION = "\"'’“”()[]{}<>.,;:!?"


def retrieval_query_limit(settings: Settings) -> int:
    """`query_max_chars`, capped by the embed-input bound less the dense query prefix."""
    limit = settings.query_max_chars
    if settings.embed_max_input_chars > 0:
        limit = min(limit, settings.embed_max_input_chars - len(settings.dense_query_prefix))
    return max(1, limit)


def elision_marker(omitted: int) -> str:
    """The one visible mark for message text left out of the prompt."""
    return f"\n[... {omitted} characters of the pasted message omitted to fit the model window ...]\n"


def is_prose_line(line: str) -> bool:
    """True for a line that reads as the user's own sentence, not pasted output."""
    tokens = line.split()
    if len(tokens) < PROSE_MIN_TOKENS:
        return False
    upper = sum(1 for ch in line if ch.isupper())
    lower = sum(1 for ch in line if ch.islower())
    # Mostly capitals: console output, JCL, listings.
    if upper <= lower and _mostly_words(tokens, _WORD):
        return True
    # A line that asks counts the letters of a script without case against the capitals too: a
    # Hebrew question naming RACF is not console output.
    asked = _ASKED_ABOUT_RE.sub("", line)
    if _ASKS_RE.search(asked) is None or _PASTED_OPENING_RE.match(asked) is not None:
        return False
    return 2 * upper <= sum(1 for ch in line if ch.isalpha()) and _mostly_words(asked.split(), _ASKING_WORD)


def _mostly_words(tokens: list[str], word: re.Pattern[str]) -> bool:
    words = sum(1 for t in tokens if word.fullmatch(t.strip(_EDGE_PUNCTUATION)))
    return words >= PROSE_WORD_FRACTION * len(tokens)


def is_hex_line(line: str) -> bool:
    tokens = line.split()
    hex_words = sum(1 for t in tokens if _HEX_WORD.fullmatch(t))
    return bool(tokens) and hex_words >= HEX_LINE_FRACTION * len(tokens)


def _first_seen(text: str, pattern: re.Pattern[str]) -> list[str]:
    seen: dict[str, None] = {}
    for match in pattern.finditer(text):
        seen.setdefault(match.group(1), None)
    return list(seen)


type IdentifierFamily = Literal["message_id", "system_code", "member", "doc_number"]


@dataclass(frozen=True)
class PastedIdentifier:
    """One distinct identifier of a message: its family and its value as the shared pattern
    reads it (a completion code in canonical form), which is what a filter matches."""

    family: IdentifierFamily
    value: str


_ASCII_UPPER = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)


def pasted_identifiers(message: str) -> list[PastedIdentifier]:
    """Every distinct identifier of `message` by the derived query's patterns, in paste order.

    By line; within a line in the derived query's family order (message ids, completion codes,
    members, document numbers), each family by position (codes in canonical order). Hex-dump
    lines contribute none. `_identifier_terms` takes its capped list from the same patterns.
    ASCII only: a non-ASCII digit the patterns' digit class accepts, or a letter that upper-casing
    folds into ASCII (a ligature), never makes an identifier here."""
    seen: dict[PastedIdentifier, None] = {}
    for line in without_step_names(message).splitlines():
        if is_hex_line(line):
            continue
        found = (
            *(PastedIdentifier("message_id", v)
              for v in _first_seen(without_data_set_names(line).translate(_ASCII_UPPER), MSG_RE)),
            *(PastedIdentifier("system_code", v) for v in find_query_system_codes(line)),
            *(PastedIdentifier("member", v) for v in _first_seen(member_text(line), MEMBER_RE)),
            *(PastedIdentifier("doc_number", v) for v in _first_seen(names_apart(line), DOCNO_RE)),
        )
        for identifier in found:
            if identifier.value.isascii():
                seen.setdefault(identifier, None)
    return list(seen)


def _code_term(code: str) -> str:
    """A canonical system code spelled so the shared extraction reads it back."""
    if code.startswith("U") and len(code) == 5:
        return code
    if code.startswith("W") and len(code) == 4:
        return f"wait state {code[1:]}"
    return f"abend {code}"


def _identifier_terms(message: str, prose: str) -> list[str]:
    """Identifiers the prose lacks, by family and first occurrence, capped."""
    message = "\n".join(line for line in message.splitlines() if not is_hex_line(line))
    have = parse_query(prose)
    # Every member-shaped name, a record type's too: one the prose holds is not added again.
    known = {*have.message_ids, *have.system_codes, *find_members_folded(prose), *have.doc_ids}
    named = without_data_set_names(message)
    terms: list[str] = []
    for message_id in _first_seen(named.upper(), MSG_RE):
        if message_id not in known:
            terms.append(message_id)
    terms.extend(_code_term(c) for c in find_query_system_codes(message) if c not in known)
    # Case-sensitive pattern: the folded one admits every `step01` token of a listing.
    terms.extend(m for m in _first_seen(named, MEMBER_RE) if m not in known)
    terms.extend(d for d in _first_seen(names_apart(message), DOCNO_RE) if d not in known)
    return list(dict.fromkeys(terms))[:MAX_DERIVED_IDENTIFIERS]


def _lettered_numbers(message: str) -> list[str]:
    """Message numbers the shared pattern does not read (docs/retrieval.md section 7h), by first occurrence."""
    return _first_seen("\n".join(line for line in message.splitlines() if not is_hex_line(line)).upper(),
                       LETTERED_NUMBER_RE)


def _cut_at_word(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if not text[limit].isspace() and (space := cut.rfind(" ")) > 0:
        cut = cut[:space]
    return cut.rstrip()


def _select_prose(lines: list[str], room: int) -> str:
    """Prose lines that fit `room`: questions, then first and last, then the rest,
    whole (only the first choice may be cut), joined in original order."""
    last = len(lines) - 1
    order = sorted(
        range(len(lines)),
        key=lambda i: (0 if "?" in lines[i] else 1 if i in (0, last) else 2, i),
    )
    chosen: set[int] = set()
    used = 0
    for i in order:
        cost = len(lines[i]) + (1 if chosen else 0)
        if used + cost <= room:
            chosen.add(i)
            used += cost
        elif not chosen:
            return _cut_at_word(lines[i], max(0, room))
        elif "?" not in lines[i] and i not in (0, last):
            break  # the remainder is a contiguous head; stop at the first miss
    return " ".join(lines[i] for i in sorted(chosen))


def _prose_lines(message: str) -> list[str]:
    """The message's sentences. Where only the paste shows that a name is a job step's ("//S010 EXEC"),
    a sentence says "step" for it: without the paste it would name completion code 010."""
    return [" ".join((line if find_query_system_codes(line) == find_query_system_codes(named) else named).split())
            for line, named in zip(message.splitlines(), without_step_names(message).splitlines(), strict=True)
            if is_prose_line(line)]


def derive_retrieval_query(message: str, settings: Settings) -> str:
    """The message itself within `query_max_chars`; else prose plus identifiers, or its head.

    A derived form fits `retrieval_query_limit`; the caller's embed-bound check is the guard.
    """
    if len(message) <= settings.query_max_chars:
        return message
    limit = retrieval_query_limit(settings)
    lines = _prose_lines(message)
    terms = _identifier_terms(message, " ".join(lines))
    suffix = " ".join(terms)[:limit].rstrip()
    if not lines and not suffix:
        lines = [" ".join(message.split())]
    room = limit - (len(suffix) + 1 if suffix else 0)
    query = " ".join(part for part in (_select_prose(lines, room), suffix) if part)
    # These set no filter: they take only the places and the characters the rest leaves.
    lettered = [n for n in _lettered_numbers(message) if n not in query.upper()]
    for number in lettered[: MAX_DERIVED_IDENTIFIERS - len(terms)]:
        if len(query) + 1 + len(number) > limit:
            break
        query += f" {number}"
    return query


def _elide(message: str, keep: int) -> tuple[str, int]:
    """Head and tail around the marker, about `keep` characters, and the omitted count."""
    if keep >= len(message):
        return message, 0
    half = max(1, keep // 2)
    head_end, tail_start = half, len(message) - half
    slack = max(1, half // 5)
    if (newline := message.rfind("\n", head_end - slack, head_end)) > 0:
        head_end = newline
    if (newline := message.find("\n", tail_start, tail_start + slack)) > 0:
        tail_start = newline + 1
    head, tail = message[:head_end].rstrip(), message[tail_start:].lstrip()
    omitted = len(message) - len(head) - len(tail)
    return head + elision_marker(omitted) + tail, omitted


# Worst-case pricing: byte-level BPE caps at one token per UTF-8 byte, and dumps
# come close (~0.85/char on hex); only ordinary words get NATURAL_WORD_CHARS per token.
NATURAL_WORD_CHARS = 2
NATURAL_WORD_MAX = 15
_PRICED = re.compile(r"[A-Za-z0-9]+|\n|[ \t]{2,}|[^\sA-Za-z0-9]")


def conservative_tokens(text: str) -> int:
    """Upper-bound token price of `text`."""
    total = 0
    for match in _PRICED.finditer(text):
        run = match.group()
        if run[0].isascii() and run[0].isalnum():
            natural = (
                len(run) <= NATURAL_WORD_MAX
                and run.isalpha()
                and (run.islower() or run[1:].islower())
            )
            total += -(-len(run) // NATURAL_WORD_CHARS) if natural else len(run)
        elif run[0].isascii():
            total += 1
        else:
            total += len(run.encode("utf-8", "surrogatepass"))
    return total


# Added to the bound of a whole prompt: the word price above is an observation, not a proof.
UNCOUNTED_MARGIN = 0.02


def uncounted_prompt_tokens(texts: Iterable[str]) -> int:
    """The price of a prompt no server has counted: the upper bound of each message, also as a
    tokenizer that composes text first (NFC, which can lengthen it) reads it, its template
    overhead, and a margin."""
    total = sum(bound_tokens(text) + 8 for text in texts)
    return total + int(total * UNCOUNTED_MARGIN)


def bound_tokens(text: str) -> int:
    """The upper bound of one text, as written and as composed."""
    price = conservative_tokens(text)
    if not unicodedata.is_normalized("NFC", text):
        price = max(price, conservative_tokens(unicodedata.normalize("NFC", text)))
    return price


def fit_message(
    message: str, budget_tokens: int, tokenizer: Tokenizer | None = None
) -> tuple[str, int, int]:
    """`message` within `budget_tokens` (elided, never silently cut), its price, and omitted chars.

    Unconfirmed counts use `conservative_tokens`: the estimator prices a hex word as one token.
    """
    budget = max(1, budget_tokens)

    def price(text: str) -> int:
        if tokenizer is not None:
            counted = tokenizer.count_tokens(text)
            if getattr(tokenizer, "remote_confirmed", False):
                return max(counted, estimate_tokens(text))
        return conservative_tokens(text)

    keep = min(len(message), budget * _MAX_CHARS_PER_TOKEN)
    text, omitted = _elide(message, keep)
    tokens = price(text)
    rounds = 0
    while tokens > budget and keep > 2:
        rounds += 1
        # Halving after the proportional rounds guarantees termination.
        scaled = int(keep * budget / tokens * 0.95) if rounds <= _FIT_ROUNDS else keep // 2
        keep = max(2, min(scaled, keep - 1))
        text, omitted = _elide(message, keep)
        tokens = price(text)
    return text, tokens, omitted
