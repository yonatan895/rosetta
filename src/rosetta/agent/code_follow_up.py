# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""A chat message about the code already in the chat, read from the words alone (no model call;
docs/agent.md#code-follow-ups): whether it asks to change, correct or continue that code or reports
that it fails, and whether the new answer's code is the previous answer's code again.

A message is read sentence by sentence. A sentence that opens as a question asks for nothing here
unless it points at the code itself ("why does it still fail?"), so a question about a message, an
abend or a utility stays what it is. Nothing here logs any part of a message."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

from rosetta.agent.answer import (
    _PASTED_CODE_RE,
    _PASTED_SPL_RE,
    FENCE_RE,
    _without_blank_edges,
    is_spl_request,
)
from rosetta.config import Settings
from rosetta.ports import ChatMessage
from rosetta.retrieve.hebrew import has_hebrew, marker_prefixes

# Shown above an answer whose code did not change (docs/agent.md#same-code). Approved wording.
SAME_CODE_LINE: Final = "The code below is the same as in the previous answer."

# Earlier messages looked at for code: the last two exchanges.
RECENT_MESSAGES: Final = 4
# Read of each end of a message without its fenced blocks: a request stands before or after a paste.
_READ_CHARS: Final = 1000

_THINKING_TAGS = frozenset({"thought", "thinking"})
_NO_CODE_TAGS = _THINKING_TAGS | {"text", "txt", "console", "output", "log", "markdown", "md"}
_SPL_TAGS = frozenset({"spl", "splunk"})
# Assembler without a fence: an instruction or directive in the operation column, on three lines.
_ASSEMBLER_LINE_RE = re.compile(
    r"^(?:[a-z$#@][\w$#@]{0,62})?[ \t]+(?:csect|dsect|rsect|amode|rmode|using|drop|ltorg|equ|dc|ds|org|end"
    r"|la|lay|larl|lr|l|lh|lm|lg|lgr|st|sth|stm|stg|stc|ic|mvc|mvi|clc|cli|c|cr|a|ar|ah|s|sr|xr|xc|tm|oi|ni"
    r"|b|br|be|bne|bz|bnz|bh|bl|bas|basr|bal|balr|bct|j|je|jne|jz|jnz|jas|brct|ex|svc|wto|open|close|get|put"
    r"|dcb|getmain|freemain|storage|save|return|abend)(?=[ \t]|$)", re.MULTILINE)
_ASSEMBLER_LINES: Final = 3
_C_SOURCE_RE = re.compile(r"^[ \t]*#[ \t]*(?:include|pragma)\b|\bint[ \t]+main[ \t]*\(", re.MULTILINE)


def _holds_code(content: str) -> bool | None:
    """Whether a message holds code; None when what it holds is SPL, which the SPL mode owns."""
    fenced = False
    for tag, code in FENCE_RE.findall(content):
        tag = tag.lower()
        if not code.strip() or tag in _NO_CODE_TAGS:
            continue
        if tag in _SPL_TAGS or (not tag and _PASTED_SPL_RE.search(code.casefold())):
            return None
        fenced = True
    if fenced:
        return True
    text = content.casefold()
    return (_PASTED_CODE_RE.search(text) is not None or _C_SOURCE_RE.search(text) is not None
            or len(_ASSEMBLER_LINE_RE.findall(text)) >= _ASSEMBLER_LINES)


def code_is_recent(history: Sequence[ChatMessage]) -> bool:
    """Whether the newest code of the last two exchanges is a script or program, not SPL."""
    for message in reversed(history[-RECENT_MESSAGES:]):
        held = _holds_code(message.content)
        if held is None:
            return False
        if held:
            return True
    return False


