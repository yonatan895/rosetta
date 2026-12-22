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
# Shaped like an identifier of any vendor's message family, recognised or not.
_ID_SHAPE_RE = re.compile(r"\$?[A-Z]{3,8}\d{2,5}[A-Z]{0,2}(?!\w)")
# A line directly above an opening label that explains a part of the running entry, not a new one:
# a return or reason code's value. A completion code has three digits itself, so in a code entry
# the value has one, two or eight, or the label is the head of the reason codes' table.
_PART_LINE_RE = {
    "message": re.compile(r"[0-9A-F]{1,3}$"),
    "code": re.compile(r"(?:[0-9A-F]{1,2}|[0-9A-F]{8}|(?:(?:Reason|Return) [Cc]|C)ode)$"),
}
# An identifier at the start of a line because the sentence wrapped there.
_BEFORE_MENTION_RE = re.compile(
    r"(?:[,(/]|\b(?:message|(?:see|or|and|the|of|by|with|following) messages"
    r"|see|or|and|with|by|the|for|of|to|in|a|an|is|from|as|either|both|when|if|than))$",
    re.IGNORECASE,
)
# Nor does the title of another entry in a list of related reading: "ABC123I (Messages and Codes)".
_AFTER_MENTION_RE = re.compile(r"\s*[,.;:)\]/'\"]|\s*\([^()]*\)$|\s+(?:is|was|are|were|and|or|has|have|will|for|in|to|with|indicates?|messages?)\b")
# How many text lines after an entry's first line its label may follow (a multi-line message text).
_LABEL_WINDOW = 20


class Entry(NamedTuple):
    kind: str  # "message" or "code"
    name: str  # as stored: a message id, or a completion code in its canonical form


class SectionText(NamedTuple):
    paras: Sequence[tuple[int, str]]  # (page index, paragraph), in reading order
    # The stored form of a code line that opens an entry here; None where code lines open none.
    code: Callable[[str], str] | None


class _Event(NamedTuple):
    line: int  # index into the document's text lines
    section: int
    kind: str  # gap | title | head | shape | open | field | code | family
    value: str = ""
    entry: Entry | None = None
    mention: bool = False


def nonblank(text: str) -> int:
    """How many characters of `text` are not blanks. Offsets here count these alone: the blocks
    of a section join, strip and re-break its lines but keep every other character in order."""
    return len("".join(text.split()))


def _key(text: str) -> str:
    return " ".join(text.split()).casefold()


def title_lines(keys: Sequence[str], title: str, start: int = 0) -> tuple[int, int] | None:
    """The first lines at or after `start` that print `title`, as (first, end): one line that is
    the title or opens with it, or consecutive lines a long title wraps over. Whole words;
    `keys` are the page's lines, blanks collapsed and case folded."""
    want = _key(title)
    if not want:
        return None
    for first in range(start, len(keys)):
        rest, at = want, first
        while at < len(keys) and (have := keys[at]):
            if have == rest or have.startswith(rest + " "):
                return first, at + 1
            if not rest.startswith(have + " "):
                break
            rest, at = rest[len(have) + 1:], at + 1
    return None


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
    lead_heading: re.Pattern[str] | None = None,
) -> RunningEntries:
    """`titles` maps a page index to the outline titles that start on it, each with the one
    message id it names or None. `lead_heading` (a document without an outline) recognises a page
    whose first line is a heading."""
    bases, lines, events = _read_lines(page_texts, sections, titles, lead_heading)
    return RunningEntries(bases, *_play(lines, events))


def _read_lines(
    page_texts: Sequence[str],
    sections: Sequence[SectionText],
    titles: Mapping[int, Sequence[tuple[str, str | None]]],
    lead_heading: re.Pattern[str] | None,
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
    for section, (paras, code) in enumerate(sections):
        bases.append(offset)
        for page, para in paras:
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
                    if unplaced or not complete or left_out or (
                        lead_heading is not None and lead_heading.match(line)
                    ):
                        events.append(_Event(number, section, "gap"))
                    page_now, on_page = page, 0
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
                    events.append(_Event(number, section, "open", value="labelled" if labelled else " ".join(above)))
                elif field := _FIELD_RE.match(line):
                    events.append(_Event(number, section, "field", value=field.group(1).casefold()))
                elif head := MSG_RE.match(line, line.startswith("$")):  # "$HASP395" is stored without the "$"
                    mention = bool(_AFTER_MENTION_RE.match(line, head.end()) or _BEFORE_MENTION_RE.search(previous))
                    events.append(_Event(number, section, "head", entry=Entry("message", head.group(1)), mention=mention))
                elif CODE_LINE_RE.match(line):
                    events.append(_Event(number, section, "code", entry=Entry("code", code(line)) if code else None))
                elif family := _FAMILY_LINE_RE.match(line):
                    events.append(_Event(number, section, "family", entry=Entry("family", code(family.group(1))) if code else None))
                elif _ID_SHAPE_RE.match(line):
                    events.append(_Event(number, section, "shape"))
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
    opened = False
    fields: set[str] = set()

    def change(line: int, entry: Entry | None) -> None:
        nonlocal now, opened, family
        place = offsets[line]
        while starts and starts[-1] >= place:
            starts.pop()
            entries.pop()
        starts.append(place)
        entries.append(entry)
        now, opened, family = entry, False, ""
        fields.clear()

    for n, event in enumerate(events):
        if event.kind in ("gap", "title"):
            if event.entry is None or event.entry != now:
                change(event.line, event.entry)
        elif event.kind == "head":
            if event.entry == now:
                continue
            after = labels[n]
            if n in opening:
                alone = len(listed[event.section]) < 2 or event.section not in advised
                change(event.line, None if event.mention or alone else event.entry)
            elif now is not None and not (
                now.kind == "code"
                or event.mention
                or (after is not None and after.kind == "field" and opened and after.value not in fields)
            ):
                change(event.line, None)
        elif event.kind == "open":
            if now is not None and opened and not (
                event.value == "labelled" or now.kind in event.value.split()
            ):
                # A second opening label with no recognised first line above it: another entry
                # began, at the last line shaped like an identifier or somewhere after the last
                # line known to be this entry's.
                line = max(event.line - _LABEL_WINDOW, 0)
                for back in range(n - 1, -1, -1):
                    earlier = events[back]
                    if earlier.line < line:
                        break
                    if earlier.kind == "shape":
                        line = earlier.line
                        break
                    if earlier.kind != "head":
                        line = earlier.line + 1
                        break
                change(line, None)
            opened = True
        elif event.kind == "field":
            fields.add(event.value)
            if family and now is not None:
                change(event.line, None)  # the family's own text again, not its last member's
        elif event.kind in ("code", "family") and (now is None or now.kind == "code"):
            if event.value == "labelled":
                member_of = event.entry.name if event.kind == "family" and event.entry else ""
                change(event.line, event.entry if event.kind == "code" else None)
                opened, family = True, member_of
            elif family and event.kind == "code" and event.entry and event.entry.name.startswith(family):
                member_of = family
                change(event.line, event.entry)
                opened, family = True, member_of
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

