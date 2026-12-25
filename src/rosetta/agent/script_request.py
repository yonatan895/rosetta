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
    LANGUAGE_WORDS,
    SEAM_RE,
    Ordered,
    ScriptLanguage,
    holds_code,
    known,
    named,
    ordered_thing,
    orders_a_script,
    part_of_code,
    prose,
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
_INCLUDE_RE: Final = re.compile(r"(?m)^[ \t]*#include[ \t]*[<\"]")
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
    if _INCLUDE_RE.search(message):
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


# Any of these beside two languages leaves the language open: which of them it rules out is not read.
_CONTRAST: Final = (
    r"(?:\b(?i:no|not|never|without|instead|rather|but|except|cannot|nor|neither|\w+n['’]t|dont|cant|wont)\b"
    r"|(?<![א-ת])[והשבלכמ]{0,3}(?:לא|אל|אין|אינ(?:ו|ה|ם)|בלי|ללא|במקומ?[וה]?ם?|אלא|חוץ)(?![א-ת]))")
_CONTRAST_RE: Final = re.compile(_CONTRAST)
_RULED_OUT_RE: Final = re.compile(  # "not in REXX", "do not write it in C"
    _CONTRAST + r"(?: (?:(?i:in|to|into|as|an?|any|the|it|this|be|of|than|with|use|using|want|need|write)|ב|ל|מ|ה|את|זה|שום|צורך|תכתוב|תשתמש|להשתמש"
    r"|לכתוב|רוצה|צריך)){0,4} " + LANGUAGE_WORDS + AFTER)
# A job log and an EXEC statement are no job and no exec.
_NO_NAME: Final = r"(?![a-z0-9]| (?:logs?|names?|ids?|numbers?|class(?:es)?|cards?|(?:and [a-z]+ )?statements?)\b)"
_JCL_RE: Final = re.compile(
    r"(?i)(?<![a-z0-9])(?:job ?(?:steps?|streams?)|jobs?|steps?|procs?|(?:catalogu?ed|in-?stream) procedures?)" + _NO_NAME + r"|ג['׳]?וב(?:ים)?(?![א-ת])")
_EXEC_RE: Final = re.compile(r"(?i)(?<![a-z0-9])execs?" + _NO_NAME)
_JCL_THING_RE: Final = re.compile(
    r"(?i)\b(?:jobs?|procs?|job ?streams?|(?:job ?)?steps?|(?:catalogu?ed|in-?stream) procedures?|cards?|statements?|commands?|ג['׳]?וב)$")
_EXEC_THING_RE: Final = re.compile(r"(?i)\bexecs?$")


def _ordered_languages(order: Ordered) -> set[str]:
    """The languages an order names for its thing; OTHER for one without a shelf."""
    thing, _, compared = order.thing.partition(" than ")
    if named(compared) and not named(thing):
        return {"OTHER"}  # "something other than JCL"
    beside = re.match(r" (?:and|or|plus) (?:an? )?(?:\w+ )?\S+", order.rest)
    languages = named(order.thing) + (named(beside.group()) if beside else [])
    if not languages and (within := re.search(r"\b(?:in|ב) (?=" + LANGUAGE_WORDS + AFTER + ")", order.rest)):
        languages = named(order.rest[within.end():])[:1]
    if not languages and _JCL_THING_RE.search(order.thing):
        return {"JCL"}
    if not languages and _EXEC_THING_RE.search(order.thing):
        return {"REXX"}
    return set(languages)


def _is_part(message: str, pasted: ScriptLanguage | None) -> bool:
    """Whether the message wants a new part of the code in it: "a step in this exec", not "a step in our job
    that runs this exec", and not a part in another language."""
    part = part_of_code(message)
    if part is None:
        return False
    whole = named(part.words) or (["JCL"] if _JCL_THING_RE.search(part.words) else [])
    return all(pasted in languages for languages in (whole, named(part.other)) if languages)


def _left_open(message: str, language: ScriptLanguage | None, hebrew: bool, pasted: ScriptLanguage | None = None) -> bool:
    """Whether the words may mean another language than this one. They name two, or another than that of the
    code below, and no order, conversion or new part is read. Or they name two and hold a word of negation or
    contrast, or such a word stands directly before the only one."""
    text = SEAM_RE.sub(" ", prose(message))
    languages = {*named(text), *(["JCL"] if _JCL_RE.search(text) else []), *(["REXX"] if _EXEC_RE.search(text) else [])}
    if len({*languages, pasted} - {None}) > 1 and not (
            remade(message, hebrew) or ordered_thing(message, hebrew) or part_of_code(message)):
        return True
    if len(languages) > 1:
        return _CONTRAST_RE.search(text) is not None
    return language in languages and _RULED_OUT_RE.search(text) is not None


def written_language(message: str, hebrew: bool = False) -> ScriptLanguage | None:
    """The language of what is to be written: the target of a conversion, else the one named with the thing
    that is ordered (a job, a step or a proc is JCL), else the only one the message names. None for two
    without a target, for a language without a shelf and for one that the words may rule out."""
    language = _named_language(message, hebrew)
    return None if _left_open(message, language, hebrew) else language


def _named_language(message: str, hebrew: bool) -> ScriptLanguage | None:
    if target := remade(message, hebrew):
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
    target = remade(message, hebrew)
    held = _holds_code(message)
    pasted = _pasted_language(message) if held else None
    if target is not None and target.other not in (named(target.words) or [pasted or ""]):
        return ScriptRequest("new", language)
    if held:
        part = _is_part(message, pasted)
        languages = _ordered_languages(order) if order is not None and order.how == "asked" and not part else set()
        if languages and pasted not in languages:
            return ScriptRequest("new", language)  # the code below is what the new script works on
        if pasted is not None:
            language = None if _left_open(message, pasted, hebrew, pasted) else pasted
        return ScriptRequest("change", language) if wanted or part or _CHANGE_RE.search(message) else None
    return ScriptRequest("new", language) if wanted and target is None else None
