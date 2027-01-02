# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Identifiers of a question that no indexed text holds (docs/agent.md#not-filed).

With ANSWER_NOT_FILED_ENABLED on, the exact identifiers a turn asks about are looked up over the
whole served index (`retrieve.filed`). For one that is proved absent the model reads a refusal
before anything else, and the reader one line, both written here. When the whole question is about
absent identifiers the model gets the nearest pages as titles, not as passages. Everything that is
not proved claims nothing: a lookup that failed, ran out of time or was cut, and a word that may be
something else. The log gets the type of a lookup's error and nothing of the question.
"""

from __future__ import annotations

import asyncio
import logging
import re
import string
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

from rosetta.agent.answer import DECLINE_PREFIX
from rosetta.agent.core_ports import FiledReader
from rosetta.agent.manual_access import READABLE
from rosetta.agent.user_message import is_hex_line
from rosetta.config import Settings
from rosetta.logs import error_type
from rosetta.regexes import DOCNO_RE, MSG_RE
from rosetta.retrieve.filed import NamedIdentifier
from rosetta.retrieve.filters import find_query_system_codes, without_step_names
from rosetta.retrieve.hebrew import DEFAULT_PREFIXES
from rosetta.retrieve.query import SearchHit
from rosetta.zos_names import names_apart

log = logging.getLogger(__name__)

# Identifiers looked up in one turn, and the time all of it may take. Past either, nothing is said
# of the rest: the line never claims to be complete.
NAMES_MAX: Final = 24
BUDGET_S: Final = 2.0
# Identifiers the reader's line names; the model's text names them all.
LINE_MAX: Final = 8
TITLES_MAX: Final = 5

# What the answer log line, the terminal frame and the feedback record count, only on a turn that
# looked something up.
NOT_FILED_COUNTS: Final = ("not_filed_checked", "not_filed", "not_filed_alone", "not_filed_failed")

# The reader's line (accepted 2026-12-24). It opens the answer; set by code, never by the model.
LINE_START: Final = "Not in the indexed manuals: "
LIMITED_START: Final = f"Not in {READABLE}: "
LINE_MORE: Final = ", +{count} more"
# The line in an assistant message that a client sends back.
LINE_PATTERN: Final = rf"(?:{re.escape(LINE_START)}|{re.escape(LIMITED_START)})[A-Z0-9-]+(?:, [A-Z0-9-]+)*(?:, \+\d+ more)?\."
# The model's text (accepted 2026-12-24), the first thing in the turn's message.
REFUSAL: Final = (
    "Not in the indexed manuals: {ids}. Code searched every indexed page for each identifier named "
    "here, in all its spellings, and no page documents it. You may repeat what the question, a text "
    "pasted into it, or a record or live read supplied with this turn states about such an identifier; "
    "say that it comes from there. Say nothing else about what it means, what causes it or how to respond "
    "to it: not from memory, not from its prefix or number, and not from an excerpt about another "
    "identifier."
)
REFUSAL_REST: Final = (
    " Say that it is not in the indexed manuals, and answer the rest of the question from the evidence "
    "supplied.")
REFUSAL_ALONE: Final = (
    " The whole question is about it and states nothing about it, so no excerpt is supplied. Decline. Begin your "
    f'reply with one line that is exactly "{DECLINE_PREFIX}" followed by the identifier.'
)
REFUSAL_TITLES: Final = (
    " These are the nearest pages by title only. They are not about it; you may name them as places to "
    "look:\n{titles}"
)

_ASCII_UPPER = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# A word straight before an identifier-shaped token that makes it something else.
_THING_BEFORE = _words(
    "job jobs jobname step stepname proc procedure volume volumes volser vol dataset datasets set member "
    "members library program programs pgm module modules csect user users userid ticket incident case "
    "change terminal lu node host system sysid lpar region transaction tran queue table field variable "
    "label macro exit class group profile started task stc "
    "ג'וב עבודה צעד שלב תוכנית תכנית תוכנה מודול משתמש כרך קובץ ספרייה ספריה איבר טבלה שדה מסוף תקלה קריאה"
)
# What `names_apart` leaves standing alone of "in-IEF999I" in Hebrew: it says nothing about the name.
_PREFIXES = frozenset(DEFAULT_PREFIXES)
# Words beside it that say it is a message, or a manual's number.
_MESSAGE_BEFORE = _words("message messages msg msgs msgid error הודעה הודעת הודעות ההודעה שגיאה שגיאת השגיאה")
_MESSAGE_AFTER = _words("message messages msg mean means אומר אומרת")
_BOOK_BESIDE = _words(
    "book manual publication document documents number form edition guide reference "
    "ספר הספר מדריך המדריך מסמך המסמך חוברת פרסום")
# Passed over on the way to the word that says it: "message id IEF999I", "meaning of IEF999I".
_BETWEEN = _PREFIXES | _words("id ids identifier number no code the a an of is called named מספר של עם את")
_MEANING_BEFORE = _words("meaning explain משמעות המשמעות הסבר")
# The only words a question wholly about an identifier may hold beside it. Any other word, a number
# included, may state something about it: then the model is not asked to decline.
_LABELS = _BOOK_BESIDE | _words(
    "message messages msg msgs msgid id identifier code codes abend abends completion number "
    "הודעה הודעת הודעות ההודעה קוד אבנד מספר")
_CODE_LABELS = _words("system user סיום מערכת משתמש")
_ASKS = _words(
    "what what's whats how why explain describe meaning summarize "
    "מה מהי מהו למה מדוע איך כיצד הסבר הסבירו תסביר להסביר משמעות המשמעות סכם")
_PLAIN = _PREFIXES | _words(
    "does do did is are mean means say says about of the a an in on for to me i we you can could should please "
    "tell and or cause causes respond response handle fix resolve look up find manual manuals mvs ibm zos z os "
    "של את על עם אומר אומרת אומרים אפשר בבקשה לי אני לעשות עושים לטפל מטפלים לתקן פותרים")

_WORD_BEFORE = re.compile(r"([^\W_]+(?:'[^\W_]+)?)[\s\"':#(\[]*\Z")
_WORD_AFTER = re.compile(r"[\s\"')\]:,]*([^\W_]+)")
# Written into a longer name or a value: a data set qualifier, KEY=value, a path, NAME(member).
_JOINED_BEFORE = re.compile(r"(?:[.=/\\_@&%+-]|\w\()\Z")
_JOINED_AFTER = re.compile(r"[/\\_@=(+-]|\.\w")
_CODE_PHRASE = (
    r"(?:(?:system|user)\s+)?(?:abend(?:ed|s)?|(?:completion|abend|system)\s+codes?|wait\s+state|אבנד)")
_CODE_BESIDE = re.compile(
    rf"(?<!\w){_CODE_PHRASE}(?:\s+codes?)?(?:\s+(?:with|of|is|קוד))?[\s:=]*(?:S|U)?([0-9A-F]{{3,4}})(?!\w)"
    r"|(?<!\w)(?:S([0-9A-F]{3})|U(\d{4}))\s+abends?(?!\w)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _Named:
    name: NamedIdentifier
    start: int
    end: int


def _word(match: re.Match[str] | None) -> str:
    return "" if match is None else match[1].casefold()


def _beside(line: str, start: int, end: int) -> tuple[str, str]:
    """The word that says what the token is, before it (past "id", "number", "of") and after it."""
    before = line[:start]
    while (word := _word(found := _WORD_BEFORE.search(before))) in _BETWEEN and found is not None:
        before = before[: found.start()]
    return word, _word(_WORD_AFTER.match(line, end))


def _joined(line: str, start: int, end: int) -> bool:
    return bool(_JOINED_BEFORE.search(line[max(0, start - 2):start]) or _JOINED_AFTER.match(line, end))


def _named_in(line: str) -> list[_Named]:
    """What one line names and is certainly, or by the index's own evidence may be, an identifier."""
    upper = line.translate(_ASCII_UPPER)
    found: list[_Named] = []
    for match in MSG_RE.finditer(upper):
        value = match[1]
        before, after = _beside(line, *match.span(1))
        if not value.isascii() or _joined(line, *match.span(1)) or before in _THING_BEFORE:
            continue
        cued = bool({before} & (_MESSAGE_BEFORE | _MEANING_BEFORE) or after in _MESSAGE_AFTER)
        if cued or sum(ch.isdigit() for ch in value) >= 3:
            found.append(_Named(NamedIdentifier("message_id", value, cued), *match.span(1)))
    codes = find_query_system_codes(line)
    for match in _CODE_BESIDE.finditer(upper):
        group = next(n for n in (1, 2, 3) if match[n])
        written = match[group]
        value = next((c for c in (written, f"U{written}", f"W{written}") if c in codes), None)
        # S000 and U0000 are what a step that did not abend reports.
        if value is not None and written.strip("0") and value.isascii():
            at = match.start(group)
            at -= upper[at - 1:at] in ("S", "U")
            found.append(_Named(NamedIdentifier("system_code", value, True), at, match.end(group)))
    for match in DOCNO_RE.finditer(upper):
        before, after = _beside(line, *match.span(1))
        if not match[1].isascii() or _joined(line, *match.span(1)) or before in _THING_BEFORE:
            continue
        cued = bool({before, after} & _BOOK_BESIDE)
        found.append(_Named(NamedIdentifier("doc_number", match[1], cued), *match.span(1)))
    return found


