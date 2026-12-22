# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Excerpt numbers in the answer text (docs/agent.md#excerpt-numbers): what a reader sees of the
[n] a model writes. Open WebUI reads a bare [n] as the n-th entry of its own source list, which is
another source than excerpt n, or shows nothing where the list is shorter; [#n] it leaves as text.
`References` is the one rule for which [n] is a reference. The marker's own position decides, so
that a wrong guess about what is code does no harm: an index, as in TBL[1], is never a reference,
wherever it stands. `PlainNumbers` shows references in every chat answer. With
ANSWER_EXCERPT_NUMBERS_ENABLED the model is asked for the numbers, and `ExcerptNumbers` also says
in words that a number names no supplied excerpt, and lists what the others name. Which excerpt a
number names is checked; whether that excerpt supports the statement is not.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping

# Reader-facing texts: the maintainer's to approve.
NOT_SUPPLIED = "not a supplied excerpt"
NUMBERS_HEADING = "**Excerpt numbers in the text** (placed by the model, not checked):"

# [n] or [n, m], at most 16 numbers of at most nine digits, so what a stream holds back is bounded.
_MARKER_RE = re.compile(r"\[[0-9]{1,9}(?:,[ \t]?[0-9]{1,9}){0,15}\]")
_MARKER_START_RE = re.compile(r"\[[0-9, \t]{0,175}")
_TOKEN_RE = re.compile(r"\n|`+|~+|\[|[^\n`~\[]+")
_LEAD_RE = re.compile(r"[ \t>]*")
# The shown forms. The model's own [#n] in such a place is read as one too.
_SHOWN_RE = re.compile(r"(?<![^\s(\]])\[#[0-9]{1,9}(?:,[ \t]?#[0-9]{1,9}){0,15}\]")
_SHOWN_OTHER_RE = re.compile(rf"\[([0-9]{{1,9}}): {NOT_SUPPLIED}\]")
_NUMBERS = r"#?[0-9]+(?:,[ \t]?#?[0-9]+)*"
_LIST_RE = re.compile(rf"\n\n{re.escape(NUMBERS_HEADING)}(?:\n- \[{_NUMBERS}\] [^\n]*)+")
# The digits of a reference between the two steps of `finished`: decimal digits, so that a reader
# of list markers takes the line as before, of a script no model output here is written in.
_STAND_INS = "".join(chr(0x1E950 + n) for n in range(10))
_STAND_IN_RE = re.compile(rf"\[[{_STAND_INS}][{_STAND_INS}, \t]*\]")
_AS_DIGITS = str.maketrans(_STAND_INS, "0123456789")
_TO_STAND_INS = str.maketrans("0123456789", _STAND_INS)
_TAKEN_OUT = chr(0xE000)  # a private-use character, only between the two steps of `without_numbers`


class References:
    """Gives each reference of a text to `show` and leaves everything else as written, in one pass
    over any split of the text: feed() returns what is decided, close() the rest.

    A reference stands at the start of a line, after a blank, after an opening bracket that itself
    follows one of these, or directly after another reference; not after an equals sign and a blank.
    Beside that, a coarse guard leaves whole stretches as written: a line indented by four or more,
    from a run of three or more backticks or tildes, whatever stands before it, to a line of its
    closing run, and from a shorter run of backticks to the next of its length or the line's end."""

    def __init__(self, show: Callable[[str], str]) -> None:
        self._show_reference = show
        self._held = ""
        self._run = ("", 0)  # the run of backticks or tildes that ends the text so far
        self._fence = ("", 0)  # the run that opened the fence
        self._new_line()

    def _new_line(self) -> None:
        self._opened_here = False  # the fence opened on this line
        self._closing = False  # this line held nothing but the closing run
        self._span = 0  # the length of the run that opened an inline span
        self._lead = True  # nothing but blanks and quote marks so far
        self._indent = 0
        self._last = ("\n", "\n")  # the last two characters
        self._equals = False  # the last character that is no blank is an equals sign
        self._after_reference = False

    def feed(self, text: str) -> str:
        return self._scan(text, end=False)

    def close(self) -> str:
        return self._scan("", end=True)

    def whole(self, text: str) -> str:
        return self._scan(text, end=True)

    def _scan(self, text: str, *, end: bool) -> str:
        source, self._held = self._held + text, ""
        out: list[str] = []
        at = 0
        while (token := _TOKEN_RE.match(source, at)) is not None:
            piece, at = token[0], token.end()
            if piece[0] in "`~":
                if self._run[0] != piece[0]:
                    self._end_run()
                self._run = (piece[0], self._run[1] + len(piece))
                self._last = (piece[0], piece[0])
                self._after_reference = self._equals = False
            elif piece == "\n":
                self._end_run()
                if self._closing:
                    self._fence = ("", 0)
                self._new_line()
            elif piece == "[":
                self._end_run()
                marker = _MARKER_RE.match(source, token.start())
                if marker is None and not end:
                    begun = _MARKER_START_RE.match(source, token.start())
                    if begun is not None and begun.end() == len(source):
                        self._held = source[token.start():]
                        break
                if marker is not None:
                    at = marker.end()
                    piece = marker[0]
                    if self._reference():
                        piece = self._show_reference(piece)
                        self._passed("]")
                        self._after_reference = True
                    else:
                        self._passed("]")
                else:
                    self._passed(piece)
            else:
                self._end_run()
                self._passed(piece)
            out.append(piece)
        return "".join(out)

    def _reference(self) -> bool:
        if self._fence[1] or self._span or self._indent >= 4 or self._equals:
            return False
        before, last = self._last
        return self._after_reference or last.isspace() or (last == "(" and before.isspace())

    def _passed(self, text: str) -> None:
        if self._lead:
            lead = _LEAD_RE.match(text)
            assert lead is not None
            blanks = lead[0].rpartition(">")
            self._indent = (0 if blanks[1] else self._indent) + len(blanks[2]) + 3 * blanks[2].count("\t")
            self._lead = lead.end() == len(text)
        ink = text.rstrip()
        if ink:
            self._closing = False
            self._equals = ink[-1] == "="
        self._last = (text[-2] if len(text) > 1 else self._last[1], text[-1])
        self._after_reference = False

    def _end_run(self) -> None:
        """Takes the run of backticks or tildes that has just ended into account."""
        (mark, length), self._run = self._run, ("", 0)
        if not length:
            return
        lead, self._lead = self._lead, False
        self._closing = False
        if self._fence[1]:
            if not self._opened_here:
                self._closing = lead and mark == self._fence[0] and length >= self._fence[1]
            elif mark == "`" and (mark, length) == self._fence:
                self._fence = ("", 0)  # a span on one line
        elif length >= 3:
            self._fence, self._opened_here = (mark, length), True
        elif mark == "`":
            self._span = 0 if self._span == length else self._span or length


class ExcerptNumbers(References):
    """What a reader sees of the references of one answer with the key on. `cites` maps each
    supplied excerpt's label to its citation."""

    def __init__(self, cites: Mapping[int, str]) -> None:
        super().__init__(self._show)
        self._cites = cites
        self._used: set[int] = set()
        self.unsupplied = 0  # numbers that label no supplied excerpt

    def finished(self, content: str, body: str, body_of: Callable[[str], str]) -> str:
        """`body`, which `body_of` reads from the model's whole text, as a stream of that text shows
        it: what is a reference is decided in the whole text, whose fences `body` may have lost."""
        marked = References(lambda marker: marker.translate(_TO_STAND_INS)).whole(content)
        if marked == content:
            return body
        marked_body = body_of(marked)
        if marked_body.translate(_AS_DIGITS) != body:
            return self.whole(body)
        return _STAND_IN_RE.sub(lambda m: self._show(m[0].translate(_AS_DIGITS)), marked_body)

    def lines(self) -> tuple[str, ...]:
        """One line per citation the shown numbers name, in number order."""
        by_cite: dict[str, list[int]] = {}
        for number in sorted(self._used):
            by_cite.setdefault(self._cites[number], []).append(number)
        return tuple(f"- {_shown(numbers)} {cite}" for cite, numbers in by_cite.items())

    def _show(self, marker: str) -> str:
        numbers = [int(digits) for digits in re.findall("[0-9]+", marker)]
        supplied = [number for number in numbers if number in self._cites]
        other = [number for number in numbers if number not in self._cites]
        self._used.update(supplied)
        self.unsupplied += len(other)
        return " ".join([_shown(supplied)] * bool(supplied) + [f"[{number}: {NOT_SUPPLIED}]" for number in other])


class PlainNumbers(ExcerptNumbers):
    """What a chat reader sees with the key off: the model was not asked for numbers, so nothing is
    explained, listed or counted. A reference whose every number labels a supplied excerpt gets its
    #; any other marker stays as written, also where Open WebUI makes a link of it."""

    def _show(self, marker: str) -> str:
        if all(int(digits) in self._cites for digits in re.findall("[0-9]+", marker)):
            return re.sub("([0-9]+)", r"#\1", marker)
        return marker


def _shown(numbers: Iterable[int]) -> str:
    return "[" + ", ".join(f"#{number}" for number in numbers) + "]"


def numbers_text(lines: Iterable[str]) -> str:
    """The list of a chat answer, after its text and before the currency lines and the
    validated citations, which it never enters."""
    body = "\n".join(lines)
    return f"\n\n{NUMBERS_HEADING}\n{body}" if body else ""


def bare_numbers(shown: str) -> str:
    """Shown text with the numbers as the model wrote them: an earlier answer enters a prompt as
    it did before they were shown differently, and gives the model no [#n] to copy."""
    return _SHOWN_RE.sub(lambda m: m[0].replace("#", ""), shown)


def as_written(shown: str) -> str:
    """The model's own markers back from shown text, for a reader that parses it again."""
    return bare_numbers(_SHOWN_OTHER_RE.sub(r"[\1]", _LIST_RE.sub("", shown)))


def without_numbers(text: str) -> str:
    """An earlier answer as history with the key on: numbers label the excerpts of one request
    only, so an old one would name another excerpt of this one. Everything but a reference is kept.
    A text of numbers alone leaves "", which no message may hold."""
    left = References(lambda marker: _TAKEN_OUT).whole(as_written(text))
    left = re.sub(f"[ \t]?{_TAKEN_OUT}", "", left)
    return left if left.strip() else ""