# --- English ---------------------------------------------------------------------------------------
_VERBS = (
    r"(?:fix|correct|repair|debug|rewrite|refactor|redo|modify|update|adjust|improve|simplify|shorten|extend"
    r"|continue|finish|complete|resume|retry|patch|revise|rework|restructure|clean up|tidy|optimi[sz]e"
    r"|carry on|go on|keep going|try again|convert|port|translate|add|remove|delete|drop|replace|rename"
    r"|insert|move|use|make|include|handle|change|set|switch|put|swap|split|reduce|increase|raise|lower"
    r"|take out|get rid of|turn|wrap|merge|declare|define|comment|parameteri[sz]e|undo|revert|restore"
    r"|start over|keep)"
)
_LEAD = (  # what may stand between a sentence's start and its verb
    r"(?:please|pls|plz|kindly|now|also|and|then|but|so|just|ok|okay|no|yes|well|again|instead|next|first|finally"
    r"|hi|hello|thanks|thank you|great|good|right|sorry|hmm|you (?:should|need to|must|have to)"
    r"|(?:i (?:want|need)|i'd like|i would like) you to|let'?s|try to|try and|we need to|you can|maybe|perhaps|to|do)"
)
_IMPERATIVE_RE = re.compile(rf"(?:^|[,:()] ?| -+ ?)(?:{_LEAD}[ ,]+){{0,6}}{_VERBS}\b(?! packs?\b)")
# After "and", "then", "please" inside a sentence that is no question.
_JOINED_RE = re.compile(rf"\b(?:and|then|please|pls|plz|but|so|now|to) (?:please |also |just )?{_VERBS}\b")
_ASKS_YOU_RE = re.compile(
    r"\b(?:(?:can|could|would|will) (?:you|u|we)|(?:is it|would it be) possible to|would you mind)"
    rf" (?:please |also |just |maybe |now |perhaps |try to ){{0,3}}(?:{_VERBS}|\w+ing)\b(?P<rest>.*)")
_POINTS_AT_CODE_RE = re.compile(
    r"^ ?(?:it|this|that|them|these|those)\b|^ ?$|^ ?(?:from|where)\b"
    r"|\b(?:code|script|program|exec|routine|subroutine|macro|csect|dsect|loop|label|lines?|step\d*|comments?"
    r"|checks?|error handling|logging|variable|registers?|statement|version|instead|too|as well"
    r"|again|hard-?coded|return codes?|the (?:dd|job|jcl|rexx|clist|hlasm))\b")
_CODE_THING = (
    r"(?:it|this|that|these|they|everything|(?:the|your|my|this|that|new|same|latest|last) (?:\w+ ){0,2}?"
    r"(?:code|script|program|job|jcl|rexx|exec|clist|hlasm|assembler|macro|routine|proc|csect|step|line|statement"
    r"|version|output|one|fix|change|compile|assembly|label|loop|instruction|card)"
    r"|(?:the )?(?:jcl|rexx|exec|code|script|program|macro)|lines? \d+(?: ?(?:-|to|and) ?\d+)?|step ?\w*\d+"
    r"|the (?:first|second|third|last) \w+)"
)
_FAILS = (
    r"(?:fail(?:s|ed|ing)?|abend(?:s|ed|ing)?|crash(?:es|ed|ing)?|hangs?|bombs?|loops|blows up|blew up"
    r"|wrong(?! to)|broken|incorrect|invalid|errors?|cut off|truncated|incomplete|missing"
    r"|(?:(?:does|did|do|is|was|are|were|wo|will|ca|can|has|have)(?: not|n'?t|nt)|cannot|never|no longer) \w+)"
)
_THING_FAILS_RE = re.compile(rf"\b{_CODE_THING}(?:'s)? (?:[\w'-]+ ){{0,3}}?{_FAILS}\b")
_OPENS_FAILING_RE = re.compile(
    r"^(?:(?:no|sorry|nope|hmm|ok|but|and|now|again|also|yes|well)[ ,]+){0,3}"
    r"(?:(?:does|did|is|was|has|wo|still)(?: not|n'?t|nt) \w+|not (?:fixed|working|right|correct|better|quite|good)"
    r"|fail(?:s|ed|ing)\b|abend(?:s|ed)\b|no (?:luck|change|difference|good)|wrong\b|(?:rc|cc) ?=? ?\d+|error\b"
    r"|syntax error|compile error|jcl error|(?:without|with)\b|the rest\b|(?:shorter|simpler|longer)\b)")
_LINE_GIVES_RE = re.compile(
    r"\b(?:lines? \d+|step ?\w*\d+|label \w+)\b[^,]{0,40}?\b"
    r"(?:gives?|gets?|has|have|is|are|returns?|ends?|ended|sets?|shows?|throws?|produces?|needs?|should|still|raises?"
    r"|causes?|flags?)\b")
