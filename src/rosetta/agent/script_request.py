# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a coding message asks for (docs/agent.md#script-places): a new script, a change of the code it
holds, or neither, and the language of what is to be written.

A question about a script that exists (why it fails, what it does, what is wrong with it) is neither: the
page it asks for is found by the names in it. In doubt it is neither. Pure code; it reads only messages
that agent.answer.is_coding_request has read as coding requests."""

from __future__ import annotations

import re
from typing import Final, Literal, NamedTuple

from rosetta.agent.answer import _PASTED_CODE_RE, _hebrew_coding_words
from rosetta.agent.script_order import (
    AFTER,
    BEFORE,
    LANGUAGE,
    LANGUAGE_WORDS,
    Existing,
    Ordered,
    ScriptLanguage,
    holds_code,
    known,
    named,
    ordered_thing,
    orders_a_script,
    part_of_code,
    remade,
)
from rosetta.regexes import find_message_ids, find_system_codes
from rosetta.retrieve.hebrew import has_hebrew


class ScriptRequest(NamedTuple):
    """'new': to be written. 'change': the message holds the code and asks for a change of it."""

    kind: Literal["new", "change"]
    language: ScriptLanguage | None


# ---- what is asked for -------------------------------------------------------------------------

_CLAUSE: Final = (
    r"(?:^|[.!?:;]\s+|\n)[ \t]*(?:(?i:hi|hello|please|pls|ok|okay|now|then|so|and|also|next|thanks)\b[\s,]*){0,3}"
    r"(?i:(?:can|could|would|will)\s+you\s+(?:please\s+|kindly\s+)?|(?:i|we)(?:['’]d|\s+would)\s+like\s+you\s+to\s+"
    r"|(?:i|we)\s+(?:want|need)\s+you\s+to\s+|help\s+me\s+(?:to\s+)?)?")
_WORD: Final = (
    r"(?:(?!(?i:of|this|these|that|my|our|your|their|the|about|for|why|how|what|which|whether|in|on|with|from|to|and|or"
    r"|down|again)\b)[\w/+\#-]+\s+)")
_CONVERT_RE: Final = re.compile(
    _CLAUSE + r"(?i:convert|translate|port|turn|rewrite|migrate|transform|change)\b(?P<from>[^.?!\n]{0,160}?)"
    r"\b(?i:to|into|as|in)\s+(?:(?i:an?)\s+)?" + _WORD + r"{0,3}?(?=" + BEFORE + LANGUAGE + AFTER + r")", re.MULTILINE)
_HE_CONVERT_RE: Final = re.compile(
    r"(?<![א-ת])(?:המר|המירי|המירו|להמיר|תמיר|תמירי|תרגם|תרגמי|תרגמו|לתרגם|תתרגם|שכתב|שכתבי|לשכתב|תשכתב)(?![א-ת])"
    r"(?P<from>[^.?!\n]{0,160}?)(?<![א-ת])[לב][-־]?\s?(?=" + LANGUAGE + AFTER + r"(?!\s+(?:הזה|הזאת|הזו|שלי|שלנו)))")
_CHANGE_RE: Final = re.compile(
    _CLAUSE + r"(?i:change|modify|rewrite|refactor|extend|adapt|update|simplify|restructure|convert|turn|write|create|make)\s+"
    r"(?:(?i:me)\s+)?(?:(?i:an?|another)\s+(?:(?i:new)\s+)?(?i:version)\s+(?i:of)\s+)?"
    r"(?i:this|these|my|our|the|it|that)\b|" + _CLAUSE + r"(?i:add|insert)\s+", re.MULTILINE)
# A question about, or a report on, a script that exists.
_EXISTING_RE: Final = re.compile(
    r"(?i)\bwhy\b|\bwhat(?:['’]?s|\s+(?:is|are|was))\s+(?:wrong|missing|the\s+(?:problem|error|matter|cause|difference))\b"
    r"|\bwhat\s+(?:does|do|did|changed|happened|should\s+i)\b|\bexplain\s+(?:this|these|my|our|why|what)\b"
    r"|\b(?:is|are|does|do|did|has|have|where|which|how)\b[^.?!\n]{0,80}\b(?:this|these|my|our)\s+(?:\w+\s+){0,2}"
    r"(?:jcl|rexx|hlasm|assembler|c|programs?|routines?|subroutines?|functions?|scripts?|execs?|jobs?|procs?|macros?|code)\b[^.!\n]*\?")
_REPAIR_RE: Final = re.compile(
    _CLAUSE + r"(?i:fix|debug|repair|review|check|correct|troubleshoot|diagnose|analy[sz]e|explain)\b", re.MULTILINE)
# What a script is to do with a code, in a sentence of its own: "It must survive the S0C7", "No S0C7, please".
_TO_BE_DONE_RE: Final = re.compile(r"(?i)\b(?:must|should|shall|no|not|never|if|when|instead)\b")
_HE_NOT_A_WANT_RE: Final = re.compile(
    r"(?<!\w)(?:מה|איך|כיצד|איפה|היכן|איזה|איזו|למה|מדוע|מתי|האם|ה?הבדל|ה?הסבר|תסביר|תסבירי|להסביר|ה?משמעות|או\s+ש\w*"
    r"|נכון|חובה|הכרחי|נפל|נפלה|נופל|נופלת|נכשל|נכשלה|נכשלת|נתקע|נתקעת|תקוע|הסתיים|הסתיימה|מסתיים|מסתיימת|קיבל|קיבלתי|מקבל"
    r"|נותן|ה?שגיאה|שגיאות|ה?בעיה|לא\s+(?:עובד|עובדת|רץ|רצה|מוצא|נמצא))(?!\w)",
)
_SENTENCE_END_RE: Final = re.compile(r"[.!?](?:\s|$)|\n")
_BLANKS_RE: Final = re.compile(r"([ \t])[ \t]+|(\n)\n+")
# Past so many sentences a message with a code in it is read as a report.
_SENTENCES_READ: Final = 500


def _pasted_language(message: str) -> ScriptLanguage | None:
    """The language of the code in the message, where its form or its fence says it."""
    if re.search(r"(?m)^//[^\s*]*\s+(?:JOB|EXEC|DD|PROC)\b", message):
        return "JCL"
    fence = re.search(r"(?m)^`{3}[ \t]*([^\s`]+)", message)
    if fence and (languages := named(fence.group(1).upper())):
        return known(languages[0])
    if re.search(r"(?i)/\*\s*rexx\b", message):
        return "REXX"
    if re.search(r"(?m)^\s*#include\s*[<\"]", message):
        return "C"
    return "HLASM" if re.search(r"(?im)^\S*[ \t]+csect\b", message) else None


def _holds_code(message: str) -> bool:
    return _PASTED_CODE_RE.search(message.casefold()) is not None or holds_code(message)


def _reports_a_code(message: str, order: Ordered | None) -> bool:
    """Whether a completion code or message identifier stands outside the sentence of the order, in one
    that does not say what the script is to do with it."""
    if not (find_system_codes(message) or find_message_ids(message)):
        return False
    start, thing = 0, order.thing if order is not None else None
    for number, end in enumerate([*(m.end() for m in _SENTENCE_END_RE.finditer(message)), len(message)]):
        if number == _SENTENCES_READ:
            return True
        sentence = message[start:end]
        ordered = thing is not None and thing in sentence
        if ordered:
            thing = None  # only the first sentence with it is the order
        elif ((find_system_codes(sentence) or find_message_ids(sentence))
                and _TO_BE_DONE_RE.search(sentence) is None):
            return True
        start = end
    return False


_JCL_THING_RE: Final = re.compile(
    r"(?i)\b(?:jobs?|procs?|job ?streams?|(?:job ?)?steps?|cards?|statements?|commands?|ג['׳]?וב)$")


def _ordered_languages(order: Ordered) -> set[str]:
    """The languages an order names for its thing; OTHER for one without a shelf."""
    beside = re.match(r" (?:and|or|plus) (?:an? )?(?:\w+ )?\S+", order.rest)
    languages = named(order.thing) + (named(beside.group()) if beside else [])
    if not languages and (within := re.search(r"\b(?:in|ב) (?=" + LANGUAGE_WORDS + AFTER + ")", order.rest)):
        languages = named(order.rest[within.end():])[:1]
    if not languages and _JCL_THING_RE.search(order.thing):
        return {"JCL"}
    return set(languages)


def _target(message: str, hebrew: bool) -> Existing | None:
    """What is to be put into a language, and that language: a conversion, or existing code written again."""
    if match := _CONVERT_RE.search(message) or _HE_CONVERT_RE.search(message):
        return Existing(match.group("from"), match.lastgroup or "")
    return remade(message, hebrew)


def _is_part(message: str, pasted: ScriptLanguage | None) -> bool:
    """Whether the message wants a new part of the code in it: "a step in this exec", not "a step in our job
    that runs this exec", and not a part in another language."""
    part = part_of_code(message)
    if part is None:
        return False
    whole = named(part.words) or (["JCL"] if _JCL_THING_RE.search(part.words) else [])
    return all(pasted in languages for languages in (whole, named(part.other)) if languages)


