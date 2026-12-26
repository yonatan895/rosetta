"""A proposal as it is written in a chat, and shown for a yes (ADR-0028).

One form for both: what was shown can be copied, changed and sent again. `read` finds in what `write` made the same request and the same
tests, so nothing of them can be agreed to that the text does not show.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field

from rosetta.coding_loop.agreement import (
    HELD_BACK,
    TESTS_BEGIN,
    AgreedTest,
    Agreement,
    NotCompared,
    NotUsable,
)

# A yes in words alone, in English or Hebrew. It agrees to nothing, because it does not say to what: the answer is the line that does.
YES = re.compile(
    r"\W*(?:(?:yes|yep|sure|fine|correct|approved|(?:i )?agreed?|ok|okay|go(?: ahead)?|start(?: it)?|do it|looks good|please|"
    r"כן|מאשרת?|מסכים|מסכימה|בסדר|אוקיי?|קדימה|בבקשה)\b\W*)+", re.IGNORECASE)
_TESTS = "tests:"
_TESTS_RE = re.compile(TESTS_BEGIN, re.IGNORECASE)
# Two usable tests, for a person and for a model that writes some.
EXAMPLE = ("test three numbers", "input:", "|1", "|2", "|3", "output:", "|6",
           "test a word that is no number, held back", "argument: SUM", "input:", "|4", "|x", "output:", "|line 2 is no number",
           "return code: 8")
_TEST_RE = re.compile(rf"test +(?P<name>[^,:()]+?)(?P<held>[ ,:(-]+{HELD_BACK}\)?)? *:?", re.IGNORECASE)
_HELD_BACK_RE = re.compile(HELD_BACK, re.IGNORECASE)
_LINES_RE = re.compile(r"(?P<what>input|output) *:(?P<none> *none)?", re.IGNORECASE)
_ARGUMENT_RE = re.compile(r"argument *: *(?P<argument>.*)", re.IGNORECASE)
_CODE_RE = re.compile(r"return code *: *(?P<code>[0-9]{1,4})", re.IGNORECASE)
_STARTS_RE = re.compile(r"starts *: *(?P<start>\w+)", re.IGNORECASE)
_NOT_COMPARED_RE = re.compile(r"not compared *: *columns? (?P<first>[0-9]{1,4})(?: to (?P<last>[0-9]{1,4}))? of (?:every line|line (?P<line>[0-9]{1,4}))",
                              re.IGNORECASE)
_FENCE_RE = re.compile(r" *(?:`{3,}|~{3,}) *\w* *")


def order(language: str, system: str) -> str:
    """The line that a proposal begins with."""
    return f"new {language} program on {system}"


def write(agreement: Agreement) -> list[str]:
    return [order(agreement.language, agreement.system), *agreement.request.split("\n"), _TESTS,
            *(line for test in agreement.tests for line in written(test))]


def written(test: AgreedTest, start: str = "") -> list[str]:
    """The lines of one test. `start` is the file that it starts, where a goal has several."""
    lines = [f"test {test.name}" + ("" if test.shown else ", held back"), *([f"starts: {start}"] if start else [])]
    if test.argument:
        lines.append(f"argument: {test.argument}")
    for what, content in (("input", test.input), ("output", test.output)):
        lines += [f"{what}:", *(f"|{line}" for line in content)] if content else [f"{what}: none"]
    lines.append(f"return code: {test.return_code}")
    return lines + [f"not compared: columns {part.first} to {part.last} of " + ("every line" if part.line is None else f"line {part.line}")
                    for part in test.not_compared]


def read(text: str, start: str = "") -> tuple[str, tuple[AgreedTest, ...] | None]:
    """The request and the tests of a text that stands behind the first line of a proposal; None where it has no tests. `NotUsable` for
    tests that cannot be read. With `start` a test may say, as `written` does, which file it starts, and that must be this one."""
    request, tests = _parts(text)
    fences = [at for at, line in enumerate(request) if _FENCE_RE.fullmatch(line)]
    if len(fences) % 2:  # of a code block that holds the tests, or all of the text
        del request[fences[-1]]
    return "\n".join(request).strip("\n"), None if tests is None else _tests(tests, start)


def holds_tests(text: str) -> bool:
    """Whether tests stand under a line that begins them, also some that `read` would refuse."""
    return any(_TEST_RE.fullmatch(line.strip()) or _HELD_BACK_RE.search(line) for line in _parts(text)[1] or ())


def beside_tests(text: str) -> list[str]:
    """The lines that are no part of a test: all down to the one that begins the tests, and below it each that `read` would refuse."""
    before, tests = _parts(text)
    begins = text.replace("\r\n", "\n").split("\n")[len(before):len(before) + 1]
    forms = (_FENCE_RE, _TEST_RE, _LINES_RE, _ARGUMENT_RE, _CODE_RE, _STARTS_RE, _NOT_COMPARED_RE)
    return before + begins + [line for line in tests or () if not line.lstrip().startswith("|") and not any(form.fullmatch(line.strip()) for form in forms)]


def read_tests(text: str) -> tuple[AgreedTest, ...]:
    """The tests of a text that need not say where they begin."""
    before, tests = _parts(text)
    return _tests(before if tests is None else tests)


def _parts(text: str) -> tuple[list[str], list[str] | None]:
    # What cannot be seen, such as a mark of the writing direction, cannot be agreed to.
    lines = ["".join(" " if char == "\xa0" else char for char in line if unicodedata.category(char) != "Cf").rstrip()
             for line in text.replace("\r\n", "\n").split("\n")]
    # The first such line, so that nothing of a test that stands under one is ever a part of the request.
    at = next((at for at, line in enumerate(lines) if _TESTS_RE.fullmatch(line)), None)
    return lines[:at], None if at is None else lines[at + 1:]


@dataclass
class _Read:
    """A test whose lines are being read."""

    name: str
    shown: bool
    argument: str | None = None
    lines: dict[str, Sequence[str]] = field(default_factory=dict)
    code: int | None = None
    not_compared: list[NotCompared] = field(default_factory=list)


def _tests(lines: Sequence[str], start: str = "") -> tuple[AgreedTest, ...]:
    """`NotUsable` names a line by its number, counted from the first one behind "tests:", and never holds its content."""
    tests: list[_Read] = []
    into: list[str] | None = None  # the input or output that a line behind a | belongs to

    def refuse(number: int, text: str) -> NotUsable:
        return NotUsable(f"line {number} of the tests {text}")

    for number, line in enumerate(lines, 1):
        text = line.strip()
        if text.startswith("|"):
            if into is None:
                raise refuse(number, "has a | before it, and stands under no \"input:\" or \"output:\"")
            into.append(text[1:])
            continue
        if not text or _FENCE_RE.fullmatch(line):
            continue
        into = None
        if _TESTS_RE.fullmatch(text):
            raise refuse(number, "begins the tests a second time. Write all of them under the first line \"tests:\"")
        if (found := _TEST_RE.fullmatch(text)) and not _HELD_BACK_RE.search(found["name"]):  # it is no name, however it is written
            tests.append(_Read(found["name"], not found["held"]))
            continue
        if not tests:
            raise refuse(number, "stands before the first test. A test begins with a line such as: test three numbers")
        test = tests[-1]
        if (found := _LINES_RE.fullmatch(text)) and (what := found["what"].lower()) not in test.lines:
            into = None if found["none"] else []
            test.lines[what] = () if into is None else into
        elif (found := _ARGUMENT_RE.fullmatch(text)) and test.argument is None:
            test.argument = found["argument"]
        elif (found := _CODE_RE.fullmatch(text)) and test.code is None:
            test.code = int(found["code"])
        elif found := _NOT_COMPARED_RE.fullmatch(text):
            first, last = int(found["first"]), int(found["last"] or found["first"])
            test.not_compared.append(NotCompared(first, last, int(found["line"]) if found["line"] else None))
        elif start and (found := _STARTS_RE.fullmatch(text)):
            if found["start"].upper() != start:
                raise refuse(number, f"names another file than {start}. A test that you bring starts {start}, as you will")
        else:
            raise refuse(number, "cannot be read, or says something a second time. Behind \"test NAME\" or \"test NAME, held back\" stand "
                         "\"argument: TEXT\", \"input:\", \"output:\", \"return code: N\" and \"not compared: columns A to B of line N\"; "
                         "each line of an input or output has a | before it")
    for number, test in enumerate(tests, 1):
        for what in ("input", "output"):
            if test.lines.get(what) in (None, []):  # said to be none it is ()
                raise NotUsable(f"test {number} has no {what}. If that is right, write: {what}: none")
    return tuple(AgreedTest(test.name, tuple(test.lines["input"]), tuple(test.lines["output"]), test.code or 0, test.shown,
                            test.argument or "", tuple(test.not_compared)) for test in tests)
