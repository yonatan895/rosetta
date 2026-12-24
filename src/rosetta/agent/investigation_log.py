# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The log of an investigation: written into the answer while the round runs, and read back from the
chat as the start of the next round. The agent keeps nothing itself.

A log is a client's text like any other message. It may say what to look at next; it gives no right
(every name is validated and allowed again before a read) and no evidence (`investigation`).

What is read is only what `open_log` and the writers below can produce, line by line, each by the
template it was written with (`investigation_texts`); any other line is passed over. The block must
open the message, and it ends at its first blank line: a second log, a log quoted in an answer or a
fence, and everything under the block are never read. Text of the model or the user is one line with
`&`, `<`, `>`, `[` and backticks written as entities, so it can neither start a line of the log nor
close the block, nor open a tag, a link or a fence.

An answer that was stopped has no closing line. Its last line may be cut, and the Pipe may have
written its own text under it, so that line is not taken: a cut log gives the state of an earlier
moment, never another one."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final, get_args

from rosetta.agent import investigation_texts as texts
from rosetta.agent.answer_tools import SOURCE_TOOLS
from rosetta.agent.investigation import (
    LETTERS,
    OTHER,
    QUESTION_CHARS,
    SIDES,
    Cause,
    Investigation,
    Note,
    Place,
    Planned,
    Pointer,
    ReadBefore,
    Side,
    Unread,
    carried,
    name_after,
    name_before,
    one_line,
)
from rosetta.agent.live_state import exact_dataset_name
from rosetta.agent.prompt_frames import OBSERVATION_MARKERS
from rosetta.agent.source_result import Outcome, SourceResult
from rosetta.zos_names import split_system

LOG_CLOSE: Final = "\n</details>\n"
_CLOSE_LINE: Final = "</details>"
# What a log carries of the rounds before its own, the newest first to stay.
MAX_READS_BEFORE: Final = 60
MAX_NOTED_BEFORE: Final = 30
# No writer below writes a longer line: a question of QUESTION_CHARS, every character an entity.
MAX_LINE_CHARS: Final = 12_000
NAME_CHARS: Final = 600

_MARKERS: Final = {name.replace("/", "").lower(): marker for name, marker in OBSERVATION_MARKERS.items()}
_OUTCOMES: Final[frozenset[str]] = frozenset(get_args(Outcome.__value__))
# "&" first when written and last when read.
_ENTITIES: Final = (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ("[", "&#91;"), ("`", "&#96;"))
_STAR: Final = ("*", "&#42;")


def shown(text: str) -> str:
    """One line of text of the model or the user as the chat gets it."""
    for char, entity in _ENTITIES:
        text = text.replace(char, entity)
    return text


def shown_name(name: str) -> str:
    """The name of a read as the chat gets it: a pair of `*` of a pattern would show as emphasis."""
    return shown(name).replace(*_STAR) if name.count("*") > 1 else shown(name)


def _plain(text: str, limit: int) -> str:
    for char, entity in (_STAR, *reversed(_ENTITIES)):
        text = text.replace(entity, char)
    return one_line(text, limit)


# --- writing ---


def open_log(state: Investigation, understood: str) -> str:
    """The block's opening: the question, what was understood of the user's wishes, the causes and
    what the rounds before left."""
    lines = [
        "<details>", f"<summary>{texts.LOG_TITLE.format(round=state.round)}</summary>", "",
        texts.LOG_QUESTION.format(text=shown(state.question)),
    ]
    if wishes := one_line(understood):
        lines.append(texts.LOG_UNDERSTOOD.format(text=shown(wishes)))
    head = "\n".join(lines) + "\n" + cause_lines(state, state.causes)
    lines = []
    lines += (texts.LOG_READ_BEFORE.format(tool=read.tool, name=shown_name(read.name), outcome=read.outcome)
              for read in state.read_before)
    lines += (texts.LOG_NOTED_BEFORE.format(
        side=note.side, letter=note.letter, name=shown_name(note.name), at=note.at.words, text=shown(note.why)).rstrip()
        for note in state.noted_before)
    return head + "".join(line + "\n" for line in lines) + "".join(map(unread_line, state.unread.values()))


def cause_lines(state: Investigation, letters: Iterable[str]) -> str:
    out = []
    for letter in letters:
        cause = state.causes[letter]
        out.append(texts.LOG_CAUSE.format(letter=letter, text=shown(cause.text)))
        if cause.dropped:
            out.append(texts.LOG_DROPPED.format(letter=letter, text=shown(cause.dropped)))
    return "".join(line + "\n" for line in out)


def read_start(number: int, planned: Planned, named_in: tuple[int, Place] | None = None) -> str:
    """A read's line up to its outcome, to be sent before the read is made; without a name when the
    ledger would not show one yet."""
    name = name_before(planned.tool, planned.target)
    where = "" if named_in is None else texts.LOG_READ_WHERE.format(read=named_in[0], at=named_in[1].words)
    template = texts.LOG_READ if name else texts.LOG_READ_UNNAMED
    return template.format(number=number, tool=planned.tool, name=shown_name(name), where=where) + " "