def written_language(message: str, hebrew: bool = False) -> ScriptLanguage | None:
    """The language of what is to be written: the target of a conversion, else the one named with the thing
    that is ordered (a job, a step or a procedure is JCL), else the only one the message names. None for two
    without a target and for a language without a shelf."""
    if target := _target(message, hebrew):
        return known(target.other)
    order = ordered_thing(message, hebrew)
    languages = _ordered_languages(order) if order else set()
    languages = languages or set(named(message))
    return known(languages.pop()) if len(languages) == 1 else None


def script_request(message: str, hebrew_prefixes: tuple[str, ...] = ()) -> ScriptRequest | None:
    """What a coding message asks for, None when it asks about a script that exists or in doubt.
    'hebrew_prefixes' as in agent.answer.is_coding_request."""
    message = _BLANKS_RE.sub(r"\1\2", message)
    text = message.casefold()
    hebrew = bool(hebrew_prefixes) and has_hebrew(text)
    order = ordered_thing(message, hebrew)
    if _EXISTING_RE.search(message) or _REPAIR_RE.search(message) or _reports_a_code(message, order):
        return None
    ordered = orders_a_script(message, hebrew)
    wanted = ordered or (order is not None and order.how == "asked")
    if hebrew:
        produce, repair, _ = _hebrew_coding_words(text, hebrew_prefixes)
        if repair or (not ordered and _HE_NOT_A_WANT_RE.search(text)):
            return None
        wanted = wanted or produce
    language = written_language(message, hebrew)
    target = _target(message, hebrew)
    held = _holds_code(message)
    pasted = _pasted_language(message) if held else None
    if target is not None and target.other not in (named(target.words) or [pasted or ""]):
        return ScriptRequest("new", language)
    if held:
        part = _is_part(message, pasted)
        languages = _ordered_languages(order) if order is not None and order.how == "asked" and not part else set()
        if languages and pasted not in languages:
            return ScriptRequest("new", language)  # the code below is what the new script works on
        language = pasted or language
        return ScriptRequest("change", language) if wanted or part or _CHANGE_RE.search(message) else None
    return ScriptRequest("new", language) if wanted and target is None else None
