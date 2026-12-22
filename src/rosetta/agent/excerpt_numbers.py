# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Excerpt numbers in the answer text (docs/agent.md#excerpt-numbers): what a reader sees of the
[n] a model writes. Open WebUI reads a bare [n] as the n-th entry of its own source list, which is
another source than excerpt n, or shows nothing where the list is shorter; [#n] it leaves as text.
`PlainNumbers` changes, in every chat answer, only the forms Open WebUI reads that way. With
ANSWER_EXCERPT_NUMBERS_ENABLED the model is asked for the numbers, and `ExcerptNumbers` also says
in words that a number names no supplied excerpt, and lists what the others name. Code is never
touched: what is code has one owner here, `_Blocks` for fences and indented blocks and `_ticks` for
inline spans, whether the text is a stream, a finished answer or an earlier one. Which excerpt a
number names is checked; whether that excerpt supports the statement is not.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping

# Reader-facing texts: the maintainer's to approve.
NOT_SUPPLIED = "not a supplied excerpt"
NUMBERS_HEADING = "**Excerpt numbers in the text** (placed by the model, not checked):"

# A marker or a code span longer than this is ordinary text, so what a stream holds is bounded.
_HOLD_MAX_CHARS = 256
_SPECIAL_RE = re.compile(r"[\[`]")
_TICKS_RE = re.compile("`+")
_NUMBERS = r"#?[0-9]+(?:[ \t]*,[ \t]*#?[0-9]+)*"
_MARKER_RE = re.compile(rf"\[[ \t]*{_NUMBERS}[ \t]*\]")
# What may still become a marker: the characters one is made of.
_MARKER_START_RE = re.compile(r"\[[0-9#, \t]*")
# The bare form that Open WebUI's citation tokenizer links (images/openwebui, v0.13.4), one bracket
# of it, and what may still become one. JavaScript's \s also holds the byte order mark. Its suffix
# may hold a [, which none written here does: every [ would then read on over the next ones.
_BLANK = r"\s" + chr(0xFEFF)
_ITEM = rf"[0-9]+(?:#[^,\[\]{_BLANK}]+)?"
_GAP = rf",[{_BLANK}]*"
_LINKED_RE = re.compile(rf"\[{_ITEM}(?:{_GAP}{_ITEM})*\]")
_LINKED_START_RE = re.compile(rf"\[(?:{_ITEM}(?:{_GAP}{_ITEM})*(?:#|{_GAP})?)?")
_NUMBER_RE = re.compile(_ITEM)
# The same as `PlainNumbers` and `ExcerptNumbers` show it.
_SHOWN_AGAIN_RE = re.compile(rf"\[(?: |#)?{_ITEM}(?:{_GAP}#?{_ITEM})*\]")
_SHOWN_MARK_RE = re.compile(rf"(\[|{_GAP})#|(?<=\[) ")
# A name directly before the bracket makes it an index: TBL[3], @VAR[3].
_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_$@#")
_SHOWN_OTHER_RE = re.compile(rf"\[([0-9]+): {NOT_SUPPLIED}\]")
_ANY_SHOWN_RE = re.compile(rf"\[[ \t]*(?:{_NUMBERS}[ \t]*|[0-9]+: {NOT_SUPPLIED})\]")
_LIST_RE = re.compile(rf"\n\n{re.escape(NUMBERS_HEADING)}(?:\n- \[{_NUMBERS}\] [^\n]*)+")
# The digits of a marker between the two steps of `finished`: decimal digits, so that a reader of
# list markers takes the line as before, of a script no model output here is written in.
_STAND_INS = "".join(chr(0x1E950 + n) for n in range(10))
_STAND_IN_RE = re.compile(rf"\[[#, \t]*[{_STAND_INS}][{_STAND_INS}#, \t]*\]")
_LINKED_STAND_INS_RE = re.compile(f"(?:{_LINKED_RE.pattern.replace('0-9', _STAND_INS)})+")
_AS_DIGITS = str.maketrans(_STAND_INS, "0123456789")
_TO_STAND_INS = str.maketrans("0123456789", _STAND_INS)

# CommonMark's block marks, on a line whose tabs are blanks. A line is known by its first characters.
_LINE_MAX_CHARS = 256
_QUOTE_RE = re.compile(r" {0,3}> ?")
_ITEM_RE = re.compile(r"( {0,3}(?:[-+*]|([0-9]{1,9})[.)]))( +|$)")
_FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)", re.DOTALL)
_RULE_RE = re.compile(r" {0,3}([-*_])(?: *\1){2,} *")
_HEADING_RE = re.compile(r" {0,3}#{1,6}(?: .*)?")
_UNDERLINE_RE = re.compile(r" {0,3}(?:=+|-+) *")


