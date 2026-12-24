# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What an answer concluded from a live read, for the summary of a long chat
(docs/agent.md#chat-auto-compact; ADR-0017, amendment accepted 2026-12-24).

An answer that used a z/OS, Splunk or GitLab read opens with the agent's own list of its reads.
Its text after that list goes to the summary call under the names and times of those reads
(`shown`), less what looks copied from the read (`own_words`). The reads themselves are no longer
there to compare with, so this is a rule about the shape of lines and no proof: its purpose is
size, age and instructions hidden in a read, since the person and the model hold the whole answer
already. What it cannot recognise is listed in the contract.

A finding's read is what the model wrote beside it, and code does not work it out. When a summary is
written (`bound`), a read stands that these messages used, or that the summary before gave to the
same words; any other is replaced by UNKNOWN, and a finding without one gets UNKNOWN too, but for the
one case in which the model was given a single read. When a stored summary is read (`marked`),
nothing in it is changed or filled in."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Final

from rosetta.agent import state_of_play
from rosetta.agent.earlier_reads import MAX_LEDGER_LINES, MAX_LINE_CHARS, SCAN_CHARS
from rosetta.agent.live_state import ZOS_HISTORY_NOTICE, ledger_target
from rosetta.agent.prompt_frames import observation_markers
from rosetta.agent.user_message import pasted_identifiers

# --- Texts: approved 2026-12-24 --------------------------------------------------------

# Opens the text of such an answer in the summary call; one line per read follows, as a finding names it.
SHOWN_HEAD: Final = "This answer used live reads of site systems. What it concluded from them is as read then. The reads:"
ONLY_PART: Final = " only a part of it was used"
COPIED_ONE: Final = "(1 line of copied text left out{codes})"
COPIED_MANY: Final = "({count} lines of copied text left out{codes})"
CODES: Final = "; codes in it: {codes}"
QUOTATION: Final = "(quotation of {count} characters left out)"
# How a finding names its read, and what stands there when that is not certain.
NAMED: Final = "{source} {target}, {when}"
WHEN: Final = "acquired_at {at}"
UNSTATED: Final = "time not known"
UNKNOWN: Final = "a live read, which one and when is not known"
FINDINGS: Final = "Findings"
HEADINGS: Final = ("Goal", "Facts", "Answers", FINDINGS, "Decisions", "Corrections", "Open")

# --- Bounds ---------------------------------------------------------------------------------------

# Lines that look copied stay while they are at most this many, and characters, in a row.
FEW: Final = (2, 300)
LISTED_LINES: Final = 10  # points of the answer's own that are no sentence, in a row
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
_MONTH: Final = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_STAMP: Final = re.compile(
    r"\W{0,3}(?:[0-9]{2,4}[-./][0-9]{2,3}(?:[-./][0-9]{2,4})?[T ]\s{0,3})?[0-9]{1,2}[:.][0-9]{2}[:.][0-9]{2}"
    rf"|\W{{0,3}}(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s)?{_MONTH}\s{{1,2}}[0-9]{{1,2}}(?:,?\s[0-9]{{4}})?,?\s[0-9]{{2}}:[0-9]{{2}}"
    rf"|\W{{0,3}}[0-9]{{1,2}}[/ -]{_MONTH}[/ -][0-9]{{4}}[: ]|\[[0-9]{{8,13}}(?![0-9])"
    r"|[A-Z]{1,2}\s{1,4}[0-9]{7}\s", re.ASCII)
# Rows and lines a program writes: JSON, markup, key=value pairs, a level.
_ROW: Final = re.compile(
    r"[{}\[\]]+[,;]?\Z|\{\s*[\"'\w]|\[\s*[{\"'\[]|[\"'][^\"']{1,80}[\"']\s?:|</?[A-Za-z][^>]*>|<[?!]"
    r"|[\w.-]+=(?:\"[^\"]*\"|\S+)[ ,]+[\w.-]+=|\W?(?:INFO|WARN|WARNING|ERROR|DEBUG|TRACE|FATAL|NOTICE|CRITICAL)\b(?=\W)", re.ASCII)
_MESSAGE: Final = re.compile(r"[+*]?[A-Z$#@]{2,8}[0-9]{2,6}[A-Z]?\s+(?![a-z])", re.ASCII)
# "IEF450I: the step abended", "S0C7 - wrong data", "Return code: 12".
_EXPLAINED: Final = re.compile(r"(?![a-z_])\w[^\s:]*(?: [a-z]+){0,3}(?::|\s[-–—=])\s+\S")
# A line of a script: a statement's first word with something only code has, or how code ends.
_STATEMENT: Final = re.compile(
    r"(?:if|when|while|until|do|else|elif|then|end|endif|fi|done|esac|case|for|select|otherwise|leave|iterate|say|arg|parse|pull"
    r"|push|queue|call|exit|return|signal|address|trace|echo|export|set|unset|cd|cp|mv|rm|cat|grep|sed|awk|curl|def|class|import"
    r"|from|print|try|except|raise|with|assert|int|char|void|static|struct|const|let|var|function|select|insert|update|delete)\b", re.ASCII)
_CODE_SIGN: Final = re.compile(r"['\"=<>(){}$|\\;*]|\b[a-z]\b(?<!\ba)|\w\.[0-9a-z]", re.ASCII)
_CODE: Final = re.compile(r"[a-z_][\w.]*\(|#!|#\s?(?:include|define|if|endif)\b|\$\s|@[a-z]|[}{]\s", re.ASCII)
_CODE_END: Final = re.compile(r"[{}\\]\s*\Z|[)\w'\"\]];\s*\Z", re.ASCII)
_IN_WORDS: Final = re.compile(r"\b(?:the|an|is|was|are|were|that|which)\b")
_KEY: Final = re.compile(r"[a-z_][\w.-]*:(?:\s|\Z)", re.ASCII)
_QUOTED_PART: Final = re.compile(r"(?<!\w)(?:'[^']*'|\"[^\"]*\")(?!\w)")
_FENCE_TAIL: Final = re.compile(r"(?P<run>`{3,}|~{3,})(?P<rest>[^\s`~]*)\s*\Z")
_TABLE_RULE: Final = re.compile(r"[\s|:-]*\|[\s|:-]*")
_GAP: Final = re.compile(r"(?<=\S) {3,}(?=\S)")
_EDGES: Final = "\"'’“”()[]{}<>.,;:!?*_`"
_INLINE: Final = re.compile(
    rf"`[^`]{{{INLINE_CHARS + 1},}}`|\"[^\"]{{{INLINE_CHARS + 1},}}\"|“[^”]{{{INLINE_CHARS + 1},}}”")
_HEADING: Final = re.compile(
    rf"[\s#*_]*(?P<name>{'|'.join(HEADINGS)})[\s*_]*(?:\([^()]*\)[\s*_]*)?(?::[*_]*(?P<rest>.*)|\Z)")
_DASHED: Final = re.compile(rf"\s*[-*•]\s+[*_]*(?P<name>{'|'.join(HEADINGS)})[*_]*:?[*_]*\s*\Z")
_BULLET: Final = re.compile(r"(?P<indent>\s*)[-*•]\s+")
_TIME: Final = state_of_play._TIME
_WHEN: Final = re.compile(rf"(?<!\w)(?:acquired_at {_TIME}|{UNSTATED})(?!\w|:\w)", re.ASCII)
_SOURCES: Final = "|".join(re.escape(match["source"]) for marker in observation_markers()
                          if (match := _READ.match(f"{marker} -: ")) is not None)
_SOURCE: Final = re.compile(rf"(?<![\w/])(?:{_SOURCES}) (?=\S)", re.ASCII)
_PLAIN: Final = r"(?:\(credential removed\)|[^\s;])+"  # a part of a name, what the credential rule left of it included
_NAME: Final = re.compile(rf"(?:{_SOURCES}) {_PLAIN}(?: [\w-]+={_PLAIN})*, ", re.ASCII)
_STATED: Final = re.compile(rf"(?<![\w/])(?:{_SOURCES}) [^\n]{{1,600}}?, {_WHEN.pattern}|{UNKNOWN}", re.ASCII)
_ONE_READ: Final = rf"{_NAME.pattern}{_WHEN.pattern}"
_READS_AT_END: Final = re.compile(rf"\((?P<names>{_ONE_READ}(?:; {_ONE_READ})*)\)[\s.*_]*\Z", re.ASCII)
_ANY_TIME: Final = re.compile(rf"(?<![\w:.+-]){_TIME}(?!\w|:\w)", re.ASCII)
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
    return Reading(match["source"], ledger_target(match["target"]), WHEN.format(at=at["at"]) if at else UNSTATED,
                   _PART.search(line, match.end() - 2) is not None)


def shown(content: str, clean: Callable[[str, frozenset[str]], str]) -> tuple[str, tuple[Reading, ...]] | None:
    """An answer that used live reads, as the summary call may see it, and those reads; None when it
    names none where the agent does, or holds a marker anywhere else. `clean` takes the credentials
    out of its text and leaves the names of the reads given to it."""
    lines, rest = opening(content)
    reads = [read for line in lines if (read := reading(line)) is not None]
    markers = observation_markers()
    if not reads or len(reads) != len(lines) or sum(content.count(marker) for marker in markers) != len(lines) + (
            1 if content.strip(_SPACE).startswith(ZOS_HISTORY_NOTICE) else 0):
        return None
    head = [SHOWN_HEAD, *(f"- ({read.named()}){ONLY_PART if read.part else ''}" for read in reads)]
    body = own_words(clean(rest, frozenset(read.named() for read in reads)))
    return "\n".join(head) + (f"\n\n{body}" if body else ""), tuple(reads)


def own_words(text: str) -> str:
    """The text without its citations list, and with each copied run replaced by a count of its lines:
    every fenced block, more than FEW lines that look copied, more than LISTED_LINES points that are
    no sentence. Reads each line a fixed number of times."""
    kinds = _joined(_classified(text.split("\n")))
    out: list[str] = []
    at = 0
    while at < len(kinds):
        kind, line = kinds[at]
        if kind in ("own", "blank"):
            out.append(_short_quotations(line))
            at += 1
            continue
        end = last = at  # a run, blank lines inside it included
        while end < len(kinds) and kinds[end][0] in (kind, "blank"):
            last = end if kinds[end][0] == kind else last
            end += 1
        lines = [text for _, text in kinds[at:last + 1]]
        run = [text for text in lines if text.strip()]
        if not run:
            pass  # an empty fence
        elif kind == "fenced" or (len(run) > LISTED_LINES if kind == "listed" else
                                len(run) > FEW[0] or sum(map(len, run)) > FEW[1]):
            out.append(_left_out(run))
        else:
            out.extend(map(_short_quotations, lines))
        at = last + 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _short_quotations(line: str) -> str:
    return _INLINE.sub(lambda m: QUOTATION.format(count=len(m[0]) - 2), line)


def _left_out(run: Sequence[str]) -> str:
    named = dict.fromkeys(f"S{i.value}" if i.family == "system_code" and len(i.value) == 3 else i.value
                          for i in pasted_identifiers("\n".join(run[:CODE_LINES]))
                          if i.family in ("message_id", "system_code") and i.value != "U0000")
    codes = CODES.format(codes=", ".join(list(named)[:MAX_CODES])) if named else ""
    return COPIED_ONE.format(codes=codes) if len(run) == 1 else COPIED_MANY.format(count=len(run), codes=codes)


def _classified(lines: Sequence[str]) -> list[tuple[str, str]]:
    """Each line as "own" (the answer's words), "listed" (a point, name or value in a list the answer
    made), "copied", "fenced" or "blank". A fenced block goes to its closing line, or to the end; its
    fence may follow a list mark or other text on its line."""
    kinds: list[tuple[str, str]] = []
    opened: tuple[str, int] | None = None
    cites = False
    for line in lines:
        fence = state_of_play._fence(line.lstrip(" \t>"))
        tail = _FENCE_TAIL.search(line)
        if opened is not None:
            if tail is not None and not tail["rest"] and tail["run"][0] == opened[0] and len(tail["run"]) >= opened[1]:
                opened = None
                line = line[:tail.start()]
            kinds.append(("fenced", line))
        elif fence is not None:
            opened = (fence[0], fence[1])
        elif tail is not None and tail["run"] not in line[:tail.start()]:
            opened = (tail["run"][0], len(tail["run"]))
            before = line[:tail.start()]
            if (lead := _LEAD.match(before)) is None or before[lead.end():].strip():
                kinds.append((_kind(before), before.rstrip()))
        elif line == state_of_play._CITATIONS_OPEN:
            cites = True
        elif not (cites and line.startswith("- ")):
            cites = False
            kinds.append((_kind(line), line))
    return kinds


def _joined(kinds: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """A script has comments, and a log has lines that go on in words. Such a line, with a comment
    mark or an indent, is copied when it stands between copied lines with no blank line between."""
    after = [False] * (len(kinds) + 1)  # whether a copied line follows in the paragraph
    for at in range(len(kinds) - 1, 0, -1):
        kind = kinds[at][0]
        after[at - 1] = kind == "copied" or (kind == "own" and after[at])
    out = list(kinds)
    for at, (kind, line) in enumerate(kinds):
        if kind == "own" and at and out[at - 1][0] == "copied" and after[at] and line[0] in " \t#*":
            out[at] = ("copied", line)
    return out


def _kind(line: str) -> str:
    if not line.strip():
        return "blank"
    lead = _LEAD.match(line)
    text = line[lead.end():] if lead else line
    mark = lead["mark"] or "" if lead else ""
    bold = text.startswith(("**", "__"))
    text = text.replace("**", "").replace("__", "").strip()
    words = text.split()
    lower = sum(map(_is_word, words))
    sentence = _is_sentence(words)
    ended = text.endswith((".", "!", "?")) and not text[:1].islower()
    if lead and lead["quote"]:
        return "copied"
    if mark.startswith("#") and lower:
        return "own"  # a heading
    if mark or bold or text.startswith("|") or _TABLE_RULE.fullmatch(text):
        return "own" if sentence else "listed"
    if text.startswith(("//", "/*", "*/")):
        return "copied"
    if sentence and ended:
        return "own"
    if _ROW.match(text):
        return "copied"
    if lower and _EXPLAINED.match(text):
        return "own" if sentence else "listed"
    if (_MESSAGE.match(text) or _STAMP.match(text) or len(_GAP.findall(text)) >= 2 or text.count("|") >= 2
            or _is_code(text)):
        return "copied"
    if sentence or (ended and lower >= 0.4 * len(words)) or (lower and text.endswith(":") and not text[0].islower()):
        return "own"
    return "listed" if lower >= 2 and not _KEY.match(text) else "copied"


def _is_code(text: str) -> bool:
    """A line of a script, whatever words are in it."""
    if _CODE.match(text) or _CODE_END.search(text):
        return True
    outside = _QUOTED_PART.sub(" ", text)
    if _STATEMENT.match(text) and not _IN_WORDS.search(outside):
        return len(text.split()) <= 3 or _CODE_SIGN.search(text) is not None
    return outside != text and not any(map(_is_word, outside.split()))


def _is_sentence(words: Sequence[str]) -> bool:
    lower = sum(map(_is_word, words))
    return lower >= 3 and lower >= 0.4 * len(words)


def _is_word(token: str) -> bool:
    """A word of a sentence: letters only, not all capitals (a script without case has none)."""
    word = token.strip(_EDGES)
    return len(word) > 1 and all(ch.isalpha() or ch in "'’-" for ch in word) and not word.isupper()


# --- The findings of a summary --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Given:
    """What the model had when it wrote a summary: the names of the chat's reads as far as they are
    known, those of the messages in this call, the summary before, and the one read there was, if so."""

    names: frozenset[str]
    new: frozenset[str] = frozenset()
    previous: str = ""
    only: str | None = None


def names(lines: Iterable[str]) -> frozenset[str]:
    """The reads that these ledger lines state, as a finding names them."""
    return frozenset(read.named() for line in lines if (read := reading(line)) is not None)


def stated(text: str) -> frozenset[str]:
    """The reads that the findings of a stored summary name in the place for it: at the end of the
    line, in brackets of their own. What only looks like a read in any other place is none."""
    ends = (_READS_AT_END.search(line) for line, inside in _in_findings(text.split("\n")) if inside)
    return frozenset(name for end in ends if end is not None for name in end["names"].split("; "))


def references(line: str, known: frozenset[str]) -> list[tuple[int, int]]:
    """The places in a line that say which read and when: a known read by its exact name, another by
    its shape, a time that stands without its read, and the open mark."""
    found = [match.span() for match in re.finditer(UNKNOWN, line)]
    at = 0
    for when in _WHEN.finditer(line):
        starts = [match.start() for match in _SOURCE.finditer(line, at, when.start())]
        start = next((start for start in starts if line[start:when.end()] in known), None)
        if start is None and starts and _NAME.fullmatch(line, starts[-1], when.start()):
            start = starts[-1]
        if start is not None or not when[0].startswith(UNSTATED):
            found.append((when.start() if start is None else start, when.end()))
        at = when.end()
    return sorted(found)


def has_findings(text: str) -> bool:
    return _STATED.search(text) is not None


def untouched(line: str, known: frozenset[str]) -> list[tuple[int, int]]:
    """The parts of a line that the credential rule passes over: a known read by its exact name, with
    the brackets that hold nothing else; of any other name only the time."""
    spans = [_with_brackets(line, start, end) for start, end in references(line, known) if line[start:end] in known]
    return sorted([*spans, *(m.span() for m in _ANY_TIME.finditer(line) if all(m.end() <= a or m.start() >= b for a, b in spans))])


def _with_brackets(line: str, start: int, end: int) -> tuple[int, int]:
    return (start - 1, end + 1) if f"{line[start - 1:start]}{line[end:end + 1]}" in ("()", "[]") else (start, end)


def one_line_each(text: str) -> str:
    """Each finding on one line, so that no cut and no other rule parts it from its read: a line that
    goes on with it, and the points below it that name no read of their own, are joined to it."""
    out: list[str] = []
    first: int | None = None  # the indent of the finding that the last line holds
    for line, inside in _in_findings(text.split("\n")):
        bullet = _BULLET.match(line)
        indent = len(bullet["indent"]) if bullet else len(line) - len(line.lstrip())
        if inside and first is not None and line.strip() and indent > first and not (bullet and _names_read(line)):
            joint = "" if bullet is None or out[-1].endswith((":", ";")) else ";"
            out[-1] = f"{out[-1].rstrip()}{joint} {line[bullet.end():] if bullet else line.strip()}"
            continue
        first = indent if inside and line.strip() else None
        out.append(line)
    return "\n".join(out)


def _in_findings(lines: Iterable[str]) -> Iterator[tuple[str, bool]]:
    """Each line, and whether it is a finding."""
    inside = dashed = False
    for line in lines:
        heading = _HEADING.match(line)
        listed = None if heading else _DASHED.match(line)
        if heading is not None:
            inside, dashed = heading["name"] == FINDINGS, False
            yield line, inside and bool((heading["rest"] or "").strip(" *_"))
        elif listed is not None and (listed["name"] == FINDINGS or (inside and dashed)):
            inside = dashed = listed["name"] == FINDINGS
            yield line, False
        else:
            yield line, inside


def marked(text: str) -> str:
    """A stored summary as it stands, with the open mark on each finding that names no read."""
    return "\n".join(_marked(line) if inside else line for line, inside in _in_findings(text.split("\n")))


def _marked(line: str, read: str | None = None) -> str:
    """The line with the `read`, if code may name it and the line names no source, or the open mark."""
    words = line.strip(" -*•.").lower()
    if words in _NOTHING or words.endswith(":") or _names_read(line):
        return line
    return f"{line.rstrip()} ({read if read and not _SOURCE.search(line) else UNKNOWN})"


def _names_read(line: str) -> bool:
    return _STATED.search(line) is not None or _WHEN.search(line) is not None


def bound(text: str, given: Given, most_chars: int) -> str:
    """A summary just written, each finding on one line and with a read that the model was given for
    it, or with the open mark. A line in the words of the summary before keeps what stands there only
    when it is what stood there; in other words, only a read of these messages stands. Over
    `most_chars` the oldest findings go, which stand first, each as a whole, and never another part."""
    before: dict[str, set[tuple[str, ...]]] = {}
    for line in given.previous.split("\n"):
        words, said = _words(line, references(line, given.names))
        before.setdefault(words, set()).add(said)
    lines: list[tuple[str, bool]] = []
    for line, inside in _in_findings(one_line_each(text).split("\n")):
        spans = references(line, given.names)
        words, said = _words(line, spans)
        had = before.get(words) if words else None
        for start, end in reversed(spans):
            if said not in had if had else line[start:end] not in given.new:
                line = f"{line[:start]}{UNKNOWN}{line[end:]}"
        line = re.sub(rf"{UNKNOWN}(?:; {UNKNOWN})+", UNKNOWN, line)
        lines.append((_marked(line, given.only) if inside else line, inside))
    size = sum(len(line) + 1 for line, _ in lines) - 1
    kept = []
    for line, inside in lines:
        if size > most_chars and inside and _HEADING.match(line) is None:
            size -= len(line) + 1
        else:
            kept.append(line)
    return "\n".join(kept)


def _words(line: str, spans: Sequence[tuple[int, int]]) -> tuple[str, tuple[str, ...]]:
    """What a line says without its reads, and the reads it names."""
    said = tuple(line[start:end] for start, end in spans)
    for start, end in reversed(spans):
        line = line[:start] + line[end:]
    return " ".join(re.sub(r"\([\s;,]*\)", " ", line).split()).strip(" -*•.:;,").casefold(), said
