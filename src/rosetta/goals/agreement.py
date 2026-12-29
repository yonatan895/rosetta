"""What the model sets out to write: the goal, the files, the tests with their results and what may change (ADR-0029).

Nobody agrees to it first. Its code is the checksum of all of it, so a check counts for exactly the tests with which it was made.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from itertools import combinations
from typing import Any

from pydantic import TypeAdapter

from rosetta.coding_loop.agreement import (
    REQUEST_CHARS_MAX,
    AgreedTest,
    NotCompared,
    NotUsable,
    check_request,
    check_test,
    check_tests,
    checksum,
    given_in,
)
from rosetta.coding_loop.evidence import Evidence, Ran, compare
from rosetta.goals.place import Language
from rosetta.goals.texts import FIELDS, LISTS, TEST_LINES_MAX

CODE_CHARS = 8  # also of a task
NAME_CHARS = 40  # of a test
PIECES_MAX = 2  # of what was read, for one test or point
ALL_TESTS_MAX = 30  # with those of the user and of the second writer; every check runs all of them
_ANSWERED_RE = re.compile(r"(?m)(?:^|(?<=[,;.])) *(\d{1,2})(?= *:(?!\d))")  # "2: no, 3: yes", and no numbered list of wishes
_NAME_RE = re.compile(r"[A-Z][A-Z0-9]{0,7}")
_NOT_IN_A_NAME_RE = re.compile(r" *[^\w -]+ *")


@dataclass(frozen=True, slots=True)
class File:
    name: str
    language: str
    does: str


@dataclass(frozen=True, slots=True)
class Case:
    """One run: the file that is started, and what it gets and must give."""

    start: str
    test: AgreedTest


@dataclass(frozen=True, slots=True)
class Rests:
    """What the model named as the source of a test or of a report."""

    name: str  # of the test, "" for a report
    text: str  # the lines that hold the words which it copied, or these words where they stand nowhere
    source: str = ""


@dataclass(frozen=True, slots=True)
class Proposal:
    """The plan of the model. A newer one takes its place at any time; one without tests is only for finding something out."""

    system: str
    goal: str
    files: tuple[File, ...]
    start: str  # the file that the user will start; every held-back test starts it, so that all files are tested together
    cases: tuple[Case, ...]
    may_touch: str
    not_tested: str
    assumed: tuple[str, ...] = ()
    rests: tuple[Rests, ...] = ()
    kept: str = field(default="", compare=False)  # its code as it was written down: a release that adds a field here voids no check

    @property
    def points(self) -> list[str]:
        """What is assumed, each with the number by which its user can answer it."""
        return [f"{n}. {one}" for n, one in enumerate(self.assumed, 1)]

    def quoted(self, words: str) -> str:
        """An answer with the point behind each number, for a reader who does not see the points."""
        points = self.assumed
        return _ANSWERED_RE.sub(lambda found: f'{found[0]} ("{points[n - 1]}")' if 0 < (n := int(found[1])) <= len(points) else found[0], words)

    @property
    def text(self) -> str:
        return json.dumps({name: value for name, value in asdict(self).items() if name != "kept"}, sort_keys=True, ensure_ascii=False)

    @property
    def code(self) -> str:
        """Names it, with all of its tests, in every check of its files."""
        return self.kept or checksum(self.text)[:CODE_CHARS]

    @property
    def shown(self) -> tuple[Case, ...]:
        return tuple(case for case in self.cases if case.test.shown)

    @property
    def held(self) -> tuple[Case, ...]:
        return tuple(case for case in self.cases if not case.test.shown)

    def language_of(self, name: str) -> str:
        return next(one.language for one in self.files if one.name == name)

    def without(self, names: Collection[str]) -> Proposal:
        """The same without these tests. It has a code of its own, so no earlier check counts for it."""
        left = tuple(case for case in self.cases if case.test.name not in names)
        return self if left == self.cases else replace(self, cases=left, rests=tuple(one for one in self.rests if one.name not in names), kept="")

    def also(self, tests: Sequence[AgreedTest], at: int) -> Proposal:
        """The same with `tests` that its user brings later, behind the first `at` cases."""
        names = {case.test.name.lower() for case in self.cases}
        more = (Case(self.start, _named_apart(test, names)) for test in tests)
        return replace(self, cases=(*self.cases[:at], *more, *self.cases[at:]), kept="")

    def new_to_the_model(self, words: str) -> list[str]:
        """The held-back tests that hold something back: the model thought of no such case by itself, and reads none in these words."""
        seen = {(case.start, case.test.input, case.test.argument) for case in self.shown}
        return [case.test.name for case in self.held
                if (case.start, case.test.input, case.test.argument) not in seen and not given_in(words, case.test)]

    def with_tests(self, words: str, users: Sequence[AgreedTest], added: Sequence[AgreedTest] = (), one_new: bool = True) -> Proposal:
        """Also with the tests of the user and those `added` by the second writer, each of which starts the file that the user will start.
        Of the added ones, a case that the model knows from another test or from these `words` is shown to it, and left out when it says the
        same. Where `one_new` must be held back, `NotUsable` says why these tests do not tell a right program from a wrong one; but where two
        shown ones contradict each other the user must say more first."""
        names = {case.test.name.lower() for case in self.cases}
        theirs, more = ([_named_apart(test, names) for test in tests] for tests in (users, added))
        own = [case.test for case in self.cases if case.start == self.start]
        said = {replace(test, name="") for test in (*own, *theirs)}
        known = {(test.input, test.argument) for test in (*own, *theirs, *more) if test.shown}
        more = [replace(test, shown=test.shown or (test.input, test.argument) in known or given_in(words, test)) for test in more]
        more = [test for test in more if replace(test, name="") not in said]
        whole = replace(self, cases=(*self.cases, *(Case(self.start, test) for test in (*theirs, *more))))
        if one_new and not replace(whole, cases=whole.shown).against():
            if added and all(test.shown for test in more):
                raise NotUsable("no test here is held back that is new to the writer of the programs. Hold back one with an input or argument that no "
                                "other test has and the request does not give. Only this input must be new: the rule behind it may well be known")
            new = whole.new_to_the_model(words)
            check_tests(words, [*more, *(test for test in theirs if test.shown or test.name in new), *own], ALL_TESTS_MAX)
        return whole

    def against(self) -> list[tuple[str, str]]:
        """The pairs of tests that no program can pass both, because they get the same and expect different results."""
        return [(one.test.name, other.test.name) for one, other in combinations(self.cases, 2)
                if (one.start, one.test.input, one.test.argument) == (other.start, other.test.input, other.test.argument)
                and compare(replace(one.test, not_compared=one.test.not_compared + other.test.not_compared),
                            Evidence(Ran.ENDED, other.test.return_code, other.test.output))]


proposal_from = TypeAdapter(Proposal).validate_json
test_of = TypeAdapter(AgreedTest).validate_python


def plain(name: str) -> str:
    """The name of a test in the signs that every page and order takes: another sign becomes a hyphen. Tests are shown as "test NAME", so that
    word before a name is no part of it. A number alone names an assumption, and never a test."""
    name = re.sub("^[Tt]est ", "", _NOT_IN_A_NAME_RE.sub(" - ", name).strip(" -_"))
    name = (name if len(name) <= NAME_CHARS else name[:NAME_CHARS + 1].rpartition(" ")[0] or name[:NAME_CHARS]).strip(" -_")
    return f"case {name}" if name.isdigit() else name


def check_goal(goal: str) -> None:
    """As the older loop checks a request, and here also with what to do about it."""
    if len(goal) > REQUEST_CHARS_MAX:
        raise NotUsable(f"the goal has {len(goal):,} characters and may have {REQUEST_CHARS_MAX:,}. Shorten it, and name the data set or the project "
                        "that holds the rest, because the model can read there")
    try:
        check_request(goal)
    except NotUsable as fault:
        raise NotUsable(f'{fault}, for example "The test data is ..." in place of "Test data: ..."' if goal.strip() else str(fault)) from None


def _named_apart(test: AgreedTest, names: set[str]) -> AgreedTest:
    """Apart in more than capitals, because a user who leaves a test out may write its name in any."""
    name, at = test.name, 1
    while name.lower() in names:
        at += 1
        name = f"{test.name[:36]} {at}"
    names.add(name.lower())
    return replace(test, name=name)


def drafted(args: Mapping[str, Any], system: str, languages: Mapping[str, Language], brought: Sequence[AgreedTest] = ()) -> Proposal:
    """What the model plans. It needs no test of its own where its user `brought` some that it sees, or where nothing is to be handed in.
    `NotUsable` says in words for the model what is wrong."""
    long: list[str] = []

    def short(name: str, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise NotUsable(f'"{name}" must be a text')
        if (n := len(value.split())) > (most := FIELDS[name][0]) * 3 // 2:  # a model counts badly, and a refusal costs it the whole call again
            long.append(f'"{name}" has {n} words and may have {most}')
        return " ".join(value.split())  # in one line of the page, which is marked as the model's

    def entries(name: str, kind: type = dict, besides: int = 0) -> Sequence[Any]:
        value = args.get(name) or []
        value = [value] if isinstance(value, kind) else value
        if not isinstance(value, list) or len(value) > LISTS[name][0] + besides or not all(isinstance(one, kind) for one in value):
            raise NotUsable(f'"{name}" must be a list of at most {LISTS[name][0]} {"objects" if kind is dict else "texts"}')
        return value

    def pieces(name: str, one: Mapping[str, Any]) -> list[Rests]:
        value = one.get("rests_on") or []
        return [Rests(name, str(piece)) for piece in (value if isinstance(value, list) else [value])[:PIECES_MAX] if str(piece).strip()]

    goal, touch = short("goal", args.get("goal")), short("may_touch", args.get("may_touch"))
    rests: list[Rests] = []
    assumed, not_tested = (tuple(short(name, one) for one in entries(name, str)) for name in ("assumed", "not_tested"))
    files = tuple(File(str(one.get("name", "")).strip().upper(), str(one.get("language", "")).strip().lower(), short("does", one.get("does")))
                  for one in entries("files"))
    if long:
        raise NotUsable(f"the user is to read every word of it, and {', '.join(long)}")
    if len({one.name for one in files}) != len(files) or not all(_NAME_RE.fullmatch(one.name) for one in files):
        raise NotUsable("each file needs a name of its own: 1 to 8 letters and digits, a letter first")
    if unknown := sorted({one.language for one in files} - set(languages)):
        raise NotUsable(f"{system} cannot run {', '.join(unknown)}. It can run: {', '.join(languages)}")
    start, names = str(args.get("start")).strip().upper(), {one.name for one in files}
    if start not in names:
        raise NotUsable(f'"start" must name one of "files": {", ".join(sorted(names)) or "there is none"}')
    enough, cases, taken = any(any(test.output) for test in brought), [], set[str]()
    theirs = {replace(test, name="") for test in brought}
    for number, one in enumerate(entries("tests", besides=len(brought)), 1):
        case = Case(str(one.get("start") or start).strip().upper(), _test(one, number))
        if case.start not in names:
            raise NotUsable(f"test {number} starts {case.start}, which is none of the files")
        check_test(case.test, number)
        if case.start != start or theirs.isdisjoint(replace(test, name="") for test in (case.test, _out_of_its_form(case.test))):  # else each check runs it twice
            cases.append(replace(case, test=_named_apart(case.test, taken)))
            rests += pieces(cases[-1].test.name, one)
    if len(cases) > (most := LISTS["tests"][0]):
        raise NotUsable(f"there may be {most} tests besides those of the user, and these are {len(cases)}")
    if (n := sum(len(case.test.input) + len(case.test.output) for case in cases)) > TEST_LINES_MAX:
        raise NotUsable(f"the user is to read every line of the tests, and these have {n} together; {TEST_LINES_MAX} are possible")
    started = {start, *(case.start for case in cases)}
    if alone := next((title.title for one in files if (title := languages[one.language]).only_started and one.name not in started), None):
        raise NotUsable(f"no other file can start one in {alone}, so the user or a test must start it")
    if cases and not enough and not any(case.start == start and any(case.test.output) for case in cases):
        raise NotUsable(f"at least one test must start {start}, the file that the user will start, and expect an output")
    return Proposal(system, goal, files, start, tuple(cases), touch, "\n".join(f"- {one}" for one in not_tested), assumed, tuple(rests))


def _out_of_its_form(test: AgreedTest) -> AgreedTest:
    """The test that a model means which copied the form in which it sees tests: each line behind a |, and "none" where there is no line."""
    given, wants = (() if lines == ("none",) else tuple(line[1:] for line in lines) if all(line.startswith("|") for line in lines) else lines
                    for lines in (test.input, test.output))
    return replace(test, input=given, output=wants)


def _test(one: Mapping[str, Any], number: int) -> AgreedTest:
    if "\N{NO-BREAK SPACE}" in "".join(str(one.get(name) or "") for name in ("input", "output", "argument")):
        raise NotUsable(f"test {number}: it holds a no-break blank, which looks like a blank and is another sign. Write blanks")
    try:
        return AgreedTest(
            plain(str(one["name"])) or f"case {number}", lines_of(one.get("input", "")), lines_of(one["output"]), int(one.get("return_code", 0)), True,
            str(one.get("argument", "")),
            tuple(NotCompared(int(part["first"]), int(part["last"]), None if part.get("line") is None else int(part["line"]))
                  for part in one.get("not_compared") or ()))
    except (KeyError, TypeError, ValueError):
        raise NotUsable('a test needs "name" and "output", texts, and may have "input", "argument", "return_code" and "not_compared"') \
            from None


def lines_of(text: object) -> tuple[str, ...]:
    """The records of a text, without the blanks that a record is filled with; none for an empty text."""
    if not isinstance(text, str):
        raise TypeError
    text = text.replace("\r\n", "\n").removesuffix("\n")
    return tuple(line.rstrip(" ") for line in text.split("\n")) if text else ()