def read_end(observation: SourceResult) -> str:
    """The rest of the line, once the read has ended."""
    at, name = observation.acquired_at, name_after(observation)
    return (texts.LOG_READ_NAMED_END if name else texts.LOG_READ_END).format(
        marker=_MARKERS[observation.source], name=shown(name), outcome=observation.final_outcome(),
        when="" if at is None else texts.LOG_READ_WHEN.format(time=at)) + "\n"


def search_end(passages: int | None, at: str) -> str:
    """The rest of a manuals search's line, whose start is `read_start`'s without a name."""
    end = texts.LOG_SEARCH_FAILED_END if passages is None else texts.LOG_SEARCH_END
    return end.format(passages=passages, when=texts.LOG_READ_WHEN.format(time=at)) + "\n"


def note_line(state: Investigation, note: Note) -> str:
    """Where the line stands and the model's remark, never the line itself."""
    return texts.LOG_NOTE.format(
        side=note.side, letter=note.letter, read=note.read, at=state.at(note.read, note.line).words,
        text=shown(note.why)).rstrip() + "\n"


def so_far_line(state: Investigation, most: int) -> str:
    tallies = "; ".join(
        texts.LOG_TALLY.format(letter=letter, speak_for=tally[0], against=tally[1])
        for letter, cause in state.causes.items() if not cause.dropped for tally in [state.tally(letter)])
    return texts.LOG_SO_FAR.format(
        made=len(state.reads), most=most, tallies=tallies, unread=len(state.unread)) + "\n"


def unread_line(unread: Unread) -> str:
    place = shown_name(unread.found_in) if unread.read is None else texts.LOG_PLACE_READ.format(read=unread.read)
    return texts.LOG_NOT_READ.format(name=shown(unread.name), place=place, at=unread.at.words) + "\n"


# --- reading back ---

# The longer form first: it holds the other.
_AT_WORDS: Final = "|".join(
    re.escape(words).replace(re.escape("{number}"), "[1-9][0-9]{0,6}") for words in (texts.LINE_IN_PART, texts.LINE))
_FIELDS: Final = {
    "round": "[0-9]{1,3}", "text": ".*", "letter": f"[{LETTERS}{OTHER}]", "side": "|".join(SIDES),
    "number": "[1-9][0-9]{0,2}", "read": "[1-9][0-9]{0,2}", "at": _AT_WORDS,
    "tool": "|".join(tool for tool, source in SOURCE_TOOLS.items() if source in _MARKERS), "name": rf"[^ ].{{0,{NAME_CHARS}}}?",
    "place": rf"[^ ].{{0,{NAME_CHARS}}}?", "outcome": "|".join(sorted(_OUTCOMES)),
    "marker": "|".join(map(re.escape, _MARKERS.values())),
    "time": "[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z",
}


def _form(template: str, **parts: str) -> str:
    """The pattern of a template's lines: its fixed text, and a group for each field."""
    pieces = re.split(r"\{([a-z_]+)\}", template)
    return "".join(
        re.escape(piece) if at % 2 == 0 else parts.get(piece) or f"(?P<{piece}>{_FIELDS[piece]})"
        for at, piece in enumerate(pieces))


def _ending_in_text(template: str) -> re.Pattern[str]:
    """A line that ends with a remark, which may be empty."""
    head, found, tail = template.rpartition(" {text}")
    assert found and not tail
    return re.compile(rf"{_form(head)}(?: (?P<text>.*))?")


# The tools whose reads are named before their result, and those named after it.
_BEFORE: Final = "(?P<tool>" + "|".join(t for t, source in SOURCE_TOOLS.items() if source in _MARKERS and name_before(t, "x")) + ")"
_AFTER: Final = "(?P<tool>" + "|".join(t for t, source in SOURCE_TOOLS.items() if source in _MARKERS and not name_before(t, "x")) + ")"
_WHERE: Final = "(?:" + _form(texts.LOG_READ_WHERE, read="[0-9]+", at=f"(?:{_AT_WORDS})") + ")?"
_WHEN: Final = "(?:" + _form(texts.LOG_READ_WHEN) + ")?"
_TITLE: Final = re.compile("<summary>" + _form(texts.LOG_TITLE) + "</summary>")
_QUESTION: Final = re.compile(_form(texts.LOG_QUESTION))
_CAUSE: Final = re.compile(_form(texts.LOG_CAUSE))
_DROPPED: Final = re.compile(_form(texts.LOG_DROPPED))
_READ: Final = re.compile(_form(texts.LOG_READ, tool=_BEFORE, where=_WHERE) + " " + _form(texts.LOG_READ_END, when=_WHEN))
# A read that got no name is passed over: it leaves nothing to look at again.
_READ_NAMED_AFTER: Final = re.compile(
    _form(texts.LOG_READ_UNNAMED, tool=_AFTER, where=_WHERE) + " " + _form(texts.LOG_READ_NAMED_END, when=_WHEN))
