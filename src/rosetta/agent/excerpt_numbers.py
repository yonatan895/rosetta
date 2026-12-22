# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Excerpt numbers in the answer text (docs/agent.md#excerpt-numbers), with
ANSWER_EXCERPT_NUMBERS_ENABLED: the model writes [n] after a statement, and this module decides
what the reader sees of it. A number that labels a supplied excerpt is shown as [#n]; any other
number says in words that it names none. The form has a # because a chat front end may read a
bare [n] as the n-th entry of its own source list, which is another source. Code is never touched.
Which excerpt a number names is checked; whether that excerpt supports the statement is not.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

# Reader-facing texts: the maintainer's to approve.
NOT_SUPPLIED = "not a supplied excerpt"
NUMBERS_HEADING = "**Excerpt numbers in the text** (placed by the model, not checked):"

# A marker or a code span longer than this is ordinary text, so what a stream holds is bounded.
_HOLD_MAX_CHARS = 256
_SPECIAL_RE = re.compile(r"[\[`]")
_TICKS_RE = re.compile("`+")
_NUMBERS = r"#?\d+(?:[ \t]*,[ \t]*#?\d+)*"
_MARKER_RE = re.compile(rf"\[[ \t]*{_NUMBERS}[ \t]*\]")
# What may still become a marker: the characters one is made of.
_MARKER_START_RE = re.compile(r"\[[0-9#, \t]*")
_SHOWN_RE = re.compile(rf"\[({_NUMBERS})\]")
_SHOWN_OTHER_RE = re.compile(rf"\[(\d+): {NOT_SUPPLIED}\]")
_LIST_RE = re.compile(rf"\n\n{re.escape(NUMBERS_HEADING)}(?:\n- \[{_NUMBERS}\] [^\n]*)+")
_CODE_OR_MARKER_RE = re.compile(
    rf"(```.*?(?:```|\Z)|`[^`\n]+`)|[ \t]*\[[ \t]*(?:{_NUMBERS}[ \t]*|\d+: {NOT_SUPPLIED})\]", re.DOTALL)


class ExcerptNumbers:
    """Rewrites the markers of one answer, in any split of its text: feed() returns what is
    decided, close() the rest. `cites` maps each supplied excerpt's label to its citation."""

    def __init__(self, cites: Mapping[int, str]) -> None:
        self._cites = cites
        self._held = ""
        self._fence = False
        self._used: set[int] = set()
        self.unsupplied = 0  # numbers that label no supplied excerpt

    def feed(self, text: str) -> str:
        return self._scan(text, end=False)

    def close(self) -> str:
        return self._scan("", end=True)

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
        while (special := _SPECIAL_RE.search(source, at)) is not None:
            start = special.start()
            out.append(source[at:start])
            step = self._ticks(source, start, end) if source[start] == "`" else self._marker(source, start, end)
            if step is None:
                self._held = source[start:]
                return "".join(out)
            shown, at = step
            out.append(shown)
        out.append(source[at:])
        return "".join(out)

    def _ticks(self, source: str, start: int, end: bool) -> tuple[str, int] | None:
        """(text, next position) of a run of backticks: a fence edge, a whole code span, or the
        run itself; None while that is open."""
        run = _TICKS_RE.match(source, start)
        assert run is not None
        if run.end() == len(source) and not end:
            return None
        if len(run[0]) >= 3:
            self._fence = not self._fence
        elif not self._fence:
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
        if self._fence:
            return "[", start + 1
        limit = start + _HOLD_MAX_CHARS
        marker = _MARKER_RE.match(source, start, limit)
        if marker is None:
            begun = _MARKER_START_RE.match(source, start, limit)
            assert begun is not None
            if begun.end() == len(source) and len(source) < limit and not end:
                return None
            return "[", start + 1
        supplied: list[int] = []
        parts: list[str] = []
        for digits in re.findall(r"\d+", marker[0]):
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
        return " ".join(parts), marker.end()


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
