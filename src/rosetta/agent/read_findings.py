# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What an answer concluded from a live read, for the summary of a long chat
(docs/agent.md#chat-auto-compact; ADR-0017, proposed amendment of 2026-12-23).

An answer that used a z/OS, Splunk or GitLab read opens with the agent's own list of its reads.
Its text after that list goes to the summary call under the names and times of those reads
(`shown`), less what looks copied from the read (`own_words`). The reads themselves are no longer
there to compare with, so this is a rule about the shape of lines and no proof: its purpose is
size, age and instructions hidden in a read, since the person and the model hold the whole answer
already. What it cannot recognise is listed in the contract.

`bound` is the other end: each line under the summary's Findings heading names a read this chat
has, with its time, or says openly that it is not known which read it was. `references` is the one
place that finds the name and time of a read in a line; the credential rule leaves those alone."""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from rosetta.agent import state_of_play
from rosetta.agent.earlier_reads import MAX_LEDGER_LINES, MAX_LINE_CHARS, SCAN_CHARS
from rosetta.agent.live_state import ZOS_HISTORY_NOTICE
from rosetta.agent.prompt_frames import observation_markers
from rosetta.agent.user_message import pasted_identifiers

# --- Texts: PROPOSED, PENDING THE MAINTAINER --------------------------------------------------------

# Opens the text of such an answer in the summary call; one line per read follows, as a finding names it.
SHOWN_HEAD: Final = "This answer used live reads of site systems. What it concluded from them is as read then. The reads:"
ONLY_PART: Final = " only a part of it was used"
COPIED_ONE: Final = "(1 line of copied text left out{codes})"
COPIED_MANY: Final = "({count} lines of copied text left out{codes})"
CODES: Final = "; codes in it: {codes}"
QUOTATION: Final = "(quotation of {count} characters left out)"
# How a finding names its read, and what code writes when the model's line does not say which it was.
NAMED: Final = "{source} {target}, {when}"
WHEN: Final = "acquired_at {at}"
UNSTATED: Final = "time not known"
ONE_OF: Final = "one of {count} live reads, {when}"
AT_LEAST: Final = "at least {count}"
FINDINGS: Final = "Findings"
HEADINGS: Final = ("Goal", "Facts", "Answers", FINDINGS, "Decisions", "Corrections", "Open")

# --- Bounds ---------------------------------------------------------------------------------------

# Lines that look copied stay while they are at most this many, and characters, in a row.
FEW: Final = (2, 300)
# Names and values in a list the answer made ("- CLPA", "Region: 8M").
LISTED: Final = (10, 600)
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
_CLOCK: Final = re.compile(r"\W{0,3}[0-9]{1,2}[:.][0-9]{2}[:.][0-9]{2}(?![0-9])", re.ASCII)
_STAMP: Final = re.compile(
    r"\W{0,3}(?:[0-9]{2,4}[-./][0-9]{2,3}(?:[-./][0-9]{2,4})?[T ]\s{0,3})?[0-9]{1,2}[:.][0-9]{2}[:.][0-9]{2}"
    rf"|\W{{0,3}}(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),?\s)?{_MONTH}\s{{1,2}}[0-9]{{1,2}}(?:,?\s[0-9]{{4}})?,?\s[0-9]{{2}}:[0-9]{{2}}"
    rf"|\W{{0,3}}[0-9]{{1,2}}[/ -]{_MONTH}[/ -][0-9]{{4}}[: ]|\[[0-9]{{8,13}}(?![0-9])"
    r"|[A-Z]{1,2}\s{1,4}[0-9]{7}\s", re.ASCII)
# Rows and lines a program writes: JSON, markup, key=value pairs, a level, a message with its id first.
_ROW: Final = re.compile(
    r"[{}\[\]]+[,;]?\Z|\{\s*[\"'\w]|\[\s*[{\"'\[]|[\"'][^\"']{1,80}[\"']\s?:|</?[A-Za-z][^>]*>|<[?!]"
    r"|[\w.-]+=(?:\"[^\"]*\"|\S+)[ ,]+[\w.-]+=|\W?(?:INFO|WARN|WARNING|ERROR|DEBUG|TRACE|FATAL|NOTICE|CRITICAL)\b(?=\W)", re.ASCII)
_MESSAGE: Final = re.compile(r"[+*]?[A-Z$#@]{2,8}[0-9]{2,6}[A-Z]?\s+(?![a-z])", re.ASCII)
# A line of a script: a statement's first word with something only code has, or how code ends.
_STATEMENT: Final = re.compile(
    r"(?:if|when|while|until|do|else|elif|then|end|endif|fi|done|esac|case|for|select|otherwise|leave|iterate|say|arg|parse|pull"
    r"|push|queue|call|exit|return|signal|address|trace|echo|export|set|unset|cd|cp|mv|rm|cat|grep|sed|awk|curl|def|class|import"
    r"|from|print|try|except|raise|with|assert|int|char|void|static|struct|const|let|var|function|select|insert|update|delete)\b", re.ASCII)
_CODE_SIGN: Final = re.compile(r"['\"=<>(){}$|\\;*]|\b[a-z]\b(?<!\ba)|\w\.[0-9a-z]", re.ASCII)
_CODE: Final = re.compile(r"[a-z_][\w.]*\(|#!|#\s?(?:include|define|if|endif)\b|\$\s|@[a-z]|[}{]\s", re.ASCII)
_CODE_END: Final = re.compile(r"[{}\\]\s*\Z|[)\w'\"\]];\s*\Z", re.ASCII)
_QUOTED_PART: Final = re.compile(r"(?<!\w)(?:'[^']*'|\"[^\"]*\")(?!\w)")
_LABEL: Final = re.compile(r"[A-Z][a-z]+(?: [a-z]+){0,3}: \S")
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
_WHEN: Final = rf"(?:acquired_at {_TIME}|{UNSTATED})"
_SOURCES: Final = "|".join(re.escape(match["source"]) for marker in observation_markers()
                          if (match := _READ.match(f"{marker} -: ")) is not None)
# A read's name as the agent writes it: a data set, a member or a listing; a job, its log, or its
# name and owner; a template or a project with its values.
_DATA_SET: Final = r"[A-Z#$@][A-Z0-9#$@-]{0,7}(?:\.[A-Z#$@][A-Z0-9#$@-]{0,7})+(?:\([A-Z0-9#$@]{0,8}\*?\))?"
_PLAIN_TARGET: Final = rf"(?:{_DATA_SET}|JOB[0-9]{{5,7}}(?:\([A-Z0-9]{{1,8}}\))?|[a-z][\w-]*(?: [a-z_]+=[^\s;]+)+|[a-z_]+=[^\s;]+(?: [a-z_]+=[^\s;]+)*)"
_TARGET: Final = rf"(?:{_PLAIN_TARGET}|[A-Z0-9#$@]{{1,8}}/[A-Z0-9#$@]{{1,8}})"
_REFERENCE: Final = re.compile(rf"(?<![\w/])(?P<source>{_SOURCES}) (?P<target>{_TARGET}), (?P<when>{_WHEN})(?!\w|:\w)", re.ASCII)
_OPEN_MARK: Final = re.compile(
    rf"(?:(?<![\w/])(?:{_SOURCES}) (?:(?!(?:{_SOURCES}) |acquired_at )[^;\n]){{1,600}}?, )?(?<!\w)one of (?:at least )?[0-9]+ live reads, {_WHEN}(?: until {_TIME})?(?!\w|:\w)", re.ASCII)
_LOOSE: Final = re.compile(rf"(?<!\w)acquired_at {_TIME}(?!\w|:\w)", re.ASCII)
_BRACKET: Final = re.compile(rf"\((?P<name>[^()\n]*(?:\([^()\n]*\)[^()\n]*)??, )(?P<when>{_WHEN})(?=[;)])", re.ASCII)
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


@dataclass(frozen=True, slots=True)
class Known:
    """The reads a finding can come from, and whether these are all the chat had: a summary carries
    the names of its newest reads only."""

    reads: tuple[Reading, ...] = ()
    whole: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "reads", tuple({r.named(): r for r in self.reads}.values()))

    def names(self) -> frozenset[str]:
        return frozenset(read.named() for read in self.reads)

    def more(self, reads: Iterable[Reading]) -> Known:
        return Known((*self.reads, *reads), self.whole)


NONE: Final = Known()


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


def shown(content: str, clean: Callable[[str, Known], str]) -> tuple[str, tuple[Reading, ...]] | None:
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
    body = own_words(clean(rest, Known(tuple(reads))))
    return "\n".join(head) + (f"\n\n{body}" if body else ""), tuple(reads)


def own_words(text: str) -> str:
    """The text without its citations list, and with each copied run replaced by a count of its lines."""
    kinds = _joined(_classified(text.split("\n")))
    out: list[str] = []
    at = 0
    while at < len(kinds):
        kind, line = kinds[at]
        if kind in ("own", "blank"):
            out.append(_INLINE.sub(lambda m: QUOTATION.format(count=len(m[0]) - 2), line) if kind == "own" else line)
            at += 1
            continue
        alike = ("listed",) if kind == "listed" else _LOOKS_COPIED
        end = last = at  # a run, blank lines inside it included
        while end < len(kinds) and kinds[end][0] in (*alike, "blank"):
            last = end if kinds[end][0] in alike else last
            end += 1
        run = [text for found, text in kinds[at:last + 1] if found != "blank" and text.strip()]
        most, chars = LISTED if kind == "listed" else FEW
        few = len(run) <= most and sum(map(len, run)) <= chars
        if few and not any(found == "copied" for found, _ in kinds[at:last + 1]):
            out.extend(text for _, text in kinds[at:last + 1])
        elif not few:
            out.append(_left_out(run))
        else:  # one or two lines: those of a listing go, a short quotation stays
            for found, copied in itertools.groupby(kinds[at:last + 1], key=lambda item: item[0] == "copied"):
                lines = [text for _, text in copied]
                if not found:
                    out.extend(lines)
                elif any(text.strip() for text in lines):
                    out.append(_left_out([text for text in lines if text.strip()]))
        at = last + 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _left_out(run: Sequence[str]) -> str:
    named = dict.fromkeys(f"S{i.value}" if i.family == "system_code" and len(i.value) == 3 else i.value
                          for i in pasted_identifiers("\n".join(run[:CODE_LINES]))
                          if i.family in ("message_id", "system_code") and i.value != "U0000")
    codes = CODES.format(codes=", ".join(list(named)[:MAX_CODES])) if named else ""
    return COPIED_ONE.format(codes=codes) if len(run) == 1 else COPIED_MANY.format(count=len(run), codes=codes)


# The two kinds of a line that looks copied: "copied" goes even alone, "short" stays while the run is short.
_LOOKS_COPIED: Final = ("copied", "short")


def _classified(lines: Sequence[str]) -> list[tuple[str, str]]:
    """Each line as "own" (the answer's words), "listed" (a name or value in a list the answer
    made), "short", "copied" or "blank". A fenced block is copied to its closing line, or to the
    end; its fence may follow a list mark or other text on its line."""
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
            kinds.append(("copied", line))
        elif fence is not None:
            opened = (fence[0], fence[1])
            kinds.append(("copied", ""))
        elif tail is not None and tail["run"] not in line[:tail.start()]:
            opened = (tail["run"][0], len(tail["run"]))
            before = line[:tail.start()]
            if (lead := _LEAD.match(before)) is None or before[lead.end():].strip():
                kinds.append((_kind(before), before.rstrip()))
            kinds.append(("copied", ""))
        elif line == state_of_play._CITATIONS_OPEN:
            cites = True
        elif not (cites and line.startswith("- ")) and not (line.strip() and _TABLE_RULE.fullmatch(line)):
            cites = False
            kinds.append((_kind(line), line))
    return kinds


def _joined(kinds: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """A script or a file has lines in words too. One that stands between lines that look copied, or
    indented after two of them, with no blank line between, and is not written as a sentence, is of
    their kind."""
    out = list(kinds)
    for at, (kind, line) in enumerate(kinds):
        if kind not in ("own", "listed") or not at or out[at - 1][0] not in _LOOKS_COPIED or not out[at - 1][1].strip():
            continue
        text = line.strip()
        if text[-1] in ".!?" and not text[0].islower():
            continue
        after = itertools.takewhile(lambda item: item[0] != "blank", kinds[at + 1:])
        if any(found in _LOOKS_COPIED and text.strip() for found, text in after) or (
                line[:2].isspace() and at > 1 and out[at - 2][0] in _LOOKS_COPIED and out[at - 2][1].strip()):
            out[at] = ("short", line)
    return out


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
    ended = text.endswith((".", "!", "?"))
    if text.startswith("|") or text.count("|") >= 2:
        return "own" if _is_sentence(text.replace("|", " ").split()) else "copied"  # a row in words
    if text.startswith(("//*", "/*", "*/")):
        return "copied"
    if text.startswith("//") and not (sentence and lower >= 4):
        return "short" if marked else "copied"
    if marked and not quoted and sentence and ended:
        return "own"  # a point of the answer's own, also one that begins with a time
    if _STAMP.match(text) is not None or len(_GAP.findall(text)) >= 2:
        if marked and not quoted and sentence and _CLOCK.match(text):
            return "own"
        return "short" if marked or quoted else "copied"
    if quoted or _is_code(text, ended, marked):
        return "short"
    if sentence or (ended and lower >= 0.4 * len(words) and not text[0].islower()):
        return "own"
    if lower and (line.lstrip().startswith("#") or bold or (text.endswith(":") and not text[0].islower())):
        return "own"  # a heading or a label
    if marked or bold or _LABEL.match(text):
        return "listed"
    return "short" if lower or len(words) <= 1 else "copied"


def _is_code(text: str, ended: bool, marked: bool) -> bool:
    """A row or line that a program writes, or a line of a script, whatever words are in it. In a list
    of the answer's own a message id needs its last letter: job names look like the rest."""
    message = _MESSAGE.match(text)
    if _ROW.match(text) or (message and not ended and not (marked and message[0].rstrip()[-1].isdigit())):
        return True
    if _CODE.match(text) or _CODE_END.search(text):
        return True
    if _STATEMENT.match(text) and not ended and (len(text.split()) <= 2 or _CODE_SIGN.search(text)):
        return True
    outside = _QUOTED_PART.sub(" ", text)
    return outside != text and not ended and not _is_sentence(outside.split())


def _is_sentence(words: Sequence[str]) -> bool:
    lower = sum(map(_is_word, words))
    return lower >= 3 and lower >= 0.4 * len(words)


def _is_word(token: str) -> bool:
    """A word of a sentence: letters only, not all capitals (a script without case has none)."""
    word = token.strip(_EDGES)
    return len(word) > 1 and all(ch.isalpha() or ch in "'’-" for ch in word) and not word.isupper()


# --- The findings of a summary --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Reference:
    """A place in a line that names a read: `read` with its time, or, None, an open mark (one of so
    many) or a time that stands without its read."""

    start: int
    end: int
    read: Reading | None
    loose: bool = False


def known_reads(text: str, carried: Sequence[str], whole: bool) -> Known:
    """The reads of the chat that a summary stands for: those its carried ledger lines state and,
    when these are not all (`whole` False), also those its text names."""
    stated = tuple(read for line in carried if (read := reading(line)) is not None)
    if whole and len(stated) == len(carried) and (stated or not references(text)):
        return Known(stated)
    return Known((*stated, *(ref.read for ref in references(text) if ref.read is not None)), False)


def references(text: str, known: Iterable[Reading] = ()) -> list[Reference]:
    """Every place that names a read with its time, in brackets or not, in its order: a known read
    by its exact name, another by the forms the agent writes; the open marks; and the times that
    stand alone."""
    found: list[Reference] = []

    def add(start: int, end: int, read: Reading | None, *, loose: bool = False) -> None:
        if all(end <= ref.start or start >= ref.end for ref in found):
            found.append(Reference(start, end, read, loose))

    for read in sorted(known, key=lambda read: -len(read.target)):
        name, at = read.named(), -1
        while (at := text.find(name, at + 1)) >= 0:
            if not text[at + len(name):at + len(name) + 1].isalnum() and not (at and (text[at - 1].isalnum() or text[at - 1] == "/")):
                add(at, at + len(name), read)
    for match in _REFERENCE.finditer(text):
        add(*match.span(), Reading(match["source"], match["target"], match["when"]))
    for match in _OPEN_MARK.finditer(text):
        add(*match.span(), None)
    for match in _LOOSE.finditer(text):
        add(*match.span(), None, loose=True)
    return sorted(found, key=lambda ref: ref.start)


def has_findings(text: str) -> bool:
    return any(not ref.loose for ref in references(text))


def untouched(line: str, known: Known, clean: Callable[[str], str]) -> list[tuple[int, int]]:
    """The parts of a line that name a read and its time, which the credential rule passes over,
    with the brackets that hold nothing else. A name goes as a whole when this chat has the read, or
    when it has a form no credential has and holds none by itself; of another only the time does."""
    names = known.names()
    spans = []
    for ref in references(line, known.reads):
        if ref.read is not None and ref.read.named() not in names and (
                re.fullmatch(_PLAIN_TARGET, ref.read.target, re.ASCII) is None or clean(ref.read.target) != ref.read.target):
            continue
        spans.append(_with_brackets(line, ref.start, ref.end))
    spans += [m.span() for m in _ANY_TIME.finditer(line) if all(m.end() <= a or m.start() >= b for a, b in spans)]
    return sorted(spans)


def other_names(text: str, known: Known, clean: Callable[[str], str]) -> str:
    """The text with `clean` applied to each name that a bracket gives with a time and that is no
    read of this chat."""
    names = known.names()

    def name(match: re.Match[str]) -> str:
        whole = match["name"] + match["when"]
        return match[0] if whole in names else f"({clean(match['name'])}{match['when']}"

    return _BRACKET.sub(name, text)


def _with_brackets(line: str, start: int, end: int) -> tuple[int, int]:
    return (start - 1, end + 1) if line[start - 1:start] == "(" and line[end:end + 1] == ")" else (start, end)


def one_line_each(text: str) -> str:
    """Each finding on one line, so that no cut and no other rule parts it from its read: a line that
    goes on with it, and the points below it, are joined to it."""
    out: list[str] = []
    first: int | None = None  # the indent of the finding that the last line holds
    for line, inside in _in_findings(text.split("\n")):
        bullet = _BULLET.match(line)
        indent = len(bullet["indent"]) if bullet else len(line) - len(line.lstrip())
        if inside and first is not None and line.strip() and indent > first:
            joint = "" if bullet is None or out[-1].endswith((":", ";")) else ";"
            out[-1] = f"{out[-1].rstrip()}{joint} {line[bullet.end():] if bullet else line.strip()}"
            continue
        first = indent if inside and line.strip() else None
        out.append(line)
    return "\n".join(out)


def _in_findings(lines: Iterable[str]) -> Iterable[tuple[str, bool]]:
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


def bound(text: str, known: Known, most_chars: int, previous: str | None = None, new: Iterable[Reading] = ()) -> str:
    """The summary with every finding under a read this chat has and its time, or under an open mark.

    A read that the chat does not have, and a mark that the model wrote, are replaced where they
    stand by what is known: the one read there is, else how many it can be and from when to when, or
    that the time is not known. A finding that names none gets the same at its end. A finding of the
    `previous` summary in the same words keeps the read it had there, unless a `new` read stands with
    it. With no `previous` the text is a stored one: its marks stay. Over `most_chars` the oldest
    findings go, which stand first, each as a whole, and never another part."""
    if not known.reads:
        return text
    names = known.names()
    fresh = frozenset(read.named() for read in new)
    before: dict[str, set[tuple[str, ...]]] = {}
    for line in (previous or "").split("\n"):
        if refs := [ref for ref in references(line, known.reads) if not ref.loose]:
            before.setdefault(_words(line, refs), set()).add(tuple(line[ref.start:ref.end] for ref in refs))
    lines: list[tuple[str, bool]] = []
    for line, inside in _in_findings(one_line_each(text).split("\n")):
        refs = references(line, known.reads)
        if (inside and line.strip(" -*•.").lower() not in _NOTHING) or any(ref.read is not None for ref in refs):
            line = _bind(line, refs, known, names, fresh, before, stored=previous is None, finding=inside)
        lines.append((line, inside))
    size = sum(len(line) + 1 for line, _ in lines) - 1
    kept = []
    for line, inside in lines:
        if size > most_chars and inside and _HEADING.match(line) is None:
            size -= len(line) + 1
        else:
            kept.append(line)
    return "\n".join(kept)


def _bind(
    line: str, refs: Sequence[Reference], known: Known, names: frozenset[str], fresh: frozenset[str],
    before: Mapping[str, set[tuple[str, ...]]], *, stored: bool, finding: bool,
) -> str:
    had = before.get(_words(line, refs), set())
    said = tuple(line[ref.start:ref.end] for ref in refs)
    if said in had:
        return line
    # The same thing read again, and found the same: the new read of the same name may stand.
    again = set(said) <= names and any(
        ref.read is not None and ref.read.named() in fresh and any(
            old.startswith(f"{ref.read.source} {ref.read.target}, ") for of_line in had for old in of_line) for ref in refs)
    if len(had) == 1 and not again:
        return f"{_without(line, refs)} ({'; '.join(next(iter(had)))})"
    out, at, named = [], 0, False
    for ref in refs:
        text = line[ref.start:ref.end]
        if ref.loose:
            if not finding:
                continue
            # A time beside the name of its read, written apart or without the source.
            own = [read for read in known.reads if read.when == text and _names_target(line, read.target)]
            text = own[0].named() if len(own) == 1 else _whichever(known.reads, known.whole)
        elif ref.read is None:
            text = text if stored else _whichever(known.reads, known.whole)
        elif text not in names or (not stored and text not in fresh and not _held(line, refs, text, before)):
            text = _whichever(known.reads, known.whole)
        out += [line[at:ref.start], text]
        at, named = ref.end, True
    line = "".join([*out, line[at:]])
    if named or not finding:
        return line
    for read in known.reads:
        # The model names the source and not the time: which reads of it there are is known.
        if (place := line.find(f"({read.source} {read.target})")) >= 0:
            end = place + len(f"({read.source} {read.target})")
            same = [other for other in known.reads if (other.source, other.target) == (read.source, read.target)]
            return f"{line[:place]}({_whichever(same, known.whole, read)}){line[end:]}"
    return f"{line.rstrip()} ({_whichever(known.reads, known.whole)})"


def _held(line: str, refs: Sequence[Reference], name: str, before: Mapping[str, set[tuple[str, ...]]]) -> bool:
    """Whether the earlier summary gives this read to what the line says: to the finding closest to
    it in words, and for a line with several reads to one that shares half of its words with it."""
    words = set(_words(line, refs).split())
    shared = {old: len(words & set(old.split())) for old in before}
    holders = [old for old, of_line in before.items() if any(name in names for names in of_line)]
    if len(refs) > 1:
        return any(2 * shared[old] >= len(set(old.split())) for old in holders)
    return any(shared[old] == max(shared.values()) for old in holders)


def _names_target(line: str, target: str) -> bool:
    return re.search(rf"(?<![\w.#$@/-]){re.escape(target)}(?![\w#$@(/-]|\.\w)", line) is not None


def _without(line: str, refs: Sequence[Reference]) -> str:
    """The line without its references and the brackets that held them."""
    for ref in reversed(refs):
        start, end = _with_brackets(line, ref.start, ref.end)
        line = line[:start].rstrip() + line[end:]
    return re.sub(r"\s*\([\s;,]*\)", "", line).rstrip(" ;,:")


def _words(line: str, refs: Sequence[Reference]) -> str:
    """What a finding says, to find it again in the next summary."""
    return " ".join(_without(line, refs).split()).strip(" -*•.:;,").casefold()


def _whichever(could: Sequence[Reading], whole: bool, target: Reading | None = None) -> str:
    """What code can say of a finding that does not say which read it came from: the read when the
    chat had one, else how many it can be, with the first and last time when all are known."""
    if whole and len(could) == 1:
        return could[0].named()
    times = sorted(read.when for read in could)
    when = UNSTATED if not whole or UNSTATED in times else times[0] if times[0] == times[-1] else (
        f"{times[0]} until {times[-1].removeprefix(WHEN.format(at=''))}")
    some = ONE_OF.format(count=len(could) if whole else AT_LEAST.format(count=len(could)), when=when)
    return some if target is None else f"{target.source} {target.target}, {some}"
