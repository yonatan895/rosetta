"""Which earlier message a chat follow-up is about, read from the words alone (no model call).

Used only while CHAT_FOLLOWUP_TOPIC_ENABLED is on (docs/agent.md#follow-up-topic), except the two
word readers the document front shares (`name_words`, `all_words`). The rules
lean on what the turn searched before the key existed: a message naming no identifier keeps its
anchor unless it plainly opens another topic, and one naming an identifier gets an anchor only
when nothing but pointing words stands beside it. Nothing here logs any part of a message."""

from __future__ import annotations

import re
from dataclasses import dataclass

from rosetta.agent.answer import names_subject
from rosetta.retrieve.hebrew import DEFAULT_PREFIXES, MIN_BASE_LETTERS
from rosetta.retrieve.split import _is_entity_token  # the one rule of a name-shaped word

# Earlier user messages read for a subject; past them the previous message is the anchor.
LOOKBACK_MESSAGES = 5
# Content words that make a question complete: beside a name, and without one.
COMPLETE_WITH_NAME = 2
COMPLETE_WITHOUT_NAME = 4

# A Latin word (a name may hold . / - $ # @), a Hebrew word, a word of another script. A Hebrew
# prefix written onto a Latin name ("בRACF", "ב-RACF") is a word of its own.
_WORD_RE = re.compile(
    r"[A-Za-z0-9$#@]+(?:[./'’-][A-Za-z0-9$#@]+)*|[א-ת]+(?:['\"׳״][א-ת]+)*|[^\W\d_]+"
)
_BREAK_RE = re.compile(r"[)\"']*(?:[,;:.?!](?=\s)|\n)")

def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# Words that carry no subject. The second group is content only beside another word: a question
# made of them ("what is the default?", "show an example") asks about something said earlier.
_FUNCTION_WORDS = _words(
    "a an and or but so then also too the this that these those it its they them their there here "
    "i me my we us our you your is are was were be been being am do does did done doing don doesn "
    "didn isn aren wasn can could cannot will would shall should may might must have has had "
    "what which who whom whose when where why how if whether of in on at by for from to with "
    "without into out up down over under about after before between during per as than not no yes "
    "ok okay please thanks thank hi hello great just only any some all each every both other "
    "another more most less much many same such very again still now next later first last one ones "
    "else instead well "
    "מה מהו מהי מי איך כיצד למה מדוע מתי איפה היכן האם איזה איזו אילו כמה של את על אל עם בלי לפני "
    "אחרי כאשר אם או גם רק עוד יותר פחות זה זאת זו אלה אלו הוא היא הם הן אני אתה אנחנו לי לו לה להם "
    "לנו לך שלי שלו שלה שלהם יש אין היה הייתה היו יהיה להיות צריך צריכה צריכים אפשר ניתן יכול יכולה כן "
    "לא לגבי בנוגע אותו אותה אותם אותן בו בה בהם כל כמו אחר אחרת כאן שם אז אבל כך ככה תודה בבקשה"
)
_DEPENDENT_WORDS = _words(
    "show tell give explain describe elaborate example examples sample detail details default "
    "defaults step steps risk risks reason reasons cause causes mean means meaning value values "
    "option options parameter parameters syntax summary summarize summarise repeat continue expand "
    "further change changes set use used using make need needs want work works happen happens get "
    "דוגמה דוגמא דוגמאות הסבר תסביר הסבירי להסביר פרט פירוט פרטים תראה הראה תן תני ברירת מחדל ערך "
    "ערכים שלב שלבים סיכון סיכונים סיבה סיבות פרמטר פרמטרים תחביר משמעות אומר אומרת עושה עושים לעשות "
    "לשנות משנים קורה"
)
# Words that name the chat itself: "your last answer", "the previous step".
_CHAT_WORDS = _words("answer above earlier previous תשובה התשובה לעיל קודם הקודם הקודמת")
# A word pointing back to something said before.
_BACK_REFERENCES = _words(
    "it its this that these those they them their there "
    "זה זאת זו אלה אלו הוא היא הם הן אותו אותה אותם אותן בו בה לו לה שלו שלה להם בהם"
)
# "is it possible to ...", "how long does it take to ...": the pronoun points at nothing.
_AFTER_EMPTY_IT = _words(
    "possible necessary required needed safe normal better best recommended allowed worth take takes "
    "ok okay true"
)
# Words after which a pronoun may point at something in the same message.
_CLAUSE_WORDS = _words(
    "and or but if when while because so since until unless before after then which who "
    "או אם כאשר אבל אז כי לפני אחרי"
)
# All that a follow-up leaving its subject out holds beside a name ("and what about IEA501I?",
# "in JES3?"): words that point, a question word asking "about", and the kind of thing named.
_POINTERS = _words(
    "and but also or about same too instead for in on with under "
    "ו וב ול ב ל גם אבל או לגבי בנוגע עם ועם על ועל"
)
_ASKING = _words("what how מה ומה")
_ABOUT = _words("about לגבי בנוגע עם על")
_NAME_KINDS = _words("message abend code member הודעה ההודעה")
_ELLIPSIS_WORDS = _POINTERS | _ASKING | _NAME_KINDS | _words("the then so ok okay as well אז")
# A question about the name alone is complete ("what is RACF?", "מה זה RACF?").
_LOOKUP_WORDS = _words(
    "what is are does do a an mean means explain describe define "
    "מה זה מהו מהי המשמעות משמעות של הסבר תסביר לי אומר"
)


