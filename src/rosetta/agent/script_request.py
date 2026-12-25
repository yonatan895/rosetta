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
    SCRIPT_LANGUAGES,
    SEAM_RE,
    Ordered,
    ScriptLanguage,
    holds_code,
    mentioned,
    named,
    ordered_thing,
    orders_a_script,
    part_of_code,
    prose,
    remade,
)
from rosetta.regexes import find_system_codes
from rosetta.retrieve.filters import names_a_message, without_step_names
from rosetta.retrieve.hebrew import has_hebrew


class ScriptRequest(NamedTuple):
    """'new': to be written. 'change': the message holds the code and asks for a change of it. The language is the only one that the
    message names; for a new script there can be two, and the message decides which is written, not this reader."""

    kind: Literal["new", "change"]
    languages: tuple[ScriptLanguage, ...]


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
_CODE_FORMS: Final = {  # the language of pasted code, by a line that shows it
    "JCL": re.compile(r"(?m)^//[^\s*]*\s+(?:JOB|EXEC|DD|PROC)\b"), "REXX": re.compile(r"(?i)/\*\s*rexx\b"),
    "C": re.compile(r"(?m)^[ \t]*#include[ \t]*[<\"]"), "HLASM": re.compile(r"(?im)^\S*[ \t]+csect\b")}
_LABEL_RE: Final = re.compile(r"(?m)^`{3}[ \t]*([^\s`]+)")  # of a fence
_BLANKS_RE: Final = re.compile(r"([ \t])[ \t]+|(\n)\n+")
# Past so many sentences a message with a code in it is read as a report.
_SENTENCES_READ: Final = 500


def _pasted_languages(message: str) -> set[str]:
    """The languages of the code in the message, where its form or a fence says them."""
    fences = {name for label in _LABEL_RE.findall(message) for name in named(label.upper())}
    return fences | {name for name, form in _CODE_FORMS.items() if form.search(message)}


def _holds_code(message: str) -> bool:
    return _PASTED_CODE_RE.search(message.casefold()) is not None or holds_code(message)


def _reports_a_code(message: str, order: Ordered | None) -> bool:
    """Whether a completion code or message identifier stands outside the sentence of the order, in one
    that does not say what the script is to do with it."""
    read = without_step_names(message)  # as long as the message
    if not (find_system_codes(read) or names_a_message(message)):
        return False
    start, thing = 0, order.thing if order is not None else None
    for number, end in enumerate([*(m.end() for m in _SENTENCE_END_RE.finditer(message)), len(message)]):
        if number == _SENTENCES_READ:
            return True
        sentence = message[start:end]
        ordered = thing is not None and thing in sentence
        if ordered:
            thing = None  # only the first sentence with it is the order
        elif ((find_system_codes(read[start:end]) or names_a_message(sentence))
                and _TO_BE_DONE_RE.search(sentence) is None):
            return True
        start = end
    return False


_RULED_OUT_RE: Final = re.compile(  # "not in REXX", "do not write it in C", "other than JCL"
    r"(?:\b(?i:no|not|never|without|instead|rather|but|except|cannot|nor|neither|than|\w+n['’]t|dont|cant|wont)\b"
    r"|(?<![א-ת])[והשבלכמ]{0,3}(?:לא|אל|אין|אינ(?:ו|ה|ם)|בלי|ללא|במקומ?[וה]?ם?|אלא|חוץ)(?![א-ת]))"
    r"(?: (?:(?i:in|to|into|as|an?|any|the|it|this|be|of|than|with|use|using|want|need|write)|ב|ל|מ|ה|את|זה|שום|צורך|תכתוב|תשתמש|להשתמש"
    r"|לכתוב|רוצה|צריך)){0,4} " + LANGUAGE_WORDS + AFTER)
# A job log and an EXEC statement are no job and no exec.
_NO_NAME: Final = r"(?![a-z0-9]| (?:logs?|names?|ids?|numbers?|class(?:es)?|cards?|(?:and [a-z]+ )?statements?|pgm|proc)\b)"
_JCL_RE: Final = re.compile(
    r"(?i)(?<![a-z0-9])(?:job ?(?:steps?|streams?)|jobs?|steps?|procs?|(?:catalogu?ed|in-?stream) procedures?)" + _NO_NAME + r"|(?:ג[^\w\s]?וב|סטפ)(?:ים)?(?![א-ת])")
