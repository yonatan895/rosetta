"""Which message or completion-code entry each part of a document's text belongs to: an
extraction-rules module (`rules_version._RULE_MODULES`).

A manual prints an entry's identifier once, on its first line; the parts that say what to do come
later, often past a chunk boundary or a page break. `make_chunks` stores on such a chunk the
identifier of the entry its text continues, so that the identifier filter finds it. The rule errs
to nothing: an identifier is given only while the text is certainly the entry's, and where that
is not certain (a heading that cannot be placed, an entry whose first line is not recognised, a
line that may open another entry) no entry runs. docs/ingest.md section 4 owns the contract."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from typing import NamedTuple

from rosetta.regexes import MSG_RE

# A line that is exactly a completion code. A user completion code keeps its U prefix on its own
# line (U4038); system and wait-state entries are both bare 3-hex.
CODE_LINE_RE = re.compile(r"^(?:[0-9A-F]{3}|U\d{4})$")
# The line heading a family of system codes ("0Cx"), whose members follow without a label.
_FAMILY_LINE_RE = re.compile(r"^([0-9A-F]{2})x$")
# The label that opens an entry's text. A document uses one of the two (the one it uses more
# often opens its entries, the other is an ordinary word there); the colon keeps table headings out.
_OPENERS = (re.compile(r"(?:Explanation|EXPLANATION)\s*:"), re.compile(r"(?:Reason|REASON)\s*:"))
# The labels of an entry's later parts.
_FIELD_RE = re.compile(
    r"((?:[A-Z][A-Za-z/]*(?: [A-Za-z/]+){0,2} )?(?:[Aa]ction|[Rr]esponse|Response|ACTION|RESPONSE)"
    r"|Action|Problem [Dd]etermination|Source|(?:Detecting )?[Mm]odules?|Destinations?"
    r"|Routing [Cc]odes?|Descriptor [Cc]odes?)\s*:"
)
# A label that opens the entries of other books, and any label in Hebrew: another entry's text.
_OTHER_OPENER_RE = re.compile(r"(?:Meaning|Cause|Description|Symptoms?)\s*:|[א-ת][^:.]{0,40}:(?:\s|$)")
# Shaped like an identifier of any vendor's message family, recognised or not ("ABCDE125I",
# "ABC-0125", "0125E"), behind a console's mark or one word ("Message ABC125I").
_ID_SHAPE = r"(?:[A-Z]{3,8}-?\d{2,6}[A-Z]{0,2}|\d{3,6}[A-Z])(?![\w-])"
_ID_SHAPE_RE = re.compile(rf"(?:[*+|>#-]+\s*)?\$?{_ID_SHAPE}")
_WORD_ID_RE = re.compile(rf"(?:[*+|>#-]+\s*)?[^\W\d_]+\s+\$?{_ID_SHAPE}")
# Any label, in any language: what a line of an unknown entry's first part ends its name with.
_ANY_LABEL_RE = re.compile(r"[^\W\d_][^:.]{0,40}:(?:\s|$)")
# A completion code as a reader writes it ("S0C5"), beside CODE_LINE_RE's bare form.
_CODE_SHAPE_RE = re.compile(r"(?:S[0-9A-F]{3}|U\d{4})(?!\w)")
# A line directly above an opening label that explains a part of the running entry, not a new one:
# a return or reason code's value. A completion code has three digits itself, so in a code entry
# the value has one, two or eight, or the label is the head of the reason codes' table.
_PART_LINE_RE = {
    "message": re.compile(r"[0-9A-F]{1,3}$"),
    "code": re.compile(r"(?:[0-9A-F]{1,2}|[0-9A-F]{8}|(?:(?:Reason|Return) [Cc]|C)ode)$"),
}
# Such a line of four digits or more is the first line of a numbered entry, never a message's text.
_NUMBER_LINE_RE = re.compile(r"[0-9A-F]{4,8}$")
# The label over the identifiers an entry refers to, one a line.
_RELATED_RE = re.compile(r"Related \w+:$")
# An identifier at the start of a line because the sentence wrapped there.
_BEFORE_MENTION_RE = re.compile(
    r"(?:[,(/]|\b(?:message|(?:see|or|and|the|of|by|with|following) messages"
    r"|see|or|and|with|by|the|for|of|to|in|a|an|is|from|as|either|both|when|if|than))$",
    re.IGNORECASE,
)
# Nor does the title of another entry in a list of related reading: "ABC123I (Messages and Codes)".
_AFTER_MENTION_RE = re.compile(
    r"\s*[,.;:)\]/'\"]|\s*\([^()]*\)$"
    r"|\s+(?:is|was|are|were|and|or|has|have|will|for|in|to|with|when|if|that|which|may|can|by|on|as|indicates?|messages?)\b"
)
# A line alone between blank ones that reads as a heading: a few words and no full stop.
_SUBJECT_RE = re.compile(r"[*#_ ]*[^\W\d_][^.:;,|]{2,80}[^\W_][*_ ]*")
# A line shorter than this after a finished sentence may be a heading; a paragraph's is longer.
_HEADING_MAX = 60
# How many text lines after an entry's first line its label may follow (a multi-line message text).
_LABEL_WINDOW = 20


class Entry(NamedTuple):
    kind: str  # "message" or "code"
    name: str  # as stored: a message id, or a completion code in its canonical form


class SectionText(NamedTuple):
    paras: Sequence[tuple[int, str]]  # (page index, paragraph), in reading order
    # The stored form of a code line that opens an entry here; None where code lines open none.
    code: Callable[[str], str] | None
    lines_above: int = 0  # text lines above it on its first page, whether or not a section holds them


class _Event(NamedTuple):
    line: int  # index into the document's text lines
    section: int
    kind: str  # gap | title | subject | doubt | head | shape | open | field | code | family
    value: str = ""
    entry: Entry | None = None
    mention: bool = False


def _is_mention(line: str, end: int, previous: str) -> bool:
    """Whether the identifier that ends at `end` stands at the line's start because a sentence of the
    running text wrapped there."""
    return bool(_AFTER_MENTION_RE.match(line, end) or _BEFORE_MENTION_RE.search(previous))


def nonblank(text: str) -> int:
    """How many characters of `text` are not blanks. Offsets here count these alone: the blocks
    of a section join, strip and re-break its lines but keep every other character in order."""
    return len("".join(text.split()))


def _key(text: str) -> str:
    return " ".join(text.split()).casefold()


# A title wraps because its first line is full; shorter ones are the cells of a table heading.
_WRAP_MIN = 20


def title_lines(
    keys: Sequence[str], title: str, start: int = 0, alone: bool = False
) -> tuple[int, int] | None:
    """The first lines at or after `start` that print `title`, as (first, end): one line that is
    the title or (unless `alone`) opens with it, or, on a page with no line that does either, the
    one place where consecutive lines are the title and nothing more (a long title wraps; table
    headings may read alike). None with `alone` when a wrapped title stands above the whole one,
    which may be the page's foot, or when it is the page's last line: a foot may print it whole
    below a title wrapped over short lines. Whole words; `keys` are the page's lines, blanks
    collapsed and case folded."""
    want = _key(title)
    if not want:
        return None
    printed = [n for n, key in enumerate(keys) if key == want or key.startswith(want + " ")]
    if printed:
        found = next((n for n in printed if n >= start and (not alone or keys[n] == want)), None)
        if found is None or (alone and found == len(keys) - 1) or (alone and any(_wrapped(keys, want, n) for n in range(start, found))):
            return None
        return found, found + 1
    wrapped = [span for first in range(len(keys)) if (span := _wrapped(keys, want, first))]
    return wrapped[0] if len(wrapped) == 1 and wrapped[0][0] >= start else None


def _wrapped(keys: Sequence[str], want: str, first: int) -> tuple[int, int] | None:
    """The lines from `first` on that together are exactly the title `want`, as (first, end)."""
    rest, at = want, first
    while at < len(keys) and rest.startswith(keys[at] + " ") and (at > first or len(keys[at]) >= _WRAP_MIN):
        rest, at = rest[len(keys[at]) + 1:], at + 1
    return (first, at + 1) if at > first and at < len(keys) and keys[at] == rest else None


def _placed_titles(
    page_text: str, titles: Sequence[tuple[str, str | None]]
) -> tuple[dict[int, str | None], bool]:
    """The page's title lines, each with the message id its title names (or None), and whether
    every title was found. Outline order first; a title out of order counts where it stands."""
    if not titles:
        return {}, True
    keys = [_key(line) for line in page_text.splitlines() if line.strip()]
    placed: dict[int, str | None] = {}
    start, complete = 0, True
    for title, name in titles:
        found = title_lines(keys, title, start) or title_lines(keys, title)
        if found is None:
            complete = False
            continue
        start = found[1]
        placed.update({line: name for line in range(*found)})
    return placed, complete


class RunningEntries:
    """The entry running at any place of a document's sections."""

    def __init__(self, bases: list[int], starts: list[int], entries: list[Entry | None]) -> None:
        self._bases, self._starts, self._entries = bases, starts, entries

    def at(self, section: int, offset: int) -> Entry | None:
        """The entry the text at `offset` non-blank characters into the section belongs to."""
        found = bisect_right(self._starts, self._bases[section] + offset) - 1
        return self._entries[found] if found >= 0 else None