_ERROR = (
    r"(?:errors?|abends?|abended|asma\w+|[a-z]{3,4}\d{3,5}[a-z]?|s[0-9a-f]{3}|u\d{4}|(?:rc|cc|maxcc) ?=? ?\d+|return code"
    r"|condition code|syntax|warnings?|same|garbage|nothing|irx\w+)"
)
_I_GET_RE = re.compile(
    r"(?:\b(?:i|we)(?:'m|'re| am| are)? (?:\w+ )?(?:get|got|getting|see|seeing|have|receive|received|hit)"
    rf"|\b(?:getting|got|gives|gave|giving|returns|throws|(?:ends?|ended|fails|failed|stops|stopped|came back|comes back) (?:with|in)))\b.{{0,40}}?\b{_ERROR}\b")
_SAME_RE = re.compile(
    r"\bsame (?:\w+ )?(?:errors?|code|problem|issue|results?|abends?|output|thing|messages?|mistakes?|bug|rc|failure"
    r"|program|script|jcl|exec|answer|one|as before|again)\b|\bidentical\b|\bunchanged\b")
_YOU_DID_RE = re.compile(
    r"\byou(?:'ve| have| just| still| only| also| again){0,3} (?:returned|gave|sent|repeated|posted|pasted|changed|forgot"
    r"|missed|omitted|left|removed|dropped|deleted|broke|ignored|skipped|cut|stopped|lost|added|used|put|made|wrote|didn'?t"
    r"|did not|haven'?t|have not|never)\b")
_STATE_RE = re.compile(
    r"\bnothing (?:has |was )?changed\b|\bno changes?\b|\bnot (?:fixed|changed|corrected)\b"
    r"|\bstill\b(?!.*\b(?:understand|know|sure|unclear|wonder|supported)\b)|\bshould (?:be|have|return|use|not|also|only|go|say|read)\b"
    r"|\b(?:is|are|looks?|seems?) (?:wrong|incorrect|invalid|broken)\b(?! to\b)|\btoo (?:small|big|large|long|short|low|high|many|few)\b"
    r"|\bgarbage\b|^(?:asma|iev|irx|ccn|cbc|igy)\d+\w*\b"
    r"|\b(?:is|are) missing\b|\bmissing (?:a|an|the|from|in|on)\b|\b(?:typo|bug|mistake)s?\b|\bthis time\b"
    r"|\brest of (?:it|the)\b|\b(?:corrected|fixed|working|updated|revised|improved) (?:version|code|script|one|program|jcl|rexx|exec|copy)\b"
    r"|\b(?:i|we) (?:also (?:need|want)|(?:need|want) (?:it|this|that|the \w+) to)\b|\bdidn'?t (?:help|work|change|fix)\b")
_QUESTION_RE = re.compile(
    r"^(?:(?:and|so|but|ok|okay|also|hi|hello|thanks|thank you|great|good|by the way|btw|one more question|then)[ ,]+){0,3}"
    r"(?:what|which|how|when|where|why|who|whose|is|are|was|does|do|did|has|have|may|am|if|in which|in what|for what"
    r"|(?:can|should|could) (?:i|we|a|an|the))\b")
# A question that asks for the change all the same.
_ASKS_CHANGE_RE = re.compile(
    r"\bhow (?:do|can|should|would) (?:i|we|you) (?:fix|correct|solve|repair) (?:it|this|that|the (?:code|script|error|program|jcl|exec))$"
    r"|\bwhat (?:should|must|do) (?:i|we) (?:need to )?(?:change|fix|correct)\b(?!.*\bto\b)")
_QUESTION_POINTS_RE = re.compile(
    rf"\bwhy\b.*\b(?:it|this|that|the (?:code|script|program|jcl|exec|job|rexx)|line \d+) (?:still )?(?:\w+ ){{0,2}}?{_FAILS}\b"
    r"|\bwhy (?:does|did|is|do)(?:n't)? (?:it|this|that|the (?:code|script|program|jcl|exec|job|rexx)|line \d+) (?:still )?(?:\w+ )?(?:fail|abend|crash|loop|end|not)\b")