_NOTE: Final = _ending_in_text(texts.LOG_NOTE)
_NOT_READ: Final = re.compile(_form(texts.LOG_NOT_READ))
_PLACE_READ: Final = re.compile(_form(texts.LOG_PLACE_READ))
_READ_BEFORE: Final = re.compile(_form(texts.LOG_READ_BEFORE))
_NOTED_BEFORE: Final = _ending_in_text(texts.LOG_NOTED_BEFORE)


def _at(words: str) -> Place:
    number = re.search("[0-9]+", words)
    assert number is not None
    line = int(number[0])
    return Place(line, words != texts.LINE.format(number=line))


def _block(message: str) -> tuple[int, list[str]] | None:
    """The round and the whole lines of the log that opens `message`, None when none does."""
    lines = message.replace("\r\n", "\n").lstrip("\n ").split("\n")
    title = _TITLE.fullmatch(lines[1]) if len(lines) > 3 and lines[0] == "<details>" and not lines[2] else None
    if title is None:
        return None
    body = lines[3:]
    end = body.index("") if "" in body else len(body)
    # A finished round lists its reads once more between the log's lines and the block's end.
    closed = _CLOSE_LINE in body[end + 1 :]
    return int(title["round"]), body[: end if closed else max(0, end - 1)]


def in_history(message: str) -> str:
    """An answer as a prompt of a later turn holds it: without the lines of the log that opens it, which
    are causes and remarks nothing has checked, and with the list of reads and the report. "" for a
    round that was stopped. Any other message as it is."""
    if _block(message) is None:
        return message
    body = message.replace("\r\n", "\n").lstrip("\n ").split("\n")[3:]
    rest = body[body.index("") + 1 :] if "" in body else []
    at = rest.index(_CLOSE_LINE) if _CLOSE_LINE in rest else len(rest)
    return "\n\n".join(filter(None, ("\n".join(part).strip("\n") for part in (rest[:at], rest[at + 1 :]))))


def read_log(message: str) -> Investigation | None:
    """The next round as the log that opens an assistant's message leaves it, None when the message
    holds no log or not even the whole question. Never raises for any text."""
    block = _block(message)
    if block is None:
        return None
    number, lines = block
    question = ""
    causes = {OTHER: Cause(texts.OTHER_CAUSE)}
    reads: dict[int, ReadBefore] = {}
    before: list[ReadBefore] = []
    pointers: list[Pointer] = []
    unread: dict[str, Unread] = {}
    noted = False
    for line in lines:
        if len(line) > MAX_LINE_CHARS:
            continue
        if m := _READ.fullmatch(line) or _READ_NAMED_AFTER.fullmatch(line):
            name = _plain(m["name"], NAME_CHARS)
            if _MARKERS[SOURCE_TOOLS[m["tool"]]] == m["marker"]:
                reads.setdefault(int(m["number"]), ReadBefore(m["tool"], name, m["outcome"]))
        elif (m := _NOTE.fullmatch(line)) and (read := reads.get(int(m["read"]))) and m["letter"] in causes:
            pointers.append(Pointer(_side(m["side"]), m["letter"], read.name, _at(m["at"]), _plain(m["text"] or "", 160)))
            noted = True
        elif m := _NOTED_BEFORE.fullmatch(line):
            pointers.append(Pointer(_side(m["side"]), m["letter"], _plain(m["name"], NAME_CHARS), _at(m["at"]),
                                    _plain(m["text"] or "", 160)))
        elif m := _READ_BEFORE.fullmatch(line):
            before.append(ReadBefore(m["tool"], _plain(m["name"], NAME_CHARS), m["outcome"]))
        elif m := _DROPPED.fullmatch(line):
            if m["letter"] in causes and m["letter"] != OTHER and (why := _plain(m["text"], 160)):
                causes[m["letter"]] = Cause(causes[m["letter"]].text, dropped=why)
        elif m := _CAUSE.fullmatch(line):
            if m["letter"] != OTHER and (text := _plain(m["text"], 160)):
                causes[m["letter"]] = Cause(text)
        elif m := _NOT_READ.fullmatch(line):
            place = _PLACE_READ.fullmatch(m["place"])
            found_in = _plain(m["place"], NAME_CHARS) if place is None else (
                reads[int(place["read"])].name if int(place["read"]) in reads else "")
            if found_in and exact_dataset_name(split_system(m["name"])[1]):
                unread.setdefault(m["name"], Unread(m["name"], found_in, _at(m["at"])))
        elif not question and (m := _QUESTION.fullmatch(line)):
            question = _plain(m["text"], QUESTION_CHARS)
    if not question:
        return None
    made = {(read.tool, read.name): read for read in (*before, *(reads[n] for n in sorted(reads)))}
    names = {read.name for read in reads.values()}
    return Investigation(
        question=question, round=number + 1,
        causes={letter: cause if letter == OTHER else carried(cause) for letter, cause in causes.items()},
        unread={name: one for name, one in unread.items() if name not in names},
        read_before=tuple(made.values())[-MAX_READS_BEFORE:],
        noted_before=tuple(p for p in dict.fromkeys(pointers) if p.letter in causes)[-MAX_NOTED_BEFORE:],
        round_before_noted=noted)


def _side(word: str) -> Side:
    return "for" if word == "for" else "against"