def running_entries(
    page_texts: Sequence[str],
    sections: Sequence[SectionText],
    titles: Mapping[int, Sequence[tuple[str, str | None]]],
) -> RunningEntries:
    """`titles` maps a page index to the outline titles that start on it, each with the one
    message id it names or None."""
    bases, lines, events = _read_lines(page_texts, sections, titles)
    return RunningEntries(bases, *_play(lines, events))


def _read_lines(
    page_texts: Sequence[str],
    sections: Sequence[SectionText],
    titles: Mapping[int, Sequence[tuple[str, str | None]]],
) -> tuple[list[int], list[int], list[_Event]]:
    """Each section's offset, each text line's offset, and what the lines say about entries."""
    opens = [0, 0]
    for text in page_texts:
        for n, opener in enumerate(_OPENERS):
            opens[n] += len(opener.findall(text))
    opener = _OPENERS[0] if opens[0] >= opens[1] else _OPENERS[1]
    bases: list[int] = []
    offsets: list[int] = []
    events: list[_Event] = []
    offset, page_now, on_page = 0, -1, 0
    placed: dict[int, str | None] = {}
    complete = True
    previous = ""
    related = False  # the line before is of a list of identifiers the entry refers to
    worded = False  # the line before holds an identifier behind one word
    for section, (paras, code, lines_above) in enumerate(sections):
        bases.append(offset)
        first = len(offsets)
        for page, para in paras:
            alone = "\n" not in para  # one line between blank ones, as a heading is written
            for raw in para.splitlines():
                line = raw.strip()
                if not line:
                    continue
                number = len(offsets)
                offsets.append(offset)
                offset += nonblank(line)
                if page != page_now:
                    unplaced = not complete
                    placed, complete = _placed_titles(page_texts[page], titles.get(page, ()))
                    # A heading that starts somewhere on a page but cannot be placed may end the
                    # running entry anywhere from the page's top to its end.
                    left_out = any(page_texts[n].strip() or titles.get(n) for n in range(page_now + 1, page))
                    if unplaced or not complete or left_out:
                        events.append(_Event(number, section, "gap"))
                    page_now, on_page = page, 0
                if number == first:
                    on_page = lines_above
                if worded and _ANY_LABEL_RE.match(line):
                    events.append(_Event(number - 1, section, "shape"))
                worded = False
                if on_page not in placed and line[0].islower():
                    pass  # no rule below reads such a line
                elif on_page in placed:
                    name = placed[on_page]
                    if not (on_page - 1 in placed and placed[on_page - 1] == name):
                        events.append(_Event(number, section, "title", entry=Entry("message", name) if name else None))
                elif opener.match(line):
                    labelled = bool(events) and events[-1].line == number - 1 and events[-1].kind in ("code", "family")
                    if labelled:
                        events[-1] = events[-1]._replace(value="labelled")
                    above = [kind for kind, part in _PART_LINE_RE.items() if part.match(previous)]
                    if _NUMBER_LINE_RE.match(previous):
                        above.append("number")
                    events.append(_Event(number, section, "open", value="labelled" if labelled else " ".join(above)))
                elif field := _FIELD_RE.match(line):
                    events.append(_Event(number, section, "field", value=field.group(1).casefold()))
                elif head := MSG_RE.match(line, line.startswith("$")):  # "$HASP395" is stored without the "$"
                    listed = head.end() == len(line) and (related or bool(_RELATED_RE.match(previous)))
                    mention = listed or _is_mention(line, head.end(), previous)
                    events.append(_Event(number, section, "head", entry=Entry("message", head.group(1)), mention=mention))
                elif CODE_LINE_RE.match(line):
                    events.append(_Event(number, section, "code", entry=Entry("code", code(line)) if code else None))
                elif family := _FAMILY_LINE_RE.match(line):
                    events.append(_Event(number, section, "family", entry=Entry("family", code(family.group(1))) if code else None))
                elif shape := _ID_SHAPE_RE.match(line) or (code and _CODE_SHAPE_RE.match(line)):
                    events.append(_Event(number, section, "shape", mention=_is_mention(line, shape.end(), previous)))
                elif word := _WORD_ID_RE.match(line):
                    worded = not _is_mention(line, word.end(), previous)
                elif _OTHER_OPENER_RE.match(line) or (alone and _SUBJECT_RE.fullmatch(line)):
                    events.append(_Event(number, section, "subject"))
                elif previous.endswith(".") and len(line) < _HEADING_MAX and " " in line and _SUBJECT_RE.fullmatch(line):
                    events.append(_Event(number, section, "doubt"))
                related = events[-1].line == number and events[-1].mention if events else False
                previous = line
                on_page += 1
    return bases, offsets, events