_EXEC_RE: Final = re.compile(r"(?i)(?<![a-z0-9])execs?" + _NO_NAME)
_JCL_THING_RE: Final = re.compile(
    r"(?i)\b(?:jobs?|procs?|job ?streams?|(?:job ?)?steps?|(?:catalogu?ed|in-?stream) procedures?|cards?|statements?|commands?|ג['׳]?וב)$")
_EXEC_THING_RE: Final = re.compile(r"(?i)\bexecs?$")


def _own_languages(thing: str, rest: str = "") -> set[str]:
    """The languages of a thing by its name ("a REXX exec", "a job step") or by the words behind it ("in C")."""
    within = re.search(r"\b(?:in|ב) (" + LANGUAGE_WORDS + AFTER + ")", rest)
    return set(named(thing) or (named(within[1]) if within else [])) or (
        {"JCL"} if _JCL_THING_RE.search(thing) else {"REXX"} if _EXEC_THING_RE.search(thing) else set())


def _languages(message: str, own: set[str], pasted: set[str]) -> tuple[ScriptLanguage, ...]:
    """The one or two languages that the message names: in its words, in 'own', those of what is ordered or changed, or by the code
    in it. Of two the request decides, whatever it says of them. None for three and for one without a shelf; none for a single one
    that is not named plainly or that the words may rule out."""
    text = prose(message)
    own = {*named(text), *own}  # not a job or an exec that is only mentioned, nor "ה-REXX שלנו" (our REXX)
    text = SEAM_RE.sub(" ", text)
    every = own | pasted | mentioned("\n".join([text, *_LABEL_RE.findall(message)])) | {
        *(["JCL"] if _JCL_RE.search(text) else []), *(["REXX"] if _EXEC_RE.search(text) else [])}
    found = tuple(language for language in SCRIPT_LANGUAGES if language in every)
    if len(found) != len(every) or len(found) > 2:
        return ()
    if len(found) == 2:  # in "a script that lists the jobs in class C" the C is a letter
        return found if own or "C" not in found or "C" in named(text.upper()) else ()
    return found if own and not _RULED_OUT_RE.search(text) else ()


def script_request(message: str, hebrew_prefixes: tuple[str, ...] = ()) -> ScriptRequest | None:
    """What a coding message asks for, None when it asks about a script that exists or in doubt.
    'hebrew_prefixes' as in agent.answer.is_coding_request."""
    message = _BLANKS_RE.sub(r"\1\2", message)
    text = message.casefold()
    hebrew = bool(hebrew_prefixes) and has_hebrew(text)
    # The Hebrew words for a step; the second has other meanings too, so it counts only as the ordered thing.
    order = ordered_thing(re.sub(r"(?:סטפ(?:ים)?|צעד)(?![א-ת])", "step", message), hebrew)
    if _EXISTING_RE.search(message) or _REPAIR_RE.search(message) or _reports_a_code(message, order):
        return None
    ordered = orders_a_script(message, hebrew)
    target = remade(message, hebrew)
    asks = target is not None or (order is not None and order.how == "asked")
    wanted = ordered or asks
    if hebrew:
        produce, repair, _ = _hebrew_coding_words(text, hebrew_prefixes)
        if repair or (not ordered and _HE_NOT_A_WANT_RE.search(text)):
            return None
        wanted = wanted or produce
    pasted = _pasted_languages(message) if (held := _holds_code(message)) else set()
    asked = {target} if target is not None else _own_languages(order.thing, order.rest) if order is not None else set()
    # "A step in this exec" is a part of it, "a step in our job that runs this exec" is not.
    part = part_of_code(message)
    within = part is not None and all(
        not languages.isdisjoint(pasted) for languages in (_own_languages(part.words), set(named(part.other))) if languages)
    change = within or _CHANGE_RE.search(message) is not None
    # Code below a new script is what it works on: "a script that runs this" can be in any language.
    languages = _languages(message, asked | pasted if change or order is None else asked, pasted)
    if not held or (asks and asked and asked.isdisjoint(pasted) and not within):
        return ScriptRequest("new", languages) if wanted else None
    return ScriptRequest("change", languages if len(languages) == 1 else ()) if wanted or change else None
