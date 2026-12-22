# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Excerpt numbers in the answer text (docs/agent.md#excerpt-numbers), with
ANSWER_EXCERPT_NUMBERS_ENABLED: the model writes [n] after a statement, and this module decides
what the reader sees of it. A number that labels a supplied excerpt is shown as [#n]; any other
number says in words that it names none. The form has a # because a chat front end may read a
bare [n] as the n-th entry of its own source list, which is another source. Backtick code and
fenced code (backticks or tildes) are never touched. Which excerpt a number names is checked;
whether that excerpt supports the statement is not.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping

# Reader-facing texts: the maintainer's to approve.
NOT_SUPPLIED = "not a supplied excerpt"
NUMBERS_HEADING = "**Excerpt numbers in the text** (placed by the model, not checked):"

# A marker or a code span longer than this is ordinary text, so what a stream holds is bounded.
_HOLD_MAX_CHARS = 256
_SPECIAL_RE = re.compile(r"[\[`~]")
_TICKS_RE = re.compile("`+")
_RUN_RE = re.compile("`+|~+")
_NUMBERS = r"#?\d+(?:[ \t]*,[ \t]*#?\d+)*"
_MARKER_RE = re.compile(rf"\[[ \t]*{_NUMBERS}[ \t]*\]")
# What may still become a marker: the characters one is made of.
_MARKER_START_RE = re.compile(r"\[[0-9#, \t]*")
_SHOWN_RE = re.compile(rf"\[({_NUMBERS})\]")
_SHOWN_OTHER_RE = re.compile(rf"\[(\d+): {NOT_SUPPLIED}\]")
_LIST_RE = re.compile(rf"\n\n{re.escape(NUMBERS_HEADING)}(?:\n- \[{_NUMBERS}\] [^\n]*)+")
# A marker's leading blanks match from the first blank of their run only: from any of them, a long
# run would cost the square of its length.
_CODE_OR_MARKER_RE = re.compile(
    r"((?P<ticks>`{3,16}).*?(?:(?P=ticks)|\Z)|`[^`\n]+`|^[ \t>]*~~~.*?(?:~~~|\Z))"
    rf"|(?<![ \t])[ \t]*\[[ \t]*(?:{_NUMBERS}[ \t]*|\d+: {NOT_SUPPLIED})\]", re.DOTALL | re.MULTILINE)
# The digits of a marker between the two steps of `finished`: decimal digits, so that a reader of
# list markers takes the line as before, of a script no model output here is written in.
_STAND_INS = "".join(chr(0x1E950 + n) for n in range(10))
_STAND_IN_RE = re.compile(rf"\[[#, \t]*[{_STAND_INS}][{_STAND_INS}#, \t]*\]")
_AS_DIGITS = str.maketrans(_STAND_INS, "0123456789")


class ExcerptNumbers:
    """Rewrites the markers of one answer, in any split of its text: feed() returns what is
    decided, close() the rest. `cites` maps each supplied excerpt's label to its citation."""

    def __init__(self, cites: Mapping[int, str]) -> None:
        self._cites = cites
        self._held = ""
        self._fence: tuple[str, int] | None = None  # the open fence's character and length
        self._long_run = ""  # the character of a run that was decided before its end
        self._line_blank = True  # nothing but blanks and quote marks on this line so far
        self._used: set[int] = set()
        self.unsupplied = 0  # numbers that label no supplied excerpt

    def feed(self, text: str) -> str:
        return self._scan(text, end=False)

    def close(self) -> str:
        return self._scan("", end=True)

    def finished(self, content: str, body: str, body_of: Callable[[str], str]) -> str:
        """`body`, which `body_of` reads from the model's whole text, with the numbers a stream
        of that text shows. Which markers stand in code is decided in the whole text: `body` may
        have lost the fence around a block it keeps."""
        marked = _marked(content)
        if marked == content:
            return body
        marked_body = body_of(marked)
        if marked_body.translate(_AS_DIGITS) != body:
            marked_body = _marked(body)
        return _STAND_IN_RE.sub(lambda m: self._show(m[0]), marked_body)

    def lines(self) -> tuple[str, ...]:
        """One line per citation the shown numbers name, in number order."""
        by_cite: dict[str, list[int]] = {}
        for number in sorted(self._used):
            by_cite.setdefault(self._cites[number], []).append(number)
        return tuple(f"- {_shown(numbers)} {cite}" for cite, numbers in by_cite.items())

    def _scan(self, text: str, *, end: bool) -> str:
        source, self._held = self._held + text, ""
        out: list[str] = []
        at = 0
        if self._long_run and source:
            at = len(source) - len(source.lstrip(self._long_run))
            out.append(source[:at])
            if at < len(source):
                self._long_run = ""
        while (special := _SPECIAL_RE.search(source, at)) is not None:
            start = special.start()
            out.append(self._passed(source[at:start]))
            step = self._marker(source, start, end) if source[start] == "[" else self._run(source, start, end)
            if step is None:
                self._held = source[start:]
                return "".join(out)
            shown, at = step
            out.append(self._passed(shown))
        out.append(self._passed(source[at:]))
        return "".join(out)

    def _passed(self, text: str) -> str:
        _, line_end, last = text.rpartition("\n")
        self._line_blank = (bool(line_end) or self._line_blank) and not last.strip(" \t>")
        return text

    def _run(self, source: str, start: int, end: bool) -> tuple[str, int] | None:
        """(text, next position) of a run of backticks or tildes: a fence edge, a whole code span,
        or the run itself; None while that is open. Tildes fence only at the start of a line; a
        fence ends at a run of its character that is no shorter."""
        run = _RUN_RE.match(source, start)
        assert run is not None
        char, size = run[0][0], min(len(run[0]), _HOLD_MAX_CHARS)
        if char == "~" and not self._line_blank:
            return run[0], run.end()
        if run.end() == len(source) and not end:
            if size < _HOLD_MAX_CHARS:
                return None
            self._long_run = char
        if self._fence is not None:
            if char == self._fence[0] and size >= self._fence[1]:
                self._fence = None
        elif size >= 3:
            self._fence = (char, size)
        elif char == "`":
            limit = run.end() + _HOLD_MAX_CHARS
            line_end = source.find("\n", run.end(), limit)
            stop = line_end if line_end >= 0 else min(limit, len(source))
            for closing in _TICKS_RE.finditer(source, run.end(), stop):
                if closing.end() == len(source) and not end:
                    return None
                if len(closing[0]) == len(run[0]):
                    return source[start:closing.end()], closing.end()
            if line_end < 0 and len(source) < limit and not end:
                return None
        return run[0], run.end()

    def _marker(self, source: str, start: int, end: bool) -> tuple[str, int] | None:
        if self._fence is not None:
            return "[", start + 1
        limit = start + _HOLD_MAX_CHARS
        marker = _MARKER_RE.match(source, start, limit)
        if marker is None:
            begun = _MARKER_START_RE.match(source, start, limit)
            assert begun is not None
            if begun.end() == len(source) and len(source) < limit and not end:
                return None
            return "[", start + 1
        return self._show(marker[0]), marker.end()

    def _show(self, marker: str) -> str:
        supplied: list[int] = []
        parts: list[str] = []
        for written in re.findall(r"\d+", marker):
            digits = "".join(str(int(digit)) for digit in written)
            # A longer run labels nothing and is never read as an integer.
            number = int(digits) if len(digits) <= 9 else -1
            if number in self._cites:
                supplied.append(number)
            else:
                self.unsupplied += 1
                parts.append(f"[{digits}: {NOT_SUPPLIED}]")
        if supplied:
            self._used.update(supplied)
            parts.insert(0, _shown(supplied))
        return " ".join(parts)


class _Marked(ExcerptNumbers):
    """The same reader, which only gives each marker's digits their stand-ins."""

    def _show(self, marker: str) -> str:
        return re.sub(r"\d", lambda digit: _STAND_INS[int(digit[0])], marker)


def _marked(text: str) -> str:
    reader = _Marked({})
    return reader.feed(text) + reader.close()


def _shown(numbers: Iterable[int]) -> str:
    return "[" + ", ".join(f"#{number}" for number in numbers) + "]"


def numbers_text(lines: Iterable[str]) -> str:
    """The list of a chat answer, after its text and before the currency lines and the
    validated citations, which it never enters."""
    body = "\n".join(lines)
    return f"\n\n{NUMBERS_HEADING}\n{body}" if body else ""


def without_numbers(text: str) -> str:
    """An earlier answer as history: numbers label the excerpts of one request only, so an old
    one would name another excerpt of this one. Code is kept."""
    return _CODE_OR_MARKER_RE.sub(lambda m: m[1] or "", _LIST_RE.sub("", text))


def as_written(shown: str) -> str:
    """The model's own markers back from shown text, for a reader that parses it again."""
    text = _SHOWN_OTHER_RE.sub(r"[\1]", _LIST_RE.sub("", shown))
    return _SHOWN_RE.sub(lambda m: m[0].replace("#", ""), text)