_LOOKUP_RE = re.compile(
    r"\bwhat (?:does|do|is|are)\b|\bmeaning of\b|\bmeans$|\b(?:explain|describe|tell me|walk me)\b|\bhow does\b", re.MULTILINE)
_SHOW_RE = re.compile(
    r"\b(?:show|repeat|print|display|give|send|post|paste|resend|see) (?:me |us |back )?(?:it|that|this|the|your|my|whole|full)\b")

# --- Hebrew (QUERY_HEBREW_MARKERS_ENABLED) ---------------------------------------------------------
_HE_ASKS = (
    r"(?:תתקן|תתקני|תתקנו|תשנה|תשני|תשנו|תוסיף|תוסיפי|תוסיפו|תסיר|תסירי|תמחק|תמחקי|תוריד|תורידי|תחליף|תחליפי|תמשיך|תמשיכי"
    r"|תשפר|תשפרי|תעדכן|תעדכני|תשלים|תשלימי|תסיים|תסיימי|תשתמש|תשתמשי|תשכתב|תשכתבי|תעשה|תעשי|תטפל|תטפלי|תנסה|תנסי|תכניס"
    r"|תכניסי|תשים|תשימי|תעביר|תעבירי|תוציא|תוציאי|תפצל|תפצלי|תקצר|תקצרי|תגדיר|תגדירי|תהפוך|תהפכי|תגדיל|תקטין|תבטל|תחזיר)"
)
_HE_IMPERATIVES = (
    r"(?:תקן|תקני|תקנו|הוסף|הוסיפי|הוסיפו|הסר|הסירי|מחק|מחקי|החלף|החליפי|המשך|המשיכי|המשיכו|שפר|שפרי|עדכן|עדכני|השלם|השלימי"
    r"|סיים|סיימי|השתמש|השתמשי|שכתב|שכתבי|טפל|נסה|נסי|הכנס|העבר|הוצא|קצר|פצל|(?:שנה|שני|שנו)(?= (?:את|ל|ב)))"
)
_HE_INFINITIVES = (
    r"(?:לתקן|לשנות|להוסיף|להסיר|למחוק|להוריד|להחליף|להמשיך|לשפר|לעדכן|להשלים|לסיים|להשתמש|לשכתב|לטפל|לנסות|להכניס|להעביר"
    r"|להוציא|לקצר|לפצל|להגדיר|להפוך)"
)
_HE_LEAD = r"(?:בבקשה|אנא|נא|עכשיו|גם|אז|אבל|טוב|אוקיי|אוקי|לא|כן|תודה|ועכשיו|ואז|רק|שוב|היי|שלום|בסדר|וגם)"
_HE_IMPERATIVE_RE = re.compile(
    rf"(?:^|[,:] ?)(?:{_HE_LEAD}[ ,]+){{0,4}}ו?{_HE_IMPERATIVES}(?!\w)|(?<!\w)ו?{_HE_ASKS}(?!\w)")
_HE_CAN_RE = re.compile(
    rf"(?<!\w)(?:אפשר|יכול|יכולה|תוכל|תוכלי|צריך|צריכה|חייב|רוצה|מבקש|מבקשת|בבקשה|נא) (?:\S+ ){{0,2}}?{_HE_INFINITIVES}(?!\w)")