def _play(offsets: list[int], events: list[_Event]) -> tuple[list[int], list[Entry | None]]:
    """The places where the running entry changes, and the entry that runs from each."""
    labels = {n: _next_label(events, n) for n, event in enumerate(events) if event.kind == "head"}
    opening = {n for n, label in labels.items() if label is not None and label.kind == "open" and label.value in ("", "code")}
    # One labelled message alone under its heading is an example or a citation as often as an
    # entry; a list of entries has at least two. Nor are the messages of a command's examples
    # entries, though each is explained: a list of entries also says what to do.
    advised: set[int] = set()
    explained = -1
    for event in events:
        if event.kind == "open":
            explained = event.section
        elif event.kind == "field":
            advised.add(explained)
        elif event.kind in ("gap", "title"):
            explained = -1
    listed: dict[int, set[Entry | None]] = {}
    for n in opening:
        listed.setdefault(events[n].section, set()).add(events[n].entry)
    starts: list[int] = []
    entries: list[Entry | None] = []
    now: Entry | None = None
    family = ""  # the family whose member `now` is, or that itself runs
    opened = titled = False
    known = 0  # the last line known to be `now`'s: its first line, then each of its labels
    doubt = 0  # the first line after that which may be a heading: only a label of `now` clears it
    fields: set[str] = set()

    def place(line: int, entry: Entry | None) -> None:
        while starts and starts[-1] >= offsets[line]:
            starts.pop()
            entries.pop()
        starts.append(offsets[line])
        entries.append(entry)

    def change(line: int, entry: Entry | None, closed: bool) -> None:
        """`entry` runs from `line`. Unless the line itself closes the entry before it (the next
        one's first line does), that one ended somewhere after its last label: nobody can say where."""
        nonlocal now, opened, family, known, titled, doubt
        sure = known + 1 if not closed else doubt or line
        if now is not None and sure < line:
            place(sure, None)
        place(line, entry)
        now, opened, family, known, titled, doubt = entry, False, "", line, False, 0
        fields.clear()

    for n, event in enumerate(events):
        if event.kind in ("gap", "title"):
            if event.entry is None or event.entry != now:
                change(event.line, event.entry, event.kind == "title" and (titled or event.entry is not None))
            titled = event.entry is not None
        elif event.kind in ("head", "code") and event.entry is not None and event.entry == now:
            continue  # its own identifier again, as a page's footer prints it
        elif n in opening:
            alone = len(listed[event.section]) < 2 or event.section not in advised
            change(event.line, None if event.mention or alone else event.entry, True)
        elif now is None and event.kind not in ("code", "family"):
            continue
        elif event.kind in ("head", "shape"):
            if not event.mention:
                change(event.line, None, True)
            else:
                doubt = doubt or event.line
        elif event.kind == "subject":
            change(event.line, None, False)
        elif event.kind == "doubt":
            doubt = doubt or event.line
        elif event.kind == "open":
            # A second opening label with no recognised first line above it: another entry began.
            if opened and now is not None and not (event.value == "labelled" or now.kind in event.value.split()):
                change(event.line, None, False)
            else:
                opened, known, doubt = True, event.line, 0
        elif event.kind == "field":
            if family:
                change(event.line, None, True)  # the family's own text again, not its last member's
            elif event.value in fields:
                change(event.line, None, False)  # nor does one entry give the same advice twice
            else:
                fields.add(event.value)
                known, doubt = event.line, 0
        elif now is None or now.kind == "code" or event.entry is not None:  # else a value in a message's text
            if event.value == "labelled":
                member_of = event.entry.name if event.kind == "family" and event.entry else ""
                change(event.line, event.entry if event.kind == "code" else None, True)
                opened, family = True, member_of
            elif family and event.kind == "code" and event.entry and event.entry.name.startswith(family):
                member_of = family
                change(event.line, event.entry, True)
                opened, family = True, member_of
            elif now is not None:
                change(event.line, None, True)
    if now is not None and known + 1 < len(offsets):
        place(known + 1, None)
    return starts, entries


def _next_label(events: list[_Event], n: int) -> _Event | None:
    """The first label after the identifier line `events[n]` within the window; None when another
    entry's first line, a heading or a line shaped like an identifier comes first."""
    head = events[n]
    for at in range(n + 1, len(events)):
        event = events[at]
        if event.line > head.line + _LABEL_WINDOW:
            return None
        if event.kind in ("open", "field"):
            return event
        if event.kind in ("gap", "title", "shape") or (event.kind == "head" and event.entry != head.entry):
            return None
        if event.kind in ("code", "family") and event.value:
            return None
    return None