class _Blocks:
    """Which lines of a text, read in pieces, are code by CommonMark's block rules: in a fence, on
    the line that opens one, or indented by four or more with no paragraph going on. A fence ends
    at its closing line or with the list item or quote it stands in. A line whose marks alone are
    longer than `_LINE_MAX_CHARS` cannot be told and counts as code."""

    def __init__(self) -> None:
        self._line = ""  # the first characters of the current line
        self._tick_after = False  # a backtick stands after those
        self._open: list[int] = []  # the open containers: a quote as 0, a list item as its width
        self._fence = ""  # the run that opened the fence
        self._paragraph = False

    def add(self, text: str) -> None:
        first, *lines = text.split("\n")
        self._add(first)
        for line in lines:
            self._read(end=True)
            self._line, self._tick_after = "", False
            self._add(line)

    def _add(self, part: str) -> None:
        room = _LINE_MAX_CHARS - len(self._line)
        self._line += part[:room]
        self._tick_after = self._tick_after or "`" in part[room:]

    def code(self) -> bool:
        """Whether what comes next on the current line, which is no blank, is code."""
        return self._read(end=False)

    def _read(self, *, end: bool) -> bool:
        """Whether the line so far is code; at its `end`, the next line starts from it."""
        line = self._line.rstrip("\r").expandtabs(4)
        text = line if end else line + "x"
        depth = at = 0
        for width in self._open:
            if width == 0:
                quote = _QUOTE_RE.match(text, at)
                if quote is None:
                    break
                at = quote.end()
            elif text[at:].strip():
                if text[at:at + width].strip():
                    break
                at += width
            depth += 1
        opened, fence, paragraph = self._open[:depth], self._fence, self._paragraph
        rest = text[at:]
        if depth < len(self._open):
            fence = ""
        code = bool(fence)
        if fence:
            closing = _FENCE_RE.fullmatch(rest)
            if closing is not None and closing[1].startswith(fence) and not closing[2].strip():
                fence = "" if len(self._line) < _LINE_MAX_CHARS else fence
            paragraph = False
        else:
            lazy = paragraph and depth < len(self._open)
            inside = paragraph and not lazy
            while True:
                if not rest.strip():
                    paragraph = lazy = False
                    break
                if rest.startswith("    "):
                    code = not paragraph
                    break
                quote, item = _QUOTE_RE.match(rest), _ITEM_RE.match(rest)
                if quote is not None:
                    opened, rest = [*opened, 0], rest[quote.end():]
                elif item is not None and not _RULE_RE.fullmatch(rest) and not (
                        inside and (not rest[item.end():].strip() or item[2] not in (None, "1"))):
                    # Five blanks or more after the mark, or none of the text: one belongs to it.
                    blanks = len(item[3]) if len(item[3]) < 5 and rest[item.end():].strip() else 1
                    opened, rest = [*opened, len(item[1]) + blanks], rest[len(item[1]) + blanks:]
                else:
                    break
                paragraph = lazy = inside = False
            opening = _FENCE_RE.fullmatch(rest)
            if not code and opening is not None and (
                    opening[1][0] == "~" or not ("`" in opening[2] or self._tick_after)):
                code, fence, paragraph, lazy = True, opening[1], False, False
            elif rest.strip() and not code:
                paragraph = not (_HEADING_RE.fullmatch(rest) or _RULE_RE.fullmatch(rest)
                                 or (inside and _UNDERLINE_RE.fullmatch(rest)))
                lazy = lazy and paragraph
            if lazy:
                opened = self._open
        if end:
            self._open, self._fence, self._paragraph = opened, fence, paragraph
        elif len(self._line) == _LINE_MAX_CHARS and not self._line.strip(" \t>-+*.)0123456789"):
            return True
        return code