def named_identifiers(text: str) -> tuple[list[NamedIdentifier], str]:
    """The identifiers a text names, each once in order, and the text without them. A token called
    a message once is one everywhere."""
    names: dict[tuple[str, str], NamedIdentifier] = {}
    rest: list[str] = []
    for line in without_step_names(names_apart(text)).splitlines():
        kept = line
        for one in [] if is_hex_line(line) else sorted(_named_in(line), key=lambda n: -n.start):
            kept = f"{kept[:one.start]} {kept[one.end:]}"
        rest.append(kept)
        for one in [] if is_hex_line(line) else sorted(_named_in(line), key=lambda n: n.start):
            key = (one.name.family, one.name.value)
            if key not in names or one.name.cued:
                names[key] = one.name
    return list(names.values()), "\n".join(rest)


def _only_asks(rest: str, names: Sequence[NamedIdentifier]) -> bool:
    """Whether what a message holds beside its identifiers is a plain question and states nothing:
    each sentence is labels ("message IEF999X"), or plain words around one that asks."""
    labels = _LABELS | _CODE_LABELS if all(name.family == "system_code" for name in names) else _LABELS
    for sentence in re.split(r"[.!?:;\n]+", rest):
        words = {word.casefold() for word in re.findall(r"[^\W_]+(?:'[^\W_]+)?", sentence)}
        if not words <= (labels | _ASKS | _PLAIN if words & _ASKS else labels):
            return False
    return True