_HE_THING = (
    r"(?:זה|זאת|ה?קוד(?: (?:הזה|שלך|החדש))?|ה?סקריפט|ה?תוכנית|ה?תכנית|ה?שגרה|ה?מאקרו|ה?פקודה|ה[-־]? ?(?:jcl|rexx|exec|job|hlasm)"
    r"|ה?ג'?וב|ה?ריצה|ה?קומפילציה|ה?צעד(?: \d+)?|ה?שלב(?: \d+)?|ב?ה?שור(?:ה|ות)(?: \d+)?|הוא|היא|step ?\w*\d+)"
)
_HE_POINTS_RE = re.compile(rf"(?<!\w){_HE_THING}(?!\w)|טיפול בשגיאות|(?<!\w)(?:הערות|לולאה|בדיקה|בדיקת|במקום|שוב)(?!\w)")
_HE_FAILS = (
    r"(?:נכשל|נכשלת|נכשלה|נופל|נופלת|נפל|נפלה|קורס|קורסת|שגוי|שגויה|נקטע|נקטעה|נתקע|נתקעת|חסר|חסרה|חסרים"
    r"|לא (?:עובד|עובדת|רץ|רצה|מתקמפל|מתקמפלת|עבד|עבדה|תוקן|תוקנה|השתנה|נכון|נכונה|תקין|תקינה|מתאים|טוב|עובר|עוברת|עוזר|עזר))"
)
_HE_THING_FAILS_RE = re.compile(rf"(?<!\w){_HE_THING} (?:\S+ ){{0,2}}?{_HE_FAILS}(?!\w)|^{_HE_FAILS}(?!\w)")
_HE_STATE_RE = re.compile(
    r"(?<!\w)(?:עדיין(?!\w)|אות(?:ה|ו|ן|ם) ה?(?:שגיאה|קוד|בעיה|תוצאה|דבר|הודעה|תשובה|סקריפט|טעות|abend|error)"
    r"|(?:שום דבר|כלום) לא (?:השתנה|תוקן)|לא (?:תיקנת|שינית|הוספת|עשית|סיימת|טיפלת|עזר)(?!\w)"
    r"|(?:שכחת|השמטת|החזרת|חתכת|הורדת|מחקת|התעלמת)(?!\w)"
    r"|(?:נתת|שלחת) (?:לי )?(?:שוב|את)(?!\w)|(?:צריך|צריכה|אמור|אמורה) להיות|חסר(?:ה|ים)? )")
_HE_GIVES_RE = re.compile(
    r"(?<!\w)(?:מקבל|מקבלת|מקבלים|קיבלתי|קיבלנו|נותן|נותנת|מחזיר|מחזירה|זורק|זורקת|מסתיים|מסתיימת|יש(?: לי)?) .{0,40}?"
    r"(?:שגיא(?:ה|ות|ת)|abend|error|asma\w+|[a-z]{3,4}\d{3,5}[a-z]?|s[0-9a-f]{3}(?!\w)|rc ?=? ?\d+|cc ?=? ?\d+|טעות)")
_HE_QUESTION_RE = re.compile(
    r"^(?:(?:ו?אז|אבל|תודה|שאלה|אגב|היי|שלום|ועוד שאלה)[ ,:]+){0,2}ו?(?:מה|מהו|מהי|מהם|איך|כיצד|למה|מדוע|מתי|איפה|היכן|האם"
    r"|איזה|איזו|אילו|כמה|מי)(?!\w)")
_HE_QUESTION_POINTS_RE = re.compile(
    rf"(?<!\w)(?:למה|מדוע) {_HE_THING} (?:\S+ )?{_HE_FAILS}(?!\w)|(?<!\w)איך (?:מתקנים|לתקן|אפשר לתקן) (?:את )?(?:זה|הקוד)$"
    r"|(?<!\w)מה (?:צריך|כדאי|עליי) (?:לשנות|לתקן)(?!\w)")
_HE_LOOKUP_RE = re.compile(
    r"(?<!\w)(?:מה (?:זה|פירוש|המשמעות|משמעות|אומר|אומרת|ההבדל|עושה)|מהו|מהי|תסביר|תסבירי|הסבר|הסבירי|להסביר|להבין)(?!\w)")
_HE_SHOW_RE = re.compile(
    r"(?<!\w)(?:תראה|תראי|הראה|הצג|תציג|תציגי|תדפיס|תדפיסי|חזור על|תחזור על|תן|תני|תשלח|תשלחי|שלח)(?!\w)")

# A block that is not closed runs to the end of the message.
_FENCED_RE = re.compile(FENCE_RE.pattern + r"|```.*\Z", re.DOTALL)
_SENTENCE_RE = re.compile(r"[.!?;]+(?=\s|$)|\n+")
_PLAIN_SIGNS = str.maketrans({"\N{RIGHT SINGLE QUOTATION MARK}": "'", "\N{EN DASH}": "-", "\N{EM DASH}": "-",
                              "\N{HORIZONTAL ELLIPSIS}": "\n"})


def _sentences(message: str) -> list[str]:
    """The message's sentences case-folded, one space between words, without its fenced blocks."""
    text = _FENCED_RE.sub("\n", message)
    if len(text) > 2 * _READ_CHARS:
        text = f"{text[:_READ_CHARS]}\n{text[-_READ_CHARS:]}"
    text = text.casefold().translate(_PLAIN_SIGNS)
    return [s for part in _SENTENCE_RE.split(text) if (s := " ".join(part.split()).strip(" ,\"'*"))]