class ExcerptNumbers:
    """Rewrites the markers of one answer, in any split of its text: feed() returns what is
    decided, close() the rest. `cites` maps each supplied excerpt's label to its citation."""

    _MARKER = _MARKER_RE
    _BEGUN = _MARKER_START_RE
    _MAX_CHARS = _HOLD_MAX_CHARS
    _TOO_LONG = "["  # the bracket of a marker too long to be read as one

    def __init__(self, cites: Mapping[int, str], *, only_mark: bool = False) -> None:
        self._cites = cites
        self._only_mark = only_mark  # give each marker's digits their stand-ins, nothing else
        self._held = ""
        self._blocks = _Blocks()
        self._long_run = False  # the run of backticks at the end was decided before its own end
        self._index = False  # a name stands directly before the next character
        self._used: set[int] = set()
        self.unsupplied = 0  # numbers that label no supplied excerpt

    def feed(self, text: str) -> str:
        return self._scan(text, end=False)

    def close(self) -> str:
        return self._scan("", end=True)

    def whole(self, text: str) -> str:
        return self._scan(text, end=True)

    def finished(self, content: str, body: str, body_of: Callable[[str], str]) -> str:
        """`body`, which `body_of` reads from the model's whole text, with the numbers a stream
        of that text shows. Which markers stand in code is decided in the whole text: `body` may
        have lost the fence around a block it keeps."""
        marked = type(self)(self._cites, only_mark=True).whole(content)
        if marked == content:
            return body
        marked_body = body_of(marked)
        if marked_body.translate(_AS_DIGITS) != body:
            marked_body = type(self)(self._cites, only_mark=True).whole(body)
        return self._unmarked(marked_body)

    def _unmarked(self, text: str) -> str:
        return _STAND_IN_RE.sub(lambda m: self._show(m[0], index=False), text)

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
            at = len(source) - len(source.lstrip("`"))
            out.append(self._passed(source[:at]))
            self._long_run = at == len(source)
        while (special := _SPECIAL_RE.search(source, at)) is not None:
            start = special.start()
            out.append(self._passed(source[at:start]))
            index = self._index
            step = self._marker(source, start, end) if source[start] == "[" else self._ticks(source, start, end)
            if step is None:
                self._held = source[start:]
                return "".join(out)
            shown, at = step
            if not shown:  # taken out, with the blanks before it
                while out and not (last := out.pop().rstrip(" \t")):
                    pass
                out.append(last)
            self._passed(source[start:at])  # the block rules read what was written, not what is shown
            out.append(shown)
            if source[start] == "[" and at > start + 1:
                self._index = index  # TBL[1][2]: the second bracket is an index too
        out.append(self._passed(source[at:]))
        return "".join(out)

    def _passed(self, text: str) -> str:
        self._blocks.add(text)
        if text:
            self._index = text[-1] in _NAME_CHARS
        return text

    def _ticks(self, source: str, start: int, end: bool) -> tuple[str, int] | None:
        """(text, next position) of a run of backticks: a whole code span, or the run itself; None
        while that is open."""
        run = _TICKS_RE.match(source, start)
        assert run is not None
        if run.end() == len(source) and not end:
            if len(run[0]) < _HOLD_MAX_CHARS:
                return None
            self._long_run = True
        if len(run[0]) < _HOLD_MAX_CHARS and not self._blocks.code():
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
        limit = start + self._MAX_CHARS
        marker = self._MARKER.match(source, start, limit)
        if marker is None:
            begun = self._BEGUN.match(source, start, limit)
            assert begun is not None
            if begun.end() == len(source) and len(source) < limit and not end:
                return None
            too_long = begun.end() == limit and not self._blocks.code()
            return self._TOO_LONG if too_long else "[", start + 1
        if self._blocks.code():
            return marker[0], marker.end()
        if self._only_mark:
            return marker[0].translate(_TO_STAND_INS), marker.end()
        return self._show(marker[0], index=self._index), marker.end()

    def _show(self, marker: str, *, index: bool) -> str:
        """The shown form of a marker; `index`: a name stands directly before it."""
        supplied: list[int] = []
        parts: list[str] = []
        for digits in re.findall(r"[0-9]+", marker.translate(_AS_DIGITS)):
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


