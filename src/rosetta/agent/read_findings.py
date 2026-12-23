# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What an answer concluded from a live read, for the summary of a long chat
(docs/agent.md#chat-auto-compact; ADR-0017, proposed amendment of 2026-12-23).

An answer that used a z/OS, Splunk or GitLab read opens with the agent's own list of its reads.
Its text after that list goes to the summary call under the names and times of those reads
(`shown`), less what looks copied from the read (`own_words`). The reads themselves are no longer
there to compare with, so this is a rule about the shape of a line and no proof: its purpose is
size, age and instructions hidden in a read, since the person and the model hold the whole answer
already. Text of a read passes when the answer repeats it as sentences without a fence, as a short
run of other lines (`FEW`), or as an inline quotation of at most 120 characters.

`bound` is the other end: each line under the summary's Findings heading ends with the read it came
from and its time, whatever the model wrote there."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from rosetta.agent import state_of_play
from rosetta.agent.earlier_reads import MAX_LEDGER_LINES, MAX_LINE_CHARS, SCAN_CHARS
from rosetta.agent.live_state import ZOS_HISTORY_NOTICE
from rosetta.agent.prompt_frames import observation_markers
from rosetta.agent.user_message import pasted_identifiers

# --- Texts: PROPOSED, PENDING THE MAINTAINER --------------------------------------------------------

# Opens the text of such an answer in the summary call; one line per read follows, as a finding names it.
SHOWN_HEAD: Final = "What this answer concluded from live reads of site systems, as read then. The reads:"
ONLY_PART: Final = " only a part of it was used"
COPIED_ONE: Final = "(1 line of copied text left out{codes})"
COPIED_MANY: Final = "({count} lines of copied text left out{codes})"
CODES: Final = "; codes in it: {codes}"
QUOTATION: Final = "(quotation of {count} characters left out)"
# How a finding names its read, and what code writes when the model's line does not say which it was.
NAMED: Final = "{source} {target}, {when}"
WHEN: Final = "acquired_at {at}"
UNSTATED: Final = "at an unstated time"
ONE_OF: Final = "one of {count} live reads, {when}"
FINDINGS: Final = "Findings"
HEADINGS: Final = ("Goal", "Facts", "Answers", FINDINGS, "Decisions", "Corrections", "Open")

# --- Bounds ---------------------------------------------------------------------------------------

# Lines that are no sentence stay while they are few: lines and characters in a row. "short": they
# look copied, or stand in a quotation; "listed": the names and values of a list the answer made.
FEW: Final = MappingProxyType({"short": (3, 300), "listed": (10, 600)})
INLINE_CHARS: Final = 120
MAX_CODES: Final = 8
CODE_LINES: Final = 200  # of one copied run, read for its codes

_SPACE: Final = " \t\r\n"
_NUMBERED: Final = re.compile(r"[1-9][0-9]?\. ", re.ASCII)
_READ: Final = re.compile(r"\[(?P<source>[^\]\s]{1,20}) observation\] (?P<target>.+?): ")
_AT: Final = re.compile(rf", acquired_at (?P<at>{state_of_play._TIME})")
_PART: Final = re.compile(r"outcome: truncated")
# List, quotation and heading marks before a line's own text.
_LEAD: Final = re.compile(r"\s*(?P<quote>(?:>\s?)*)\s*(?P<mark>[-*+•]\s+|[0-9]{1,3}[.)]\s+|#{1,6}\s+)?")
_STAMP: Final = re.compile(
    r"\W{0,3}(?:[0-9]{2,4}[-./][0-9]{2,3}(?:[-./][0-9]{2,4})?[T ]\s{0,3})?[0-9]{1,2}[:.][0-9]{2}[:.][0-9]{2}"
    r"|[A-Z]{1,2}\s{1,4}[0-9]{7}\s", re.ASCII)
_TABLE_RULE: Final = re.compile(r"[\s|:-]*\|[\s|:-]*")
_GAP: Final = re.compile(r"(?<=\S) {3,}(?=\S)")
_EDGES: Final = "\"'’“”()[]{}<>.,;:!?*_`"
_INLINE: Final = re.compile(
    rf"`[^`]{{{INLINE_CHARS + 1},}}`|\"[^\"]{{{INLINE_CHARS + 1},}}\"|“[^”]{{{INLINE_CHARS + 1},}}”")
_HEADING: Final = re.compile(rf"[\s#*_]*(?P<name>{'|'.join(HEADINGS)})[\s*_]*(?::[*_]*(?P<rest>.*)|\Z)")
_WHEN: Final = rf"(?:acquired_at {state_of_play._TIME}|{UNSTATED})"
_SOURCES: Final = "|".join(re.escape(match["source"]) for marker in observation_markers()
                          if (match := _READ.match(f"{marker} -: ")) is not None)
_MENTION: Final = re.compile(rf"(?:(?<=\()|(?<=; ))(?P<source>{_SOURCES}) (?P<target>[^;\n]{{1,1600}}?), (?P<when>{_WHEN})")
_SOME: Final = re.compile(
    rf"\((?:(?:{_SOURCES}) [^\n]{{1,1600}}?, )?one of [0-9]+ live reads, {_WHEN}(?: until {state_of_play._TIME})?\)")
_NOTHING: Final = frozenset({"", "none", "nothing", "n/a"})


@dataclass(frozen=True, slots=True)
class Reading:
    """One read whose text an answer used, as its ledger line names it."""

    source: str
    target: str
    when: str
    part: bool = False

    def named(self) -> str:
        return NAMED.format(source=self.source, target=self.target, when=self.when)


# --- An answer that used a read -------------------------------------------------------------------


def opening(content: str) -> tuple[list[str], str]:
    """The lines of an answer's opening notice or ledger that name a read whose text was used, and
    the answer after that paragraph."""
    first, _, rest = content.strip(_SPACE).partition("\n\n")
    if first == ZOS_HISTORY_NOTICE:
        first, _, rest = rest.partition("\n\n")
    lines = (_NUMBERED.sub("", line, count=1) for line in first[:SCAN_CHARS].split("\n")[:MAX_LEDGER_LINES + 1])
    markers = observation_markers()
    return [line for line in lines if line.startswith(markers) and len(line) <= MAX_LINE_CHARS], rest


def reading(line: str) -> Reading | None:
    """The read a ledger line states, by its source's marker."""
    match = _READ.match(line)
    if match is None:
        return None
    at = _AT.search(line, match.end() - 2)
    return Reading(match["source"], match["target"], WHEN.format(at=at["at"]) if at else UNSTATED,
                   _PART.search(line, match.end() - 2) is not None)


def shown(content: str, clean: Callable[[str], str]) -> tuple[str, tuple[Reading, ...]] | None:
    """An answer that used live reads, as the summary call may see it, and those reads; None when it
    names none where the agent does, or holds a marker anywhere else. `clean` takes the credentials
    out of its text."""
    lines, rest = opening(content)
    reads = [read for line in lines if (read := reading(line)) is not None]
    markers = observation_markers()
    if not reads or len(reads) != len(lines) or sum(content.count(marker) for marker in markers) != len(lines) + (
            1 if content.strip(_SPACE).startswith(ZOS_HISTORY_NOTICE) else 0):
        return None
    head = [SHOWN_HEAD, *(f"- ({read.named()}){ONLY_PART if read.part else ''}" for read in reads)]
    body = own_words(clean(rest))
    return "\n".join(head) + (f"\n\n{body}" if body else ""), tuple(reads)


def own_words(text: str) -> str:
    """The text without its citations list, and with each copied run replaced by a count of its lines."""
    kinds = _classified(text.split("\n"))
    out: list[str] = []
    at = 0
    while at < len(kinds):
        kind, line = kinds[at]
        if kind in ("own", "blank"):
            out.append(_INLINE.sub(lambda m: QUOTATION.format(count=len(m[0]) - 2), line) if kind == "own" else line)
            at += 1
            continue
        end = last = at  # a run of one kind, blank lines inside it included
        while end < len(kinds) and kinds[end][0] in (kind, "blank"):
            last = end if kinds[end][0] == kind else last
            end += 1
        run = [text for found, text in kinds[at:last + 1] if found == kind and text.strip()]
        most, chars = FEW.get(kind, (0, 0))
        if len(run) <= most and sum(map(len, run)) <= chars:
            out.extend(text for _, text in kinds[at:last + 1])
        elif run:
            out.append(_left_out(run))
        at = last + 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _left_out(run: Sequence[str]) -> str:
    named = dict.fromkeys(f"S{i.value}" if i.family == "system_code" and len(i.value) == 3 else i.value
                          for i in pasted_identifiers("\n".join(run[:CODE_LINES]))
                          if i.family in ("message_id", "system_code") and i.value != "U0000")
    codes = CODES.format(codes=", ".join(list(named)[:MAX_CODES])) if named else ""
    return COPIED_ONE.format(codes=codes) if len(run) == 1 else COPIED_MANY.format(count=len(run), codes=codes)


def _classified(lines: Sequence[str]) -> list[tuple[str, str]]:
    """Each line as "own" (the answer's words), "short" or "listed" (stays while the run is short,
    `FEW`), "copied" or "blank". A fenced block is copied to its closing line, or to the end."""
    kinds: list[tuple[str, str]] = []
    opened: tuple[str, int] | None = None
    cites = False
    for line in lines:
        fence = state_of_play._fence(line.lstrip(" \t>"))
        if opened is not None:
            if fence is not None and fence[0] == opened[0] and fence[1] >= opened[1] and not fence[2].strip():
                opened = None
                kinds.append(("copied", ""))
            else:
                kinds.append(("copied", line))
        elif fence is not None:
            opened = (fence[0], fence[1])
            kinds.append(("copied", ""))
        elif line == state_of_play._CITATIONS_OPEN:
            cites = True
        elif not (cites and line.startswith("- ")) and not (line.strip() and _TABLE_RULE.fullmatch(line)):
            cites = False
            kinds.append((_kind(line), line))
    return kinds


def _kind(line: str) -> str:
    if not line.strip():
        return "blank"
    lead = _LEAD.match(line)
    text = line[lead.end():] if lead else line
    quoted, marked = bool(lead and lead["quote"]), bool(lead and lead["mark"])
    bold = text.startswith(("**", "__"))
    text = text.replace("**", "").replace("__", "").strip()
    words = text.split()
    lower = sum(map(_is_word, words))
    sentence = _is_sentence(words)
    if text.startswith("|") or text.count("|") >= 2:
        return "own" if _is_sentence(text.replace("|", " ").split()) else "copied"  # a row in words
    if text.startswith(("//*", "/*", "*/")):
        return "copied"
    if text.startswith("//") and not (sentence and lower >= 4):
        return "short" if marked else "copied"
    if _STAMP.match(text) is not None or len(_GAP.findall(text)) >= 2:
        return "short" if marked or quoted else "copied"
    if quoted:
        return "short"
    if sentence:
        return "own"
    if lower and (line.lstrip().startswith("#") or bold or (text.endswith(":") and not text[0].islower())):
        return "own"  # a heading or a label
    if marked or bold:
        return "listed"
    return "short" if lower or len(words) <= 1 else "copied"


def _is_sentence(words: Sequence[str]) -> bool:
    lower = sum(map(_is_word, words))
    return lower >= 3 and lower >= 0.4 * len(words)


def _is_word(token: str) -> bool:
    """A word of a sentence: letters only, not all capitals (a script without case has none)."""
    word = token.strip(_EDGES)
    return len(word) > 1 and all(ch.isalpha() or ch in "'’-" for ch in word) and not word.isupper()


# --- The findings of a summary --------------------------------------------------------------------


def mentioned(text: str) -> list[Reading]:
    """The reads that the findings of an earlier summary name."""
    return [Reading(m["source"], m["target"], m["when"]) for m in _MENTION.finditer(text)]


def has_findings(text: str) -> bool:
    return _MENTION.search(text) is not None or _SOME.search(text) is not None


def bound(text: str, known: Iterable[Reading], most_chars: int, previous: str = "") -> str:
    """The summary with a read and its time at the end of every finding. A line that names a known
    read with its time stays; a read this chat does not have is taken out of it; a line that then
    names none gets the one it can only mean, else how many it can be and from when to when. Over
    `most_chars` the oldest findings go, which stand first, and never another part."""
    reads = list({(read.source, read.target, read.when): read for read in known}.values())
    if not reads:
        return text
    lines = text.split("\n")
    inside = False
    items: list[list[int]] = []  # the lines of each finding
    for index, line in enumerate(lines):
        heading = _HEADING.match(line)
        if heading is not None:
            inside = heading["name"] == FINDINGS
            if inside and (heading["rest"] or "").strip():
                items.append([index])
        elif inside and line.strip():
            if items and line[0].isspace() and items[-1][-1] == index - 1 and line.lstrip()[0] not in "-*•":
                items[-1].append(index)  # an indented line goes on with the one before it
            else:
                items.append([index])
    size = len(text)
    dropped: set[int] = set()
    for item in items:
        before = sum(len(lines[i]) for i in item)
        _bind(lines, item, reads, previous)
        size += sum(len(lines[i]) for i in item) - before
    for item in items:
        if size <= most_chars:
            break
        size -= sum(len(lines[i]) + 1 for i in item)
        dropped.update(item)
    return "\n".join(line for i, line in enumerate(lines) if i not in dropped)


def _bind(lines: list[str], item: Sequence[int], reads: Sequence[Reading], previous: str) -> None:
    joined = "\n".join(lines[i] for i in item)
    if joined.strip(" -*•.").lower() in _NOTHING:
        return
    names = {read.named() for read in reads}
    keep = [m[0] for m in _SOME.finditer(joined) if m[0] in previous]
    for some in _SOME.findall(joined):
        if some not in keep:
            joined = joined.replace(some, "")
    for group in _groups(joined):
        found = [m[0] for m in _MENTION.finditer(group)]
        true = [name for name in found if name in names]
        if found and len(true) < len(found):
            joined = joined.replace(group, f"({'; '.join(true)})" if true else "")
    if not keep and not any(read.target in joined and read.when in joined for read in reads):
        joined = f"{joined.rstrip()} ({_whichever(joined, reads)})"
    # An item keeps its number of lines, so the places of the others stand.
    parts = joined.split("\n")
    for place, i in enumerate(item):
        lines[i] = parts[place].rstrip()


def _groups(text: str) -> list[str]:
    """The round brackets that open with a read's name; the name may hold brackets itself."""
    groups = []
    for match in _MENTION.finditer(text):
        start = end = match.start() - 1
        depth = 0
        while text[start] == "(" and end < len(text):
            depth += (text[end] == "(") - (text[end] == ")")
            end += 1
            if not depth:
                groups.append(text[start:end])
                break
    return groups


def _whichever(text: str, reads: Sequence[Reading]) -> str:
    """What code can say of a finding that names no read with its time."""
    of_target = [read for read in reads if read.target in text]
    could = of_target or list(reads)
    if len(could) == 1:
        return could[0].named()
    times = sorted(read.when for read in could if read.when != UNSTATED)
    when = UNSTATED if not times else times[0] if times[0] == times[-1] else (
        f"{times[0]} until {times[-1].removeprefix(WHEN.format(at=''))}")
    some = ONE_OF.format(count=len(could), when=when)
    return f"{of_target[0].source} {of_target[0].target}, {some}" if len({r.target for r in of_target}) == 1 else some
