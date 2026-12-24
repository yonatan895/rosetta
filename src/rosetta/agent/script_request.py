# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a coding message asks for (docs/agent.md#script-places): a new script, a change of the code it
holds, or neither, and the language of what is to be written.

A question about a script that exists (why it fails, what it does, what is wrong with it) is neither: the
page it asks for is found by the names in it. In doubt it is neither. Pure code; it reads only messages
that agent.answer.is_coding_request has read as coding requests."""

from __future__ import annotations

import re
from typing import Final, Literal, NamedTuple

from rosetta.agent.answer import (
    _HE_NOT_A_WANT_RE,
    _HE_PRODUCE_IMPERATIVES,
    _HE_PRODUCE_VERBS,
    _PASTED_CODE_RE,
    _hebrew_coding_words,
    _wants_a_script,
)
from rosetta.regexes import find_message_ids, find_system_codes
from rosetta.retrieve.hebrew import has_hebrew

type ScriptLanguage = Literal["JCL", "REXX", "HLASM", "C"]


class ScriptRequest(NamedTuple):
    """'new': to be written. 'change': the message holds the code and asks for a change of it."""

    kind: Literal["new", "change"]
    language: ScriptLanguage | None


# ---- languages ---------------------------------------------------------------------------------

# ASCII boundaries, so a Hebrew prefix letter written straight before a name leaves it readable; an
# operand (CLASS=C) or a part of a name is none.
_BEFORE: Final = r"(?<![A-Za-z0-9=,('\"&./@#$-])"
_AFTER: Final = r"(?![A-Za-z0-9+#'/=(]|[.:-][A-Za-z0-9])"
_LANGUAGE: Final = (
    r"(?:(?P<JCL>(?i:jcl))|(?P<REXX>(?i:rexx|edit\s+macro)|רקס)|(?P<HLASM>(?i:hlasm|(?:high\s+level\s+)?assembler)|אסמבלר)"
    r"|(?P<OTHER>(?i:cobol|pl/?[i1]|clist|python|java(?:script)?|perl|sql|sas|easytrieve|fortran|groovy|powershell"
    r"|(?:shell|bash|unix)(?=\s+(?:script|program|command))|bash)|C\+\+|C\#|קובול|קליסט|פייתון)"
    r"|(?P<C>(?i:metal\s?c|c(?=\s+(?:program|function|routine|code|source)\b))|C))")
_LANGUAGE_RE: Final = re.compile(_BEFORE + _LANGUAGE + _AFTER)
_LANGUAGE_WORDS: Final = re.sub(r"\?P<\w+>", "?:", _LANGUAGE)
# "class C", "Appendix C": a letter, not the language.
_LETTER_AFTER_RE: Final = re.compile(
    r"(?i)\b(?:class|appendix|option|register|column|volume|vol|part|section|level|chapter|table|figure|type|key|group"
    r"|panel|letter|step|version|drive|field)\s+$")


def _named(text: str) -> list[str]:
    """The languages a text names, in order; OTHER for one without a shelf."""
    return [match.lastgroup or "" for match in _LANGUAGE_RE.finditer(text)
            if match.group() != "C" or not _LETTER_AFTER_RE.search(text[max(0, match.start() - 24):match.start()])]


def _known(name: str) -> ScriptLanguage | None:
    return name if name in ("JCL", "REXX", "HLASM", "C") else None  # type: ignore[return-value]


def languages_of(label: str) -> frozenset[str]:
    """The languages a title or heading names."""
    return frozenset(_named(label)) - {"OTHER"}


# ---- what is asked for -------------------------------------------------------------------------

_CLAUSE: Final = (
    r"(?:^|[.!?:;]\s+|\n)[ \t]*(?:(?i:hi|hello|please|pls|ok|okay|now|then|so|and|also|next|thanks)\b[\s,]*){0,3}"
    r"(?i:(?:can|could|would|will)\s+you\s+(?:please\s+|kindly\s+)?|(?:i|we)(?:['’]d|\s+would)\s+like\s+you\s+to\s+"
    r"|(?:i|we)\s+(?:want|need)\s+you\s+to\s+|help\s+me\s+(?:to\s+)?)?")
_WORD: Final = (
    r"(?:(?!(?i:of|this|these|that|my|our|your|their|the|about|for|why|how|what|which|whether|in|on|with|from|to|and|or"
    r"|down|again)\b|את\b|ש(?!גר|לד|לב)[א-ת])[\w/+\#-]+\s+)")
_NOT_A_SCRIPT: Final = (
    r"(?!['’]s|\s+(?i:names?|numbers?|ids?|logs?|output|class(?:es)?|card|statement|parameters?|syntax|keywords?|errors?"
    r"|manuals?|reference|library|libraries|standards?|compilers?|options?|listing|queue|status|scheduler|history"
    r"|messages?|books?|documentation)\b)")
_KIND: Final = (
    r"(?i:programs?|routines?|subroutines?|functions?|scripts?|execs?|jobs?|procs?|procedures?|macros?|code|jobstreams?"
    r"|steps?|csect)\b")
_THING: Final = (
    r"(?P<thing>(?:(?i:an?|the|some|another|one|two|three)\s+)?" + _WORD + r"{0,6}?"
    r"(?:(?i:example|sample|skeleton|template)s?\s+(?:(?i:of|for)\s+)?(?:(?i:an?)\s+)?" + _WORD + r"{0,4}?)?"
    r"(?:" + _BEFORE + _LANGUAGE_WORDS + _AFTER + r"(?:\s+" + _WORD + r"{0,2}?" + _KIND + r")?|" + _KIND + r"))" + _NOT_A_SCRIPT)
_ORDER_RE: Final = re.compile(
    _CLAUSE + r"(?:(?i:write|create|generate|draft|code|build|make|prepare|produce|develop|compose)\s+"
    r"(?:(?i:me|us|up|for\s+me)\s+)?|(?i:gimme|(?:give|show|send|get)\s+(?:me|us)|provide)\s+"
    r"|(?:(?i:i|we)\s+(?:(?i:also|now)\s+)?)?(?i:need|want|require)\s+|(?i:i|we)(?i:['’]d|\s+would)\s+(?i:like)\s+)"
    + _THING, re.MULTILINE)
_OPENING_RE: Final = re.compile(
    r"\A\s*(?:(?i:hi|hello|please)\b[\s,]*)?(?:(?i:an?|some)\s+)?" + _WORD + r"{0,3}?(?=" + _LANGUAGE_WORDS + _AFTER + r")")
_CONVERT_RE: Final = re.compile(
    _CLAUSE + r"(?i:convert|translate|port|turn|rewrite|migrate|transform|change)\b(?P<from>[^.?!\n]{0,160}?)"
    r"\b(?i:to|into|as|in)\s+(?:(?i:an?)\s+)?" + _WORD + r"{0,3}?(?=" + _BEFORE + _LANGUAGE + _AFTER + r")", re.MULTILINE)
_HE_CONVERT_RE: Final = re.compile(
    r"(?<![א-ת])(?:המר|המירי|המירו|להמיר|תמיר|תמירי|תרגם|תרגמי|תרגמו|לתרגם|תתרגם|שכתב|שכתבי|לשכתב|תשכתב)(?![א-ת])"
    r"(?P<from>[^.?!\n]{0,160}?)(?<![א-ת])[לב][-־]?\s?(?=" + _LANGUAGE + _AFTER + r"(?!\s+(?:הזה|הזאת|הזו|שלי|שלנו)))")
# "Write me a REXX that ...", with the site's attached prefixes; not "write this REXX again" or "a program that runs JCL".
_HE_ORDER_RE: Final = re.compile(
    r"(?<![א-ת])(?:" + "|".join((_HE_PRODUCE_IMPERATIVES, *_HE_PRODUCE_VERBS)) + r"|תן|תני|תנו|צריך|צריכה|צריכים|צריכות|רוצה|רוצים"
    r"|רוצות)(?![א-ת])(?:\s+(?!את(?![א-ת])|ש(?!גר|לד|לב))[^\s,.:;]+){0,3}?\s+(?:[א-ת]{1,2}[-־]?|[-־])?(?=" + _LANGUAGE + _AFTER
    + r"|(?P<job>ג['׳]?וב)(?![א-ת]))")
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
_MORE_PASTED_RE: Final = re.compile(r"(?im)^`{3}[^\n]*\n[^\n]*\n|^\s*#include\s*[<\"]|^\S*[ \t]+csect\b")
_SENTENCE_END_RE: Final = re.compile(r"[.!?](?:\s|$)|\n")
_BLANKS_RE: Final = re.compile(r"([ \t])[ \t]+|(\n)\n+")
# Past so many sentences a message with a code in it is read as a report.
_SENTENCES_READ: Final = 500


def _pasted_language(message: str) -> ScriptLanguage | None:
    """The language of the code in the message, where its form or its fence says it."""
    if re.search(r"(?m)^//[^\s*]*\s+(?:JOB|EXEC|DD|PROC)\b", message):
        return "JCL"
    fence = re.search(r"(?m)^`{3}[ \t]*([^\s`]+)", message)
    if fence and (named := _named(fence.group(1).upper())):
        return _known(named[0])
    if re.search(r"(?i)/\*\s*rexx\b", message):
        return "REXX"
    if re.search(r"(?im)^\S*[ \t]+csect\b", message):
        return "HLASM"
    return "C" if re.search(r"(?m)^\s*#include\s*[<\"]", message) else None


def _holds_code(message: str) -> bool:
    return _PASTED_CODE_RE.search(message.casefold()) is not None or _MORE_PASTED_RE.search(message) is not None


def _reports_a_code(message: str, order: re.Match[str] | None) -> bool:
    """Whether a completion code or message identifier stands outside the sentence of the order, in one
    that does not say what the script is to do with it."""
    if not (find_system_codes(message) or find_message_ids(message)):
        return False
    start = 0
    for number, end in enumerate([*(m.end() for m in _SENTENCE_END_RE.finditer(message)), len(message)]):
        if number == _SENTENCES_READ:
            return True
        sentence = message[start:end]
        ordered = order is not None and start <= order.start("thing") < end
        if (not ordered and (find_system_codes(sentence) or find_message_ids(sentence))
                and _TO_BE_DONE_RE.search(sentence) is None):
            return True
        start = end
    return False


def _ordered(message: str) -> str | None:
    """The language that the words order: the target of a conversion, else the one named with the thing that
    is ordered (a job, a step or a procedure is JCL). OTHER for two and for one without a shelf, None when
    the order names none."""
    if target := _CONVERT_RE.search(message) or _HE_CONVERT_RE.search(message):
        return target.lastgroup
    order = _ORDER_RE.search(message)
    if order is None and (hebrew := _HE_ORDER_RE.search(message)):
        return "JCL" if hebrew.group("job") else hebrew.lastgroup
    if order is not None:
        thing = order.group("thing")
        end = _SENTENCE_END_RE.search(message, order.end())
        rest = message[order.end():end.start() if end else len(message)]
        named = _named(thing) + _named((re.match(r"\s*(?:and|or|plus)\s+(?:an?\s+)?(?:\w+\s+)?\S+", rest) or [""])[0])
        if named:
            return named[0] if len(set(named)) == 1 else "OTHER"
        if within := re.search(r"\bin\s+(?=" + _LANGUAGE_WORDS + _AFTER + ")", rest):
            return next(iter(_named(rest[within.end():])), None)
        if re.search(r"(?i)\b(?:jobs?|procs?|jobstreams?|steps?)$", thing):
            return "JCL"
    elif opening := _OPENING_RE.match(message):
        return next(iter(_named(message[opening.end():])), None)
    return None


def written_language(message: str) -> ScriptLanguage | None:
    """The language of what is to be written: the one that the words order, else the only one the message
    names. None for a language without a shelf."""
    if ordered := _ordered(message):
        return _known(ordered)
    every = set(_named(message))
    return _known(every.pop()) if len(every) == 1 else None


def script_request(message: str, hebrew_prefixes: tuple[str, ...] = ()) -> ScriptRequest | None:
    """What a coding message asks for, None when it asks about a script that exists or in doubt.
    'hebrew_prefixes' as in agent.answer.is_coding_request."""
    message = _BLANKS_RE.sub(r"\1\2", message)
    order = _ORDER_RE.search(message)
    text = message.casefold()
    hebrew = bool(hebrew_prefixes) and has_hebrew(text)
    if _EXISTING_RE.search(message) or _REPAIR_RE.search(message) or _reports_a_code(message, order):
        return None
    wanted = order is not None or _wants_a_script(message, text, hebrew)
    if hebrew:
        produce, repair, _ = _hebrew_coding_words(text, hebrew_prefixes)
        if repair or _HE_NOT_A_WANT_RE.search(text):
            return None
        wanted = wanted or produce
    language = written_language(message)
    target = _CONVERT_RE.search(message) or _HE_CONVERT_RE.search(message)
    if target is not None and (target.lastgroup or "") not in _named(target.group("from")):
        return ScriptRequest("new", language)
    if _holds_code(message):
        # What the words order is what is written; pasted code in another language is what it starts from.
        ordered, pasted = _ordered(message), _pasted_language(message)
        if wanted and ordered and ordered != pasted:
            return ScriptRequest("new", language)
        language = pasted or language
        return ScriptRequest("change", language) if wanted or _CHANGE_RE.search(message) else None
    return ScriptRequest("new", language) if wanted and target is None else None