@dataclass(frozen=True)
class NotFiled:
    """One turn's lookups. `names` are proved absent; `alone`: the whole question is about them.
    `failed`: the lookups did not finish, so nothing is claimed. `limited`: they saw what the user may read."""

    checked: int
    names: tuple[str, ...] = ()
    alone: bool = False
    failed: bool = False
    limited: bool = False

    def line(self) -> str | None:
        """The reader's line, or None when nothing is proved absent."""
        if not self.names:
            return None
        more = len(self.names) - LINE_MAX
        return ((LIMITED_START if self.limited else LINE_START) + ", ".join(self.names[:LINE_MAX])
                + (LINE_MORE.format(count=more) if more > 0 else "") + ".")

    def refusal(self, titles: Iterable[str] = (), *, alone: bool = False) -> str:
        """The model's text; `alone` when the prompt holds no excerpt because of it."""
        text, rest = REFUSAL.format(ids=", ".join(self.names)), REFUSAL_REST
        if self.limited:
            text, rest = (said.replace("the indexed manuals", READABLE).replace("every indexed page", f"every page of {READABLE}")
                          for said in (text, rest))
        if not alone:
            return text + rest
        shown = "\n".join(f"- {title}" for title in list(dict.fromkeys(titles))[:TITLES_MAX])
        return text + REFUSAL_ALONE + (REFUSAL_TITLES.format(titles=shown) if shown else "")

    def counts(self) -> dict[str, int]:
        return dict(zip(NOT_FILED_COUNTS, (
            self.checked, len(self.names), int(self.alone), int(self.failed)), strict=True))


_LINE_ABOVE = re.compile(rf"\A\s*{LINE_PATTERN}\s*(?:\n|\Z)")


def below_line(answer: str) -> str:
    """An answer without the reader's line that opens it: what the model wrote, for a test of it."""
    return _LINE_ABOVE.sub("", answer, count=1)


def titles_of(hits: Sequence[SearchHit]) -> list[str]:
    return [" ".join(hit.cite.split()) for hit in hits]


async def look_up(
    message: str, anchor: str | None, *, read: FiledReader, settings: Settings,
) -> NotFiled | None:
    """The outcome for a turn's own message and the earlier one it leans on; None when they name
    nothing to look up. Never raises for a lookup: a failure claims nothing."""
    own, rest = named_identifiers(message)
    earlier = named_identifiers(anchor)[0] if anchor else []
    names = list({(n.family, n.value): n for n in (*earlier, *own)}.values())
    if not names:
        return None
    asked = names[:NAMES_MAX]
    try:
        async with asyncio.timeout(BUDGET_S):
            verdicts = await read(asked, settings=settings)
    except Exception as exc:  # noqa: BLE001 - an optional stage: only the type is logged
        log.warning("not-filed lookup failed (%s)", error_type(exc))
        return NotFiled(len(asked), failed=True)
    absent = tuple(_shown(n) for n, verdict in zip(asked, verdicts, strict=True) if verdict == "absent")
    alone = len(absent) == len(names) and not anchor and _only_asks(rest, own)
    return NotFiled(len(asked), absent, alone=alone)


def _shown(name: NamedIdentifier) -> str:
    """As a reader writes it: a system completion code with its S."""
    if name.family == "system_code" and len(name.value) == 3:
        return f"S{name.value}"
    return name.value