class _WithoutNumbers(ExcerptNumbers):
    """Takes every shown marker out."""

    _MARKER = _ANY_SHOWN_RE

    def _show(self, marker: str, *, index: bool) -> str:
        return ""


class PlainNumbers(ExcerptNumbers):
    """What a chat reader sees with the key off: the model was not asked for numbers, so nothing is
    explained, listed or counted, and only a form Open WebUI would link changes. A number that
    labels a supplied excerpt gets its #; a bracket with none of those, or an index, gets a blank
    at its start, which ends the link and leaves the numbers as they are: [ 9], TBL[ 3]."""

    _MARKER = _LINKED_RE
    _BEGUN = _LINKED_START_RE
    _TOO_LONG = "[ "

    def _show(self, marker: str, *, index: bool) -> str:
        def number(match: re.Match[str]) -> str:
            digits = match[0]
            labels = not index and digits.isdecimal() and len(digits) <= 9 and int(digits) in self._cites
            return f"#{digits}" if labels else digits

        shown = _NUMBER_RE.sub(number, marker)
        return shown if "#" in _NUMBER_RE.sub("", shown) else f"[ {marker[1:]}"

    def _unmarked(self, text: str) -> str:
        def brackets(match: re.Match[str]) -> str:
            index = text[match.start() - 1:match.start()] in _NAME_CHARS
            return _LINKED_RE.sub(lambda m: self._show(m[0], index=index), match[0].translate(_AS_DIGITS))

        return _LINKED_STAND_INS_RE.sub(brackets, text)


class _AsWritten(ExcerptNumbers):
    """The model's bare form back from the shown one, which is up to half as long again. A list of
    numbers over the bound keeps its blank."""

    _MARKER = _SHOWN_AGAIN_RE
    _MAX_CHARS = _HOLD_MAX_CHARS * 3 // 2

    def _show(self, marker: str, *, index: bool) -> str:
        return _SHOWN_MARK_RE.sub(r"\1", marker)


def _shown(numbers: Iterable[int]) -> str:
    return "[" + ", ".join(f"#{number}" for number in numbers) + "]"


def numbers_text(lines: Iterable[str]) -> str:
    """The list of a chat answer, after its text and before the currency lines and the
    validated citations, which it never enters."""
    body = "\n".join(lines)
    return f"\n\n{NUMBERS_HEADING}\n{body}" if body else ""


def without_numbers(text: str) -> str:
    """An earlier answer as history: numbers label the excerpts of one request only, so an old
    one would name another excerpt of this one. Code is kept. A text of numbers alone leaves "",
    which no message may hold."""
    left = _WithoutNumbers({}).whole(_LIST_RE.sub("", text))
    return left if left.strip() else ""


def bare_numbers(shown: str) -> str:
    """Shown text with the numbers as the model wrote them: an earlier answer enters a prompt as
    it did before they were shown differently, and gives the model no [#n] to copy."""
    return _AsWritten({}).whole(shown)


def as_written(shown: str) -> str:
    """The model's own markers back from shown text, for a reader that parses it again."""
    return bare_numbers(_SHOWN_OTHER_RE.sub(r"[\1]", _LIST_RE.sub("", shown)))