@dataclass(frozen=True)
class _Words:
    """A message's words in order, case-folded; which of them are names (an identifier or a
    name-shaped word), and which end a clause by their punctuation."""

    words: tuple[str, ...]
    names: frozenset[int]
    breaks: frozenset[int]

    @property
    def plain(self) -> list[str]:
        return [w for i, w in enumerate(self.words) if i not in self.names]


def _forms(word: str) -> set[str]:
    """A Hebrew word bare and without each attached prefix; a Latin one without its plural s."""
    if word[0].isascii():
        return {word, word.removesuffix("s")}
    return {word} | {word[len(p):] for p in DEFAULT_PREFIXES
                     if word.startswith(p) and len(word) - len(p) >= MIN_BASE_LETTERS}


def _read(text: str) -> _Words:
    words: list[str] = []
    names: set[int] = set()
    breaks: set[int] = set()
    for match in _WORD_RE.finditer(text):
        raw = match.group()
        # "what's", "doesn't": the word before the apostrophe.
        word = re.split("['’]", raw)[0].casefold() if raw[0].isascii() else raw.casefold()
        if not any(ch.isalpha() for ch in word):
            continue  # a bare number names nothing
        if word not in _FUNCTION_WORDS and (_is_entity_token(raw) or names_subject(raw)):
            names.add(len(words))
        if _BREAK_RE.match(text, match.end()):
            breaks.add(len(words))
        words.append(word)
    return _Words(tuple(words), frozenset(names), frozenset(breaks))


def name_words(text: str) -> frozenset[str]:
    """The name-shaped words of a text, case-folded; a function word or bare number is none."""
    read = _read(text)
    return frozenset(read.words[i] for i in read.names)


def all_words(text: str) -> frozenset[str]:
    """Every word of a text that holds a letter, case-folded as `name_words` folds."""
    return frozenset(_read(text).words)


def _content(read: _Words) -> set[str]:
    """The plain words that carry a subject."""
    return {w for w in read.plain
            if not _forms(w) & (_FUNCTION_WORDS | _DEPENDENT_WORDS) and len(w) > 1}


def subject_words(text: str, beside: frozenset[str] = frozenset()) -> frozenset[str]:
    """The words of a text that say what it is about: its names, and its plain words that are
    neither function words, nor general request words, nor listed in `beside`."""
    read = _read(text)
    return frozenset(w for w in _content(read) | {read.words[i] for i in read.names}
                     if not _forms(w) & beside)


def _empty_it(read: _Words, at: int) -> bool:
    return at + 1 < len(read.words) and read.words[at + 1] in _AFTER_EMPTY_IT


def _relative(read: _Words, at: int, content: set[str]) -> bool:
    """Whether the word is a "that" straight after its noun ("the display that follows it")."""
    return read.words[at] == "that" and at > 0 and (
        at - 1 in read.names or read.words[at - 1] in content)


def _points_back(read: _Words) -> bool:
    """Whether a word points at something said before this message: not a pronoun that an earlier
    clause explains ("which statement starts the log, and how is it coded"), nor a relative "that"
    straight after its noun."""
    if _CHAT_WORDS & set(read.words):
        return True
    content = _content(read)
    subject = clause = False  # a subject word seen; a clause begun after one
    for i, word in enumerate(read.words):
        if i in read.names or word in content:
            subject = True
        elif word in _BACK_REFERENCES and not (
            clause or _relative(read, i, content) or (word == "it" and _empty_it(read, i))
        ):
            return True
        if subject and (i in read.breaks or word in _CLAUSE_WORDS):
            clause = True
    return False


def carries_subject(text: str) -> bool:
    """Whether a message says what it is about: it names something, or holds a content word (two
    when it also points back, as "how do I activate it" does)."""
    read = _read(text)
    return bool(read.names) or len(_content(read)) >= (2 if _points_back(read) else 1)


def _leaves_subject_out(read: _Words) -> bool:
    """Only pointing words around a name: "and what about IEA501I?", "in JES3?"; not "and what
    message is IEA501I?" nor "the abend code in IEA995I?", which say what they ask."""
    if not read.names or not set(read.plain) <= _ELLIPSIS_WORDS:
        return False
    if any(w in _ASKING and not set(read.words[i + 1:i + 2]) & _ABOUT
           for i, w in enumerate(read.words)):
        return False
    before = list(read.words[: min(read.names)])
    while before and before[-1] in _NAME_KINDS:
        before.pop()
    return bool(_POINTERS & set(before)) and not _NAME_KINDS & set(before)


def asks_about_an_earlier_topic(text: str) -> bool:
    """Whether a message naming an identifier leaves its subject to an earlier one: it holds only
    pointing words beside the name. A question or verb of its own is enough to leave it alone, a
    pronoun in it included: "what does it mean when I get IEA500I?" points at nothing earlier."""
    return _leaves_subject_out(_read(text))


def _subject_forms(read: _Words) -> set[str]:
    subjects = _content(read) | {read.words[i] for i in read.names}
    return {form for word in subjects for form in _forms(word)}


def opens_another_topic(text: str, earlier: str) -> bool:
    """Whether a message naming no identifier is a complete question sharing no word with
    `earlier`, so that searching `earlier` again would only bring the old topic back."""
    read = _read(text)
    lookup = bool(read.names) and set(read.plain) <= _LOOKUP_WORDS
    if not lookup:
        needed = COMPLETE_WITH_NAME if read.names else COMPLETE_WITHOUT_NAME
        if _points_back(read) or _leaves_subject_out(read) or len(_content(read)) < needed:
            return False
    return not _subject_forms(read) & _subject_forms(_read(earlier))
