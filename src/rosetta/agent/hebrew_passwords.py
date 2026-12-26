"""Where a Hebrew sentence gives a password (docs/agent.md#chat-auto-compact).

The credential rule of `chat_compact` reads English, and Hebrew as far as the two have one order. This reads Hebrew by its own order,
beside that rule: what either of them finds is taken out, so a sentence that is not understood here is read as without this module.

A value counts only where the sentence ties it to the noun: the noun, words that describe it, what gives the value, the value, and
nothing else between them. What Hebrew leaves open is not guessed. Its "to" is also "for": behind it, a value that may as well be the
name of a user or a system counts only where the sentence says whose password it is, or that the password itself became another."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Final

# Each part has a bound, so the time grows with the length of the text alone.
_B: Final = r"[^\S\n]{1,4}"  # between two words of a line
_GAP: Final = r"\s{0,8}(?:[-*•]\s{1,3})?"  # before a value, which may stand on the next line
_SIGNS: Final = "\"'*_`״׳"
_VALUE: Final = rf"[{_SIGNS}]{{0,3}}(?P<value>[^\s,;()'\"`:|״׳א-ת][^\s,;()'\"`|״׳א-ת]*+)"

_IS: Final = r"ו?(?:היא|הוא|הייתה|היתה|היה|תהיה|יהיה|הינה|הנה|זה|זו|נשארה|עדיין|עכשיו|כעת|כרגע)(?!\w)"
_WHEN: Final = rf"(?:אתמול|היום|הבוקר|שוב|כבר|מחדש|בהצלחה)(?:{_B}ב(?:ערב|בוקר|לילה))?(?!\w)"
# A verb of change, by its root; and those that say of the noun itself that it became another. The Hebrew noun is feminine: a verb in
# the other form speaks of something else, as in "the length of the password was changed".
_VERB: Final = r"[א-ת]{0,2}(?:שינ|שנ|שונ|חלי?[פף]|אי?פ[סו]|אופס|עו?דכ|גדי?ר|קב[ועי]|חזר|תחל)[א-ת]{0,4}(?!\w)"
_BECAME: Final = r"[שו]?(?:שונתה|השתנתה|תשתנה|תשונה|הוחלפה|תוחלף|הפכה|(?(she)(?!)|(?:שונה|ישונה|הוחלף|יוחלף)))(?!\w)"
_LATIN: Final = r"[a-z#$@][\w#$@./-]{0,19}"
_WORD: Final = rf"(?!{_IS}|{_VERB})(?:[א-ת][א-ת\"'״׳-]{{1,14}}(?!\w)|{_LATIN})"
_WHO: Final = rf"(?:ה-)?{_WORD}(?:{_B}(?:ה{_WORD}|{_LATIN}))?"
_FOR_WHOM: Final = rf"ל(?:י|ו|ה|ך|נו|הם|כם|[-־]?{_LATIN}|משתמשת?(?:{_B}{_LATIN})?)(?!\w)"

# "The length of the password", "resetting the password": what follows is said of the first noun.
_HEAD: Final = r"(?:(?<!ת\s)|(?<=\bאת\s))" + "".join(
    rf"(?<!{word}\s)" for word in ("אורך", "תוקף", "שדה", "קובץ", "כללי", "שינוי", "איפוס", "עדכון"))
_NOUN: Final = (
    r"(?<!\w)(?:(?P<she>[ושכבלמה]{0,3}סי?סמ(?:[האת]|ת(?:י|ך|ו|ה|ם|ן|נו|כם)))"
    rf"|[ושכבלמ]{{0,2}}(?:ה?קוד{_B}ה?(?:גישה|סודי)|(?:ה-?)?(?:password|passphrase|passcode)|(?P<token>ה?טוקן)))(?!\w)")
_ABOUT: Final = (
    rf"(?:{_B}(?>ה?(?:חדש|יש[נן]|קוד[מם]|זמני|נוכחי|ראשו[נן]י?|נכו[נן]|קבוע|מעודכ[נן]|אחרו[נן]|סופי|בא)[הת]?(?!\w)"
    r"|(?P<mine>(?:של|אצל)(?:י|ך|ו|ה|נו|כם|הם|הן)(?!\w))"
    rf"|(?P<far>(?P<whose>(?:של|עבור|אצל){_B}{_WHO})|(?:(?<=סמת\s)|[לב][-־]?){_WHO}|מ[א-ת]{{2,12}}(?!\w)"
    r"|ש(?:קיבל|הוגדר|הגדר|נקבע|קבע|נתנ|נית[נן]|נשלח|שלח|נמסר|מסר|הזנ|בחר|רשמ)[א-ת]{0,4}(?!\w)))){0,3}")

# The value behind "is", behind a sign, in the next cell, or right behind the noun; also behind "the new one" or "it is" after a
# sentence that the password was changed.
_SAID: Final = re.compile(
    rf"{_HEAD}{_NOUN}{_ABOUT}"
    rf"(?:{_B}{_VERB}(?:{_B}{_WHEN})?[.,;]?(?:{_B}ו?החדשה(?!\w)|(?={_B}(?:{_IS}{_B})?ו?(?:היא|הוא){_B})))?"
    rf"(?:(?P<sure>(?:{_B}{_IS}){{1,3}}(?:[^\S\n]?[:=]|{_B}[-–—])?\s{_GAP})|[*_]{{0,3}}(?:[^\S\n]?[:=][*_]{{0,3}}|{_B}[-–—]\s){_GAP}"
    rf"|[*_]{{0,3}}[^\S\n]{{0,40}}\|[^\S\n]{{0,9}}|(?(far)(?!)|{_B})){_VALUE}", re.IGNORECASE)
# What the password was changed to, with the verb before the noun or behind it.
_CHANGED: Final = re.compile(
    rf"(?:(?<!\w)(?P<verb>{_VERB})(?:{_B}{_WHEN})?{_B}(?:(?P<whom>{_FOR_WHOM}){_B})?(?:את{_B})?|{_HEAD}){_NOUN}{_ABOUT}"
    rf"(?(verb)|{_B}(?:(?P<sure>{_BECAME})|{_VERB}))"
    rf"(?:{_B}(?>{_WHEN}|(?:על{_B}ידי|ע[\"״]י){_B}{_WHO}|מ[-־]?{_VALUE.replace('value', 'old')}[{_SIGNS}]{{0,3}})){{0,2}}"
    rf"{_B}(?:(?P<as>כ[-־]?|בתור{_B}|להיות{_B}|לערך{_B}(?:ה?חדש{_B})?)|ל[-־]?:?{_GAP}){_VALUE}", re.IGNORECASE)
# The value before the noun.
_FIRST: Final = re.compile(
    rf"(?<!\S)\(?{_VALUE}[{_SIGNS}]{{0,3}}{_B}"
    rf"(?:(?:היא|הוא|הייתה|היתה|היה|תהיה){_B}|(?:(?:הוגדר|נקבע|נבחר|משמש|שימש)[הת]?{_B})?(?=כ)){_NOUN}", re.IGNORECASE)

_HEBREW: Final = re.compile("[א-ת]")
_STEM: Final = re.compile("סי?סמ|קוד|טוקן|pass", re.IGNORECASE)
_NAME: Final = re.compile(r"[A-Z0-9#$@._/-]+|[a-z0-9#$@._/-]+")
_ENDS: Final = re.compile(rf"[{_SIGNS})]{{0,4}}(?:[.;!?]?[^\S\n]*(?:$|\|)|[.;!?]\s|,\s+[א-ת(]|\s+[(–—-])", re.MULTILINE)


def places(text: str) -> Iterator[tuple[int, int, bool]]:
    """Where a value stands, and whether it is said to be a token; in no order, and whatever the value looks like."""
    if not (_HEBREW.search(text) and _STEM.search(text)):
        return
    for pattern in (_SAID, _CHANGED, _FIRST):
        for match in pattern.finditer(text):
            token, start = match["token"] is not None, match.start("value")
            value = match["value"].rstrip(".:!?*_")
            if pattern is not _FIRST and _NAME.fullmatch(value):
                # It may be a name that begins what is said next, or a number that counts something.
                ended = _ENDS.match(text, start + len(value)) is not None
                if pattern is _SAID:
                    tied = ended or match["sure"] or text[start - 1] in "\"'`״׳"
                else:
                    tied = any(match[of] for of in ("sure", "as", "mine", "whose", "whom")) and (
                        ended or not value.isdigit())
                if not tied:
                    continue
            yield start, match.end("value"), token
            if pattern is _CHANGED and match["old"]:
                yield *match.span("old"), token
