# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Whether a message orders a script, read from its shape (docs/agent.md#script-wanted): it names a
new thing to be made, says what the thing must do, and asks nothing about something that exists.

The verb of an order is one that makes something, or a want. Any other verb with "a job" behind it works on one
that is there, so in doubt the message is a lookup: a wrong order tells the model never to decline. Pure and linear in the length of the message; no model call, and nothing here logs a message."""

from __future__ import annotations

import re
from typing import Final, Literal, NamedTuple

from rosetta.regexes import find_system_codes
from rosetta.retrieve.filters import names_a_message, without_step_names
from rosetta.retrieve.hebrew import HEBREW_WORD_RE, has_hebrew

type ScriptLanguage = Literal["JCL", "REXX", "HLASM", "C"]

# ---- languages ---------------------------------------------------------------------------------

# ASCII boundaries, so a Hebrew prefix letter written straight before a name leaves it readable; an
# operand (CLASS=C) or a part of a name is none.
BEFORE: Final = r"(?<![A-Za-z0-9=,('\"&./@#$-])"
AFTER: Final = r"(?![A-Za-z0-9+#'/=(]|[.:-][A-Za-z0-9])"
LANGUAGE: Final = (
    r"(?:(?P<JCL>(?i:jcl))|(?P<REXX>(?i:rexx|edit\s+macro)|רקס)|(?P<HLASM>(?i:hlasm|(?:high\s+level\s+)?assembler)|אסמבלר)"
    r"|(?P<OTHER>(?i:cobol|pl/?[i1]|clist|python|java(?:script)?|perl|sql|sas|easytrieve|fortran|groovy|powershell"
    r"|(?:shell|bash|unix)(?=\s+(?:script|program|command))|bash)|C\+\+|C\#|קובול|קליסט|פייתון)"
    r"|(?P<C>(?i:metal\s?c|c(?=\s+(?:program|function|routine|code|source)\b))|C))")
LANGUAGE_WORDS: Final = re.sub(r"\?P<\w+>", "?:", LANGUAGE)
_LANGUAGE_RE: Final = re.compile(BEFORE + LANGUAGE + AFTER)
# "class C", "Appendix C": a letter, not the language.
_LETTER_AFTER_RE: Final = re.compile(
    r"(?i)\b(?:class|appendix|option|register|column|volume|vol|part|section|level|chapter|table|figure|type|key|group"
    r"|panel|letter|step|version|drive|field)\s+$")

_LETTER_BEFORE_RE: Final = re.compile(r"(?:(?<=class)|(?: from)? [A-Z]) to $")  # "class A to C", "the class from A to C"


def named(text: str) -> list[str]:
    """The languages a text names, in order; OTHER for one without a shelf."""
    return [match.lastgroup or "" for match in _LANGUAGE_RE.finditer(text)
            if match.group() != "C" or not _LETTER_AFTER_RE.search(text[max(0, match.start() - 24):match.start()])]


# Each name wherever no other letter and no digit touches it, in any case and the plural: "REXX/ISPF", "(rexx)", "in c", "our JCLs".
# This never picks a language, it only leaves one open, so it counts too much rather than too little: "class C" is one here.
_MENTIONED_RE: Final = re.compile(
    r"(?i)(?<![a-z0-9])(?:" + LANGUAGE + r"|assembly|asm|אסמבלי)(?:(?<=[a-z]{3})e?s)?(?![a-z0-9])")


def mentioned(text: str) -> set[str]:
    """Every language that a text may name; OTHER for one without a shelf."""
    return {match.lastgroup or "HLASM" for match in _MENTIONED_RE.finditer(text)}


def known(name: str) -> ScriptLanguage | None:
    return name if name in ("JCL", "REXX", "HLASM", "C") else None  # type: ignore[return-value]


def languages_of(label: str) -> frozenset[str]:
    """The languages a title or heading names."""
    return frozenset(named(label)) - {"OTHER"}


# ---- the thing that is ordered -----------------------------------------------------------------

# A word inside the name of the thing ("small", "reentrant", "batch"): any but a grammatical one.
_INNER: Final = (
    r"(?:(?!(?i:an?|the|this|these|that|those|my|our|your|their|his|its|of|about|for|why|how|what|which|who|whether|in|on|at|with"
    r"|from|to|by|as|and|or|but|not|if|when|is|are|was|were|be|do|does|did|has|have|had|can|could|will|would|should|must|may"
    r"|i|we|you|he|she|it|they|there|any|every|each|no|down|again)\b)[A-Za-z0-9_/+\#-]+ )")
# A job and an exec are mainframe code by themselves; a program is with a language. "Steps" and "a procedure" are also
# instructions to a person, so they count only with a language or as "job steps".
_OWN_KIND: Final = r"(?i:job ?steps?|job ?streams?|jobs?|step|execs?|procs?|(?:cataloged|in-stream) procedures?)"
_KIND: Final = (
    r"(?:" + _OWN_KIND + r"|(?i:programs?|(?:sub)?routines?|functions?|scripts?|macros?|exits?|code|csect"
    r"|examples?|samples?|skeletons?|versions?))")
_NAMED_KIND: Final = r"(?:" + _KIND + r"|(?i:steps|procedures?))"
_CARDS: Final = r"(?i:(?:dfsort|sort|icetool|idcams|iebcopy|adrdssu|control)(?: control)? (?:cards?|statements?|commands?|steps?|jobs?))"
_LANG: Final = BEFORE + LANGUAGE_WORDS + AFTER
_THING: Final = (
    r"(?P<thing>" + _INNER + r"{0,6}?(?:" + _LANG + r"(?: " + _INNER + r"{0,2}?" + _NAMED_KIND + r"\b)?|" + _CARDS + r"\b|" + _KIND + r"\b"
    r"|" + _INNER + r"(?i:in|using) " + _LANG + r"))")
# What follows a thing. After another noun it is part of a name: "a JCL parameter", "a job class".
_THEN: Final = (
    r"(?= ?[:,(]| ?$"
    r"| (?i:to) (?!(?:(?:run|start|stop|end|move|wait|finish|complete)\b(?! (?:an?|the|my|our) )|(?:be|use|have|work|support)\b))"
    r"| (?i:that|which|who|for|with|without|in|under|from|into|using|on|and|or|plus|as|like|instead|out of|where|called|named|please|pls)\b"
    r"| [A-Z][A-Z0-9$#@]{1,7}(?= ?$| ?[:,(]| (?i:that|which|to|for|in|with|please|pls)\b)"
    r"| (?:const |unsigned |struct )?(?:int|void|char|long|short|double|unsigned)\b"
    r"|(?<=example) of |(?<=examples) of |(?<=skeleton) of |(?<=version) of )")
_NEW: Final = (
    r"(?:(?i:an?|one|two|three|some|another) (?:" + _INNER + r"{0,2}?(?i:example|sample|skeleton|template)s? (?i:of|for) (?:(?i:an?) )?)?)")
_LEAD: Final = (
    r"(?:(?i:hi|hello|hey|please|pls|ok|okay|so|and|also|then|now|thanks)\b[ ,:]*){0,3}")
_WANT: Final = (
    r"(?i:(?:(?:i|we) (?:(?:also|now|just|really|urgently) )?)?(?:need|want|require)|(?:i|we)(?:['’]d| would) like(?: to have)?"
    r"|(?:i|we) could use|(?:(?:i['’]m|i am|we['’]re|we are) )?(?:looking for|after)"
    r"|what (?:i['’]m|i am|we['’]re|we are|i|we) (?:after|need|want|looking for) is) ")
# The verbs that make something new. Any other verb with "a job" behind it operates on one: "release a job that waits".
_VERB: Final = (
    r"(?i:(?:write|code|create|generate|build|make|produce|prepare|draft|develop|design|compose|implement|provide|supply|put together)"
    r"(?: (?:me|us|up|together|out|for me|for us)\b){0,3} )")
_AGAIN: Final = r"(?i:convert|change|translate|turn|port|migrate|transform|rewrite|redo)"
_YOU: Final = (
    r"(?i:(?:can|could|would|will) (?:you|u) (?:please |kindly |maybe )?|(?:i|we)(?:['’]d like| would like| want| need) you to |help me (?:to )?)")
_ASKED_RE: Final = re.compile(
    _LEAD + r"(?:(?i:task|request|wanted|needed) ?: ?" + _NEW + r"?|" + _WANT + _NEW + r"?|(?:" + _YOU + r")?(?i:please |kindly )?(?:"
    + r"(?i:(?:give|get|send|do) (?:me|us) |show (?:me|us) (?=(?:an? |some )?(?:[a-z/]{1,20} ){0,4}(?:example|sample|skeleton)))"
    r"|" + _VERB + r")(?:" + _NEW + r"|(?=" + _INNER + r"{0,3}(?:" + _LANG + r"|" + _CARDS + r"))"
    r"|(?i:the) (?=" + _INNER + r"{0,3}?(?:" + _LANG + r"|" + _CARDS + r")))|(?i:would you mind [a-z]{2,20}ing(?: me| us)?) " + _NEW + r")" + _THING + _THEN)
_HEADED_RE: Final = re.compile(
    _LEAD + _NEW + r"?" + _THING + r"(?: (?i:for|in) " + _LANG + r")?" + _THEN)
_ALONE_RE: Final = re.compile(
    _LEAD + r"(?i:in )?(?P<thing>" + _LANG + r"|" + _CARDS + r")(?: (?i:and|plus) (?:" + _INNER + r"{0,2}(?i:cards?|statements?)|" + _LANG
    + r"))?(?: (?i:please|pls))?$")
# ---- what is there already ---------------------------------------------------------------------

# "this", "it", "the same thing", "our exec", "the job below" is no new thing. Named with a language behind it,
# it is to be written again in that language; a new thing "in this exec" is a part of the code that is there.
_CODE_THING: Final = r"(?:" + _LANG + r"(?: " + _KIND + r"\b)?|" + _KIND + r"\b)"
_WRITE: Final = (
    _LEAD + r"(?:" + _WANT + r"|(?:" + _YOU + r")?(?i:please |kindly )?(?:(?i:(?:give|get|send) (?:me|us) )|" + _VERB + r"))")
_BESIDE: Final = (  # a word between the thing and the language: none that opens a clause
    r"(?:[ ,]+(?!(?i:so|that|which|who|and|or|but|because|when|if|to|with|without|for|where|while|until|unless)\b)[^\s,:]+)")
_IS_KIND: Final = (  # as a target: JCL, and REXX
    r"(?:(?P<JOB>(?i:(?:job ?)?steps?|jobs?|job ?streams?|procs?|(?:catalogu?ed|in-?stream) procedures?))|(?P<EXEC>(?i:execs?)))\b")
_TURN: Final = _LEAD + r"(?:" + _YOU + r")?(?i:please )?"
_SOURCE: Final = r"(?:[^\s,:]+" + _BESIDE + r"{0,8}?[ ,]+|(?=(?i:in|as|to|into) ))"
# "To" before a bare word can be a verb ("to call C"), so a name behind it stands alone or after an article.
_REMADE_RE: Final = re.compile(
    r"(?:" + _TURN + _AGAIN + r" |" + _WRITE + r"(?=(?i:this|that|these|it|the same|my|our|the)\b))" + _SOURCE
    + r"(?:(?:(?i:(?:in|as|into) (?:an? )?|(?:to )?an? )" + _INNER + r"{0,3}?|(?i:to ))" + BEFORE + LANGUAGE + AFTER + r"(?: " + _NAMED_KIND + r"\b)?"
    r"|(?:(?i:(?:as|into) (?:an? )?|(?:to )?an? )" + _INNER + r"{0,2}?|(?i:to ))" + _IS_KIND + r")"
    r"(?= ?[:,(]| ?$| (?i:that|which|so|and|but|with|without|for|to|if|when|using|from|instead|again|this|please|pls)\b)")  # not "in a JCL library"
# Turned into something else, whatever it is: "into a program", "as a small tool", "to some other C".
_INTO_RE: Final = re.compile(
    _TURN + r"(?i:" + _AGAIN + r"|write|make) (?=\S)" + _SOURCE
    + r"(?i:(?:into|as) \S|to (?:an?|one|two|three|some|several|another) |to (?=" + _INNER + r"{1,3}?" + _LANG + r"))(?P<THING>)")
_PART_RE: Final = re.compile(
    r"(?:" + _WRITE + r"|" + _LEAD + r"(?:" + _YOU + r")?(?i:please )?(?i:add|insert|put|include) )"
    r"(?P<part>(?:(?i:an?|one|two|three|some|another|the) )?(?:" + _INNER + r"{1,6}?(?i:in|into|inside|within|to)"
    r"|" + _INNER + r"{0,3}?(?i:comments?|comment block|header|check|handler|label|loop|branch) for)"
    r"|(?i:another|one more|an? (?:additional|further|extra)) " + _INNER + r"{1,4}?(?i:for)) "
    r"(?:(?i:this|that|these|my|our|the) " + _INNER + r"{0,3}?(?P<whole>" + _CODE_THING + r")|(?i:this|it)(?= ?$| ?[,:]| (?i:that|which|to|after|before)\b))")
# Words with an article behind them that are no imperative.
_GRAMMAR: Final = (
    r"have|got|had|let|like|ran|wrote|made|sent|took|found|gave|saw|kept|left|lost|came|went|built|is|are|was|were|be|does|did|has|can"
    r"|could|will|would|should|must|may|might|do (?!me|us)|i|we|you|he|she|it|they|there|this|that|these|those|my|our|your|their|the"
    r"|an?|one|any|every|each|no|not|in|on|at|for|from|with|without|after|before|when|while|if|as|since|because|but|or|and|both|all|to|of"
    r"|by|via|per|than|until|during|what|which|who|why|how|where|only|same|another|some|need|want|please|use|given")
# An imperative with its object: at the start of a sentence, or after the colon of a headline.
_COMMAND_RE: Final = re.compile(
    r"(?:^|[:;] )(?i:(?!(?:" + _GRAMMAR + r")\b)[a-z]{2,20}(?<!ed)(?<!ing)(?<![^s]s)\b (?:an?|the|all|only|each|every|one|two|three|it|its|this|these)\b"
    r"|(?<=: )(?:copy|read|print|merge|sort|count|convert|list|delete|compare|split)\b)")
_OWN_RE: Final = re.compile(_OWN_KIND + r"\b|(?i:scripts?)\b|" + _CARDS + r"|אסמבלר|רקס|ג['׳]?וב|סקריפט")
_CLIST_RE: Final = re.compile(r"(?i)\bclist\b|קליסט")  # written with the rules for REXX, but it has no shelf
_PURPOSE_RE: Final = re.compile(
    r"(?i) (?:to (?!(?:use|be|have|work|support|finish|complete|wait|jcl|rexx|clist|hlasm|assembler|c|cobol|pl/?i|python|java|proc|cics|db2|ims"
    r"|jes[23]?|sdsf|ispf|uss|unix|z/?os)\b)[a-z]|for (?!string)[a-z]{2,20}ing\b|please\b|pls\b|בבקשה)"
    r"| ל(?!הבדיל|הבין|השוו)(?:ה[א-ת]{3,}|(?:מחיק|פריק|דחיס|קריא|כתיב|טעינ|בדיק|יציר|בניי|שליח|ספיר)[תה]"
    r"|מיון|מיזוג|גיבוי|שחזור|עדכון|ניקוי|איחוד|פיצול|חיפוש)(?!\w)")
_CHANGE_RE: Final = re.compile(
    _LEAD + r"(?:" + _YOU + r")?(?i:please )?(?i:" + _AGAIN + r"|make|modify|refactor|extend|adapt|update|simplify|restructure) (?i:this|these|the|my|our|it)\b")

# ---- what the thing must do --------------------------------------------------------------------

_MUST: Final = re.compile(
    r"(?i)\b(?:must|should|shall|may not|do not|don['’]t|please|pls|no (?!later|longer|one|idea)\w+)\b"
    r"|חייב|בבקשה|(?<!\w)(?:בלי|ללא|אסור)(?!\w)")
_PROTOTYPE: Final = re.compile(r"\b\w{1,64} ?\((?:const |unsigned |struct )?(?:int|void|char|long|short|double|unsigned)\b")
_DOES: Final = re.compile(  # what it does: "that reads", "it prints"
    r"(?i)\b(?:that|which|it|and|then)\s(?!(?:is|was|has|does|this|its|as|us|fails|hangs|abends"
    r"|loops|stops|keeps|supports|needs|always|sometimes|gives)\b)[a-z]{2,20}s\b|\b(?:that|which) will [a-z]"
    r"|(?<!\w)ש(?!(?:לי|לנו|לך|לא|רץ|רצה|היה|הייתה|יש|אין|הוא|היא|אני|אנחנו|נפל|נופל|נכשל|נתקע|הסתיים)(?!\w))[א-ת]{3,}")
_MARKS: Final = (
    _MUST, _PROTOTYPE, _DOES,
    re.compile(  # what it is for: "to copy", "for copying"
        r"(?i)\bto (?!(?:me|us|the|our|my|this|that|another|use|have|work|support|finish|complete|wait|end|run)\b)[a-z]{3,20}\b|\bfor [a-z]{2,20}ing\b|(?<!\w)ל[א-ת]{3,}"),
    re.compile(r"(?i)\b(?:return code|exit code|rc|r15|ends? with|stops? with|returns?)\s?=?\s?\d|\bin r15\b|\b\d{1,2} (?:if|when|for)\b|קוד (?:חזרה|סיום)"),
    re.compile(r"(?i)\b(?:if|unless|otherwise|only|when|instead)\b|(?<!\w)(?:אם|ואם|כאשר|אחרת|רק)(?!\w)"),
    re.compile(
        r"(?i)\bcol(?:umn)?s?\.? \d|\b[fv]ba? \d|\blrecl\b|\b\d+[ -]?(?:bytes?|char(?:acter)?s?|digits?|cylinders?|tracks?)\b|\boffset \d"
        r"|\bsorted\b|\brecords? (?:of|up)\b|עמוד(?:ה|ות)|תווים|רשומות"),
    re.compile(r"\bDD(?: names?|:| )\s?[A-Z][A-Z0-9]+|\bPARM\b|\bSYSOUT\b"),
    re.compile(r"(?i)\b(?:reentrant|rent|amode|rmode|lp64|no le|in batch|standard linkage)\b"),
    re.compile(r"\b[A-Z][A-Z0-9$#@]{1,7}(?:\.[A-Z0-9$#@*]{1,8}){1,20}"),
)

# ---- what is no order --------------------------------------------------------------------------

_ASKS_RE: Final = re.compile(  # a sentence that asks, with or without its sign
    _LEAD + r"(?i:what(?! (?:i|we)\b)|why|how|who|whose|explain|describe|tell me)\b|\s*[ובלמש]{0,2}(?:מה|מהו|מהי|איך|כיצד|למה|מדוע|האם|איפה|היכן|מתי"
    r"|איזה|איזו|אילו|כמה|מי|הסבר|תסביר|תסבירי)(?!\w)")
_ASKS_LATER_RE: Final = re.compile(  # "..., is this true", "..., which option"
    r"(?i), (?:(?:is|are|does|do) (?:this|that|it|there|we|i)|right$|correct$|where (?:is|are|do|does|can)\b|why\b|how (?!many|much)"
    r"|(?:what|which) \w+\W*$)|, (?:מה|איך|כיצד|למה|מדוע|האם|איפה|היכן|מתי)(?!\w)")
_LOOKS_UP_RE: Final = re.compile(
    r"(?i)\b(?:syntax|meaning|differences?|maximum|limits?|size of|documented|documentation|manual|explain|explained|whether|necessary|wrong)\b|\bor (?:not|is|can)\b")
_FAILS_RE: Final = re.compile(
    r"(?i)\b(?:fails|failed|failing|hangs|abended|abends|crashes|crashed|loops|stopped|ended|got|gave|worked|(?:does ?n[o'’]t|not) work(?:ing)?)\b")
_MORE_CODE_RE: Final = re.compile(r"(?im)^[ \t]*#include[ \t]*[<\"]|^\S*[ \t]+csect\b")
_CODE_LINE_RE: Final = re.compile(r"(?m)^(?://|/\*).*$")
_FENCED_RE: Final = re.compile(r"(?ms)^`{3}.*?(?:^`{3}|\Z)")
_BLANKS_RE: Final = re.compile(r"[ \t]+")
SEAM_RE: Final = re.compile(r"(?<=[א-ת])[-־]?(?=[A-Za-z])")
_SENTENCE_RE: Final = re.compile(r"[^.!?;\n]+(?:[.!?;](?!\s|$)[^.!?;\n]*)*[.!?;]?")
_CLAUSE_RE: Final = re.compile(r", (?=(?:so|please|then|now)\b)")

# ---- Hebrew ------------------------------------------------------------------------------------

_HE_KIND: Final = r"(?:תוכנית|תכנית|(?:תת[- ]?)?שגר[הת]|פונקצי[הית]{1,2}|סקריפט|קוד|מאקרו|פרוצדורה|אסמבלר|רקס)"
_HE_OWN: Final = r"(?:ג['׳]?וב|" + _OWN_KIND + r"\b|(?i:jcl|rexx|hlasm)\b)"
_HE_THING: Final = (
    r"(?P<thing>(?:" + _HE_KIND + r"|" + _HE_OWN + r"|" + _LANG + r")(?: (?:ב ?)?(?:" + _HE_KIND + r"|" + _KIND + r"\b|" + _LANG
    + r"|קטנ?ה?|קצר?ה?|פשוטה?|חדשה?|קטן)){0,3})")
_HE_THEN: Final = r"(?= ?[:,(]| ?$| ש[א-ת]{2,}| ל[א-ת]{3,}| (?:עם|בבקשה|בלי|ללא|ב)(?!\w))"
_HE_LEAD: Final = r"\s*(?:(?:היי|שלום|אנא|בבקשה|נא)[ ,]+){0,2}"
# An imperative is also an ordinary word: not "it is written that", "written in".
HE_IMPERATIVES: Final = (
    r"(?:כתוב(?!\s+(?:ש(?!גר)|ב(?!בקשה)|כי\s))|כתבי|כתבו|צור|צרי|צרו|הכן|הכיני|הכינו|בנה|המר|המירי|המירו|תרגם|תרגמי|תרגמו|שכתב|שכתבי)"
)
_HE_WRITE: Final = (
    _HE_LEAD + r"(?:(?:(?:אני|אנחנו|אנו) )?(?:גם )?(?:צריכ?(?:ך|ה|ים|ות)|רוצ(?:ה|ים|ות)|מחפש(?:ת|ים|ות)?)|דרוש(?:ה|ים|ות)?|נדרש(?:ת|ים|ות)?"
    r"|אשמח לקבל|אפשר(?: לקבל)?|(?:תן|תני|תנו|(?:ת?שלח|תביא)י?) (?:לי|לנו)"
    # As in English, the verbs that make something; any other works on a job that is there.
    r"|(?:(?:תוכלי?|אפשר|אתה יכול|את יכולה) ל(?:כתוב|יצור|הכין|בנות|ייצר|פתח|הרכיב|המיר|תרגם|שכתב|תת)"
    r"|ת(?:כתו?בי?|כתבו|יי?צור|צור|יצרי|יצרו|כין|כיני|כינו|בנה|בני|בנו|ייצרי?|פתחי?|רכיבי?|עשה|עשי|מירי?|תרגמי?|שכתבי?)"
    r"|" + HE_IMPERATIVES + r")(?: לי| לנו)?) ")
_HE_ASKED_RE: Final = re.compile(_HE_WRITE + _HE_THING + _HE_THEN)
_HE_OURS: Final = r" (?:הזה|הזאת|הזו|שלי|שלנו|שלמטה|שלמעלה)(?!\w)"
_HE_TARGET: Final = (
    r"(?:[בכל][-־ ]?(?:(?:שפת|" + _HE_KIND + r") ){0,2}" + LANGUAGE + AFTER
    + r"|[כל][-־ ]?(?:(?:שני|שלושה|כמה) )?(?:(?P<JOB>ג['׳]?וב(?:ים)?(?!\w)|(?i:jobs?|procs?)\b)|(?P<EXEC>(?i:execs?)\b)))"
    r"(?!" + _HE_OURS + r")")
_HE_AGAIN: Final = (
    _HE_LEAD + r"(?:[^\s,:]+ ){0,3}?(?:(?:ל|ת)?(?:המיר|תרגם|שכתב|הפוך)|המר|תמירי?|תתרגמי|תשכתבי|תהפכי|הפכי) [^\s,:]+(?: [^\s,:]+){0,6}?[ ,]+")
_HE_REMADE_RE: Final = re.compile(
    r"(?:" + _HE_AGAIN + r"|" + _HE_WRITE + r"את(?: [^\s,:]+){1,6}?[ ,]+)" + _HE_TARGET)
_HE_INTO_RE: Final = re.compile(_HE_AGAIN + r"[לכ][-־ ]?[א-ת]{2,}(?P<THING>)")
_HE_HEADED_RE: Final = re.compile(_HE_LEAD + _HE_THING + r"(?= ?[:,]| בבקשה| ש[א-ת]{2,}| ל[א-ת]{3,})")
_POLITE_RE: Final = re.compile(_LEAD + r"(?:" + _YOU + r"|(?i:would you mind) )")
_GREETS_RE: Final = re.compile(r"(?i)(?:hi|hello|hey|good (?:morning|evening)|dear|thanks|היי|שלום)(?: \w{1,20}){0,2}[ ,.!]*")
_HE_POLITE_RE: Final = re.compile(_HE_LEAD + r"(?:אפשר|תוכלי?|אתה יכול|את יכולה)(?!\w)")


_KIND_LANGUAGES: Final = {"JOB": "JCL", "EXEC": "REXX"}


class Ordered(NamedTuple):
    """The thing a sentence orders and the rest of that sentence, and how it is ordered: 'asked' for, as the
    'head' of the message ("REXX exec: ..."), or 'alone' in a sentence ("JCL please.")."""

    thing: str
    rest: str
    how: Literal["asked", "head", "alone"]


class Existing(NamedTuple):
    """Code that is to get a new part: the words that name it, and those of the part."""

    words: str
    other: str


def holds_code(message: str) -> bool:
    return any(form.search(message) is not None for form in (_CODE_LINE_RE, _FENCED_RE, _MORE_CODE_RE))


def prose(message: str) -> str:
    """The message without the code in it, each run of blanks as one."""
    return _BLANKS_RE.sub(" ", _CODE_LINE_RE.sub("", _FENCED_RE.sub("\n", message)))


def _sentences(message: str, hebrew: bool) -> list[str]:
    text = prose(message)
    if hebrew:
        text = SEAM_RE.sub(" ", text)
    clauses = [clause.strip() for match in _SENTENCE_RE.finditer(text) for clause in _CLAUSE_RE.split(match.group())]
    return [clause for clause in clauses if clause and not _GREETS_RE.fullmatch(clause)]


def _ordered(sentence: str, first: bool, hebrew: bool) -> Ordered | None:
    sentence = sentence.rstrip(".!?; ")
    how: Literal["asked", "head", "alone"] = "asked"
    match = _ASKED_RE.match(sentence) or (_HE_ASKED_RE.match(sentence) if hebrew else None)
    if match is None:
        how, match = "alone", _ALONE_RE.match(sentence)
    if match is None and first:
        how, match = "head", _HEADED_RE.match(sentence) or (_HE_HEADED_RE.match(sentence) if hebrew else None)
    if match is None:
        return None
    return Ordered(match.group("thing"), sentence[match.end("thing"):], how)


def ordered_thing(message: str, hebrew: bool = False) -> Ordered | None:
    """The first thing the message names in the place of an order, whatever else it says."""
    hebrew = hebrew and has_hebrew(message)
    return next((order for number, sentence in enumerate(_sentences(message, hebrew))
                 if (order := _ordered(sentence, number == 0, hebrew)) is not None), None)


def _remade(sentence: str, hebrew: bool) -> str | None:
    sentence = sentence.rstrip(".!?; ")
    match = _REMADE_RE.match(sentence) or (_HE_REMADE_RE.match(sentence) if hebrew else None)
    if match is not None and match.lastgroup == "C" and _LETTER_AFTER_RE.search(
            _LETTER_BEFORE_RE.sub(" ", sentence[:match.start("C")])):
        return None
    if match is None:
        match = _INTO_RE.match(sentence) or (_HE_INTO_RE.match(sentence) if hebrew else None)
    if match is None:
        return None
    of = match.lastgroup or ""
    return _KIND_LANGUAGES.get(of, of)


def remade(message: str, hebrew: bool = False) -> str | None:
    """The language that code which is there is to be written again in: "write this in REXX", "our exec as a C program".
    THING where the words do not say it: "into a program"."""
    hebrew = hebrew and has_hebrew(message)
    return next((found for sentence in _sentences(message, hebrew) if (found := _remade(sentence, hebrew)) is not None), None)


def _part(sentence: str) -> Existing | None:
    match = _PART_RE.match(sentence.rstrip(".!?; "))
    return Existing(match.group("whole") or "", match.group("part")) if match else None


def part_of_code(message: str) -> Existing | None:
    """The code that is to get a new part, and that part: "another step in this exec". Hebrew needs no rule of its
    own: "ג'וב בסקריפט הזה" is read as one thing."""
    return next((part for sentence in _sentences(message, False) if (part := _part(sentence)) is not None), None)


def _asks(sentence: str, ordered: bool, hebrew: bool) -> bool:
    """Whether a sentence asks something. "Could you write ...?" orders."""
    if _ASKS_RE.match(sentence) or _ASKS_LATER_RE.search(sentence):
        return True
    polite = _POLITE_RE.match(sentence) or (hebrew and _HE_POLITE_RE.match(sentence))
    return sentence.endswith("?") and not (ordered and polite)


def _is_ours(thing: str, text: str) -> bool:
    """Whether the thing is mainframe code: by its own name, or by a language the message names."""
    in_thing, in_text = (set(named(_CLIST_RE.sub("REXX", part))) for part in (thing, text))
    return in_thing != {"OTHER"} and (bool(in_text - {"OTHER"}) or _OWN_RE.search(thing) is not None)


def _marks_needed(order: Ordered, text: str, commanded: bool) -> int | None:
    """How many kinds of marks make this an order. None: the headline is one of a report or a lookup."""
    if order.how != "head":
        return 1 if order.how == "asked" else 2
    line = order.thing + order.rest
    if _FAILS_RE.search(line) or _LOOKS_UP_RE.search(line):
        return None
    language_alone = _LANGUAGE_RE.fullmatch(order.thing) is not None
    if (language_alone and _PURPOSE_RE.match(order.rest)) or (commanded and ":" in order.rest):
        return 1
    demanded = commanded or _MUST.search(text) is not None or _PROTOTYPE.search(text) is not None
    listed = order.rest.lstrip().startswith((":", ",")) or ":" in order.rest[:60]
    # "REXX that reads SYSIN leaves out a line" reports; "JCL: when a step ends with 4" looks something up.
    return 2 if demanded or (listed and (not language_alone or _DOES.search(text) is not None)) else None


def orders_a_script(message: str, hebrew: bool = False) -> bool:
    """Whether the message orders a script; False in doubt. 'hebrew': Hebrew words are read too."""
    hebrew = hebrew and has_hebrew(message)
    order: Ordered | None = None
    again: str | None = None
    commanded = changes = False
    sentences = _sentences(message, hebrew)
    for number, sentence in enumerate(sentences):
        here = _ordered(sentence, number == 0, hebrew)
        written = _remade(sentence, hebrew)
        if _asks(sentence, here is not None or written is not None, hebrew):
            return False
        order, again = order or here, again or written or (_part(sentence) and "THING")
        # Never the order's own verb.
        commanded = commanded or _COMMAND_RE.search(here.rest if here else sentence) is not None
        changes = changes or _CHANGE_RE.match(sentence) is not None
    text = "\n".join(sentences)
    if not hebrew:
        text = HEBREW_WORD_RE.sub(" ", text)  # without the key no Hebrew word counts
    codes = {*find_system_codes(text)} & {*find_system_codes(without_step_names(message))}
    reports = bool(names_a_message(text) or codes)
    if order is not None and not _is_ours(order.thing, text):
        order = None
    if holds_code(message) and not reports and (
            changes or again not in (None, "OTHER") or (order is not None and order.how == "asked")):
        return True  # the code below says what it must do
    if order is None:
        return False
    marks = sum(mark.search(text) is not None for mark in _MARKS) + commanded
    needed = _marks_needed(order, text, commanded)
    if needed is not None and reports:
        needed = 3  # beside a message or a completion code a few words are a report
    return needed is not None and marks >= needed