def _english(sentences: list[str]) -> tuple[bool, bool]:
    """Whether the sentences ask for a change, and whether they report a failure."""
    asks = reports = False
    for s in sentences:
        if (you := _ASKS_YOU_RE.search(s)) is not None:
            asks = asks or _POINTS_AT_CODE_RE.search(you["rest"]) is not None
            continue
        if _QUESTION_RE.match(s):
            asks = asks or _ASKS_CHANGE_RE.search(s) is not None
            reports = reports or bool(_QUESTION_POINTS_RE.search(s) or _YOU_DID_RE.search(s))
            continue
        asks = asks or bool(_IMPERATIVE_RE.search(s) or _JOINED_RE.search(s))
        reports = reports or any(rule.search(s) for rule in (
            _THING_FAILS_RE, _OPENS_FAILING_RE, _LINE_GIVES_RE, _I_GET_RE, _SAME_RE, _YOU_DID_RE, _STATE_RE))
    return asks, reports


def _hebrew(sentences: list[str]) -> tuple[bool, bool]:
    """`_english` for the Hebrew words."""
    asks = reports = False
    for s in sentences:
        if _HE_QUESTION_RE.match(s):
            reports = reports or _HE_QUESTION_POINTS_RE.search(s) is not None
            continue
        asks = asks or _HE_IMPERATIVE_RE.search(s) is not None or (
            _HE_CAN_RE.search(s) is not None and _HE_POINTS_RE.search(s) is not None)
        reports = reports or any(rule.search(s) for rule in (_HE_THING_FAILS_RE, _HE_STATE_RE, _HE_GIVES_RE))
    return asks, reports


def asks_to_change_code(message: str, *, hebrew: bool = False) -> bool:
    """Whether a message, sent after code, asks to change, correct or continue it or reports that it
    fails or did not change. A report beside a question about a meaning, or beside a request to see
    the code again, is none."""
    sentences = _sentences(message)
    asks, reports = _english(sentences)
    text = "\n".join(sentences)
    if hebrew and has_hebrew(text):
        he_asks, he_reports = _hebrew(sentences)
        asks, reports = asks or he_asks, reports or he_reports
    if asks:
        return True
    return reports and not any(rule.search(text) for rule in (_LOOKUP_RE, _SHOW_RE, _HE_LOOKUP_RE, _HE_SHOW_RE))


def is_code_follow_up(message: str, history: Sequence[ChatMessage], settings: Settings) -> bool:
    """Whether the turn goes on with code of the chat (`history`: the messages before it). Off with
    coding mode, and never for a message of Splunk search language; the Hebrew words are read only
    while QUERY_HEBREW_MARKERS_ENABLED is on."""
    return (settings.answer_coding_mode_enabled and settings.offers_mode("coding")
            and code_is_recent(history)
            and asks_to_change_code(message, hebrew=bool(marker_prefixes(settings)))
            and not is_spl_request(message))


def _code_blocks(content: str) -> set[str]:
    """The fenced blocks of a text as compared: no trailing blanks, no blank first or last lines,
    and without the indentation of a fence that stands in a list."""
    blocks: set[str] = set()
    for match in FENCE_RE.finditer(content):
        if match.group(1).lower() in _THINKING_TAGS:
            continue
        before = content[content.rfind("\n", 0, match.start()) + 1:match.start()]
        indent = 0 if before.strip(" ") else len(before)
        blocks.add(_without_blank_edges("\n".join(
            line[min(indent, len(line) - len(line.lstrip(" "))):].rstrip()
            for line in match.group(2).split("\n"))))
    return blocks - {""}


def repeats_previous_code(answer: str, history: Sequence[ChatMessage]) -> bool:
    """Whether `answer` holds code and every block of it is a block of the previous assistant answer.
    A block that either answer does not close is none, so an answer cut inside one repeats nothing."""
    previous = next((m.content for m in reversed(history) if m.role == "assistant"), "")
    blocks = _code_blocks(answer)
    return bool(blocks) and blocks <= _code_blocks(previous)
