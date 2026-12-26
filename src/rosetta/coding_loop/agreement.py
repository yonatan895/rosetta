"""What a user says yes to: the request, the system, the language, the limits and the tests with their expected results (ADR-0028).

It has one text, and the checksum of that text is what a yes names, by its first digits. So a yes counts for exactly what was
shown, as long as what is shown is made from this text and from nothing else (`proposal.py`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from rosetta.coding_loop.evidence import OUTPUT_LINES_MAX, Evidence, Ran, compare
from rosetta.coding_loop.limits import Limits
from rosetta.zos_jobs.connection import RECORD_CHARS, SOURCE_LINES_MAX

OUTPUT_CHARS = 133
TESTS_MAX = 10
REQUEST_CHARS_MAX = 8000
ARGUMENT_CHARS_MAX = 40
CODE_CHARS = 12
# The return codes that the marks of a job can tell apart (templates/data-sets.jcl).
RETURN_CODES = (0, 4, 8, 12, 16, 20)
_AGREED_LIMITS = ("rounds", "jobs", "model_calls", "minutes")
_NAME_RE = re.compile(r"[^\W_](?:[\w -]{0,38}[\w-])?")  # letters of every alphabet
# "held back" in any writing: "held-back", "hold it back".
HELD_BACK = r"h[eo]ld(?:[\W_]+(?!and\b)[^\W_]+){0,2}?[\W_]*back"
# A line that begins the tests of a proposal: "tests:", "The tests:", "## Tests", "**Tests:**".
TESTS_BEGIN = r"(?:[^\w|\n]|_)*(?:the[^\w|\n]+)?tests(?:[^\w|\n]|_)*"
# What tells that a line of a request belongs to a test, and how a person is told of it. In doubt it does.
_LINE = r"^(?:[^\w|/\n]|_|[0-9]+[.)] )*"  # its beginning, with the marks of a list, a quotation or a heading
_TITLE = "looks like the title of a test"
_SIGNS = tuple((re.compile(form, re.IGNORECASE | re.MULTILINE), told) for form, told in (
    (rf"\b{HELD_BACK}\b", 'says "held back"'),
    (r"^(?:[^\w|\n]|_)*\|[^|\n]*$", "begins with a |, as a line of a test does"),
    (rf"^{TESTS_BEGIN}$", _TITLE),
    (rf"{_LINE}test +[^\n]*[^\s.]\s*\n{_LINE}(?:(?:input|output) *:(?: *none)? *$|argument *:|return code *:)", _TITLE)))
# No test is there yet that a request could name; an answer to a proposal names one to say what is wrong with it: "test two keys: ...".
_IN_A_REQUEST = (re.compile(rf"{_LINE}(?:the +)?tests?\b[^\n:]{{0,40}}:", re.IGNORECASE | re.MULTILINE), _TITLE)
# An answer may speak of a held-back test that is there: "the held-back test is right". A sentence that could hold a case, or bring a new one, may not.
_ONE_THERE_RE = re.compile(r"\b(?:the|this|that|these|those|your|my)\b(?:(?!\b(?:an?|new|next|following|other|own)\b)[^\n.]){0,30}?"
                           r"\b(?:held[ _-]*back|hidden|secret)\b", re.IGNORECASE)
_OF_A_CASE_RE = re.compile(r"[\d:|]|\b(?:add|where|when|with|input|argument|output|code|gives?|expects?|becomes?)\b", re.IGNORECASE)
_IN_AN_ANSWER = ((re.compile(r"\btests *:", re.IGNORECASE), 'holds "tests:", which must be a line of its own'),
                 (re.compile(r"\b(?:hidden|secret) +tests?\b|מבחן (?:נסתר|סמוי|סודי|מוסתר|חבוי)", re.IGNORECASE), "speaks of a hidden test"))
# It stands between apostrophes in JCL, where an ampersand starts a symbol.
_ARGUMENT_RE = re.compile(rf"(?:[!-%(-~](?:[ -%(-~]{{0,{ARGUMENT_CHARS_MAX - 2}}}[!-%(-~])?)?")


class NotUsable(ValueError):
    """The proposal cannot be agreed to. The text names a test by its number and never holds its content."""


@dataclass(frozen=True, slots=True)
class NotCompared:
    """Columns of the output that are not compared, such as a date: in one line, counted from 1, or in every line."""

    first: int
    last: int
    line: int | None = None


@dataclass(frozen=True, slots=True)
class AgreedTest:
    """One run of the program. `shown` is false for a test that is held back from the model."""

    name: str
    input: tuple[str, ...]
    output: tuple[str, ...]
    return_code: int = 0
    shown: bool = True
    argument: str = ""
    not_compared: tuple[NotCompared, ...] = ()

    @property
    def content(self) -> str | None:
        """Names the content of the input, so that two can be compared without it. None without a line: then its data set holds nothing,
        and it is the same for everybody. One blank line is a record, so it has a name."""
        return checksum(json.dumps(self.input)) if self.input else None

    def compared(self, line: str, number: int) -> str:
        """The line as it is compared: without trailing blanks, and blank where it is not compared."""
        chars = list(line)
        for part in self.not_compared:
            if part.line in (None, number):
                chars[part.first - 1 : part.last] = " " * len(chars[part.first - 1 : part.last])
        return "".join(chars).rstrip(" ")


@dataclass(frozen=True, slots=True)
class Agreement:
    system: str
    language: str
    request: str
    tests: tuple[AgreedTest, ...]
    rounds: int
    jobs: int
    model_calls: int
    minutes: int

    @classmethod
    def propose(cls, system: str, language: str, request: str, tests: Sequence[AgreedTest], limits: Limits) -> Agreement:
        made = cls(system, language, request, tuple(tests), **{name: getattr(limits, name) for name in _AGREED_LIMITS})
        made.check()
        return made

    @classmethod
    def from_text(cls, text: str) -> Agreement:
        data: dict[str, Any] = json.loads(text)
        tests = tuple(AgreedTest(**{
            **test, "input": tuple(test["input"]), "output": tuple(test["output"]),
            "not_compared": tuple(NotCompared(**part) for part in test["not_compared"])}) for test in data.pop("tests"))
        return cls(tests=tests, **data)

    @property
    def text(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, ensure_ascii=False)

    @property
    def checksum(self) -> str:
        return checksum(self.text)

    @property
    def code(self) -> str:
        """What a user writes to name it."""
        return self.checksum[:CODE_CHARS]

    def in_order(self) -> list[tuple[int, AgreedTest]]:
        """The tests with their place, the ones held back last: they run only once every shown one passed."""
        return sorted(enumerate(self.tests), key=lambda item: not item[1].shown)

    def check(self) -> None:
        """`NotUsable` for what cannot be run, or cannot tell a right program from one that does nothing or always the same."""
        check_request(self.request)
        check_tests(self.request, self.tests)

    def probe(self) -> None:
        _probe(self.tests)


def check_tests(request: str, tests: Sequence[AgreedTest], most: int = TESTS_MAX) -> None:
    """`NotUsable` for tests of one program that cannot be run, or that a program which does nothing or always the same would pass."""
    if not 2 <= len(tests) <= most:
        raise NotUsable(f"there must be 2 to {most} tests")
    if len({test.shown for test in tests}) != 2:
        raise NotUsable("at least one test must be shown to the model and at least one held back")
    if len({test.name for test in tests}) != len(tests):
        raise NotUsable("two tests have the same name")
    for number, test in enumerate(tests, 1):
        check_test(test, number)
    if not any(test.shown and _writes(test) for test in tests):
        raise NotUsable("no shown test expects an output, so a program that writes nothing could pass: add one that expects some")
    first, *others = tests
    if all(_gives_result_of(test, first) for test in others):
        raise NotUsable("every test expects the same result, so a program that always gives it would pass: add a test that "
                        "expects another result")
    shown = [(number, test) for number, test in enumerate(tests, 1) if test.shown]
    held = [(number, test) for number, test in enumerate(tests, 1) if not test.shown]
    for number, test in held:
        for other, seen in shown:
            if (test.input, test.argument) == (seen.input, seen.argument):
                raise NotUsable(f"test {number} is held back and has the input and argument of test {other}, which is shown: give "
                                "it another input")
        if given_in(request, test):
            raise NotUsable(f"test {number} is held back, and the request gives its input and its result, which the model that writes the "
                            "program reads there: hold back another one")
    if all(any(_gives_result_of(test, seen) for _, seen in shown) for _, test in held):
        raise NotUsable("a held-back test must expect another result than every shown one: add one that does")
    _probe(tests)


def _probe(tests: Sequence[AgreedTest]) -> None:
    """The tests are put to programs that do no work, by the judge of the real runs: one that writes nothing and ends with 0, and
    for each shown test one that always writes what that test expects."""
    def passes(always: Evidence) -> bool:
        return all(compare(test, always) is None for test in tests)

    if passes(Evidence(Ran.ENDED, 0)):
        raise NotUsable("a program that writes nothing would pass all tests")
    for number, test in enumerate(tests, 1):
        if test.shown and any(passes(Evidence(Ran.ENDED, code, test.output)) for code in {0, test.return_code}):
            raise NotUsable(f"a program that always writes the expected output of test {number} would pass all tests")


def check_request(request: str) -> None:
    """`NotUsable` also for a request that holds something of a test: the model that writes the program reads all of it."""
    if not request.strip() or len(request) > REQUEST_CHARS_MAX:
        raise NotUsable(f"the request must have 1 to {REQUEST_CHARS_MAX} characters")
    if told := _part_of_a_test(request, _IN_A_REQUEST):
        raise NotUsable(f"{told.format(of='request')}. The model that writes the program reads all of the request, so no test may stand in it. "
                        "Write all tests under one line \"tests:\", or say this in other words")


def check_answer(words: str) -> None:
    """The same for what a user answers to a proposal or a question, beside the tests in it."""
    spoken = re.sub(r"[^.\n]+", lambda part: part[0] if _OF_A_CASE_RE.search(part[0]) else _ONE_THERE_RE.sub("that one", part[0]), words)
    if told := _part_of_a_test(spoken, *_IN_AN_ANSWER):
        raise NotUsable(f"{told.format(of='answer')}. The models read all of its words, so nothing of a test may stand in them. Write a test under a "
                        "line \"tests:\", or say this in other words")


def _part_of_a_test(text: str, *more: tuple[re.Pattern[str], str]) -> str:
    """Which line holds something of a test, and how that was known; "" for none."""
    found = [(at.start(), told) for sign, told in (*_SIGNS, *more) if (at := sign.search(text))]
    return f"line {text.count(chr(10), 0, min(found)[0]) + 1} of the {{of}} {min(found)[1]}" if found else ""


def given_in(request: str, test: AgreedTest) -> bool:
    """Whether all that the program gets and what it is to write, or its return code where that is nothing, stand in the request, as an
    example there does."""
    gets, writes = [line.strip() for line in (*test.input, test.argument)], [line.strip() for line in test.output]
    result = writes if any(writes) else [str(test.return_code)]
    return any(gets) and all(re.search(rf"(?<!\w){re.escape(line)}(?!\w)", request, re.IGNORECASE) for line in gets + result if line)


def _writes(test: AgreedTest) -> bool:
    return any(test.compared(line, at) for at, line in enumerate(test.output, 1))


def _gives_result_of(test: AgreedTest, other: AgreedTest) -> bool:
    """Whether a run that gives what `other` expects passes `test`."""
    return compare(test, Evidence(Ran.ENDED, other.return_code, other.output)) is None


def checksum(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def argument_fault(argument: str) -> str | None:
    """What is wrong with an argument, behind "its argument"."""
    if _ARGUMENT_RE.fullmatch(argument):
        return None
    return f"must have at most {ARGUMENT_CHARS_MAX} characters, without an apostrophe or an ampersand"


def lines_fault(what: str, lines: Sequence[str], width: int, most: int) -> str | None:
    """What cannot stand in a data set of records with this width."""
    if len(lines) > most:
        return f"{what} has more than {most} lines"
    for at, line in enumerate(lines, 1):
        if len(line) > width:
            return f"line {at} of {what} is longer than {width} characters"
        if any(not (" " <= char <= "~" or "\xa0" <= char <= "\xff") for char in line):
            return f"line {at} of {what} holds a tab or a character that the code page does not have"
    return None


def check_test(test: AgreedTest, number: int) -> None:
    """`NotUsable` for a test that cannot be run or compared."""
    def refuse(text: str) -> None:
        raise NotUsable(f"test {number}: {text}")

    if not _NAME_RE.fullmatch(test.name):
        refuse("its name must be 1 to 40 letters, digits, blanks, hyphens or underscores, without a blank at its end")
    if re.search(HELD_BACK, test.name, re.IGNORECASE):
        refuse("its name must not say \"held back\"")
    if test.return_code not in RETURN_CODES:
        refuse(f"its return code must be one of {', '.join(map(str, RETURN_CODES))}")
    if fault := argument_fault(test.argument):
        refuse(f"its argument {fault}")
    for what, lines, width, most in (("its input", test.input, RECORD_CHARS, SOURCE_LINES_MAX),
                                     ("its expected output", test.output, OUTPUT_CHARS, OUTPUT_LINES_MAX)):
        if fault := lines_fault(what, lines, width, most):
            refuse(fault)
        for at, line in enumerate(lines, 1):
            if line != line.rstrip(" "):
                refuse(f"line {at} of {what} ends with a blank, which is not compared")
    if any(not 1 <= part.first <= part.last <= OUTPUT_CHARS or part.line is not None and part.line < 1
           for part in test.not_compared):
        refuse(f"a part that is not compared must name columns from 1 to {OUTPUT_CHARS}, and a line from 1")
    if any(test.output) and not _writes(test):
        refuse("nothing of its expected output is compared")
