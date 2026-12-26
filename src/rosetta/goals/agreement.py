"""What a user says yes to: the goal, the files, the tests with their results, the test system and the limits (ADR-0029).

The yes names the checksum of all of it, so it counts for exactly what was shown, and nothing of it changes without another yes.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from itertools import combinations
from typing import Any

from rosetta.coding_loop.agreement import (
    REQUEST_CHARS_MAX,
    AgreedTest,
    NotCompared,
    NotUsable,
    check_test,
    check_tests,
    checksum,
    given_in,
    probe_tests,
)
from rosetta.coding_loop.evidence import Evidence, Ran, compare
from rosetta.goals.place import Language

CODE_CHARS = 8
FILES_MAX = 9
OWN_TESTS_MAX = 10  # of the model
ALL_TESTS_MAX = 30  # with those of the user and of the second writer; every check runs all of them
WORDS_MAX = 2000
_NAME_RE = re.compile(r"[A-Z][A-Z0-9]{0,7}")
_NOT_IN_A_NAME_RE = re.compile(r" *[^A-Za-z0-9 _-]+ *")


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
class Proposal:
    system: str
    goal: str
    files: tuple[File, ...]
    start: str  # the file that the user will start; every held-back test starts it, so that all files are tested together
    cases: tuple[Case, ...]
    may_touch: str
    not_tested: str
    limits: tuple[tuple[str, int], ...]

    @property
    def text(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_text(cls, text: str) -> Proposal:
        data: dict[str, Any] = json.loads(text)
        return cls(**{**data, "files": tuple(File(**one) for one in data["files"]),
                      "cases": tuple(Case(one["start"], test_of(one["test"])) for one in data["cases"]),
                      "limits": tuple((name, value) for name, value in data["limits"])})

    @property
    def code(self) -> str:
        """What a user writes to agree."""
        return checksum(self.text)[:CODE_CHARS]

    @property
    def shown(self) -> tuple[Case, ...]:
        return tuple(case for case in self.cases if case.test.shown)

    @property
    def held(self) -> tuple[Case, ...]:
        return tuple(case for case in self.cases if not case.test.shown)

    def language_of(self, name: str) -> str:
        return next(one.language for one in self.files if one.name == name)

    def without(self, names: Collection[str]) -> Proposal:
        """What counts after a yes that leaves tests out by their names."""
        return replace(self, cases=tuple(case for case in self.cases if case.test.name not in names))

    @property
    def tells(self) -> bool:
        """Whether its tests tell a right program from one that does no work."""
        try:
            probe_tests([case.test for case in self.cases if case.start == self.start])
        except NotUsable:
            return False
        return True

    def new_to_the_model(self, words: str) -> list[str]:
        """The held-back tests that hold something back: the model thought of no such case by itself, and reads none in these words."""
        seen = {(case.start, case.test.input, case.test.argument) for case in self.shown}
        return [case.test.name for case in self.held
                if (case.start, case.test.input, case.test.argument) not in seen and not given_in(words, case.test)]

    def with_tests(self, words: str, users: Sequence[AgreedTest], added: Sequence[AgreedTest] = (), one_new: bool = True) -> Proposal:
        """Also with the tests of the user and those `added` by the second writer, each of which starts the file that the user will start.
        `NotUsable` where they cannot tell a right program from a wrong one, or none is new to the model that must be (`one_new`); it names a
        test by its place among the added ones. An added one that says the same as a test before it is left out."""
        names = {case.test.name for case in self.cases}
        theirs, more = ([_named_apart(test, names) for test in tests] for tests in (users, added))
        own = [case.test for case in self.cases if case.start == self.start]
        said = {replace(test, name="") for test in (*own, *theirs)}
        whole = replace(self, cases=(*self.cases, *(Case(self.start, test) for test in theirs),
                                     *(Case(self.start, test) for test in more if replace(test, name="") not in said)))
        if one_new:
            new = whole.new_to_the_model(words)
            check_tests(words, [*more, *(test for test in theirs if test.shown or test.name in new), *own], ALL_TESTS_MAX)
        elif not whole.tells:
            raise NotUsable("the tests cannot tell a right program from one that does no work")
        return whole

    def against(self) -> list[tuple[str, str]]:
        """The pairs of tests that no program can pass both, because they get the same and expect different results."""
        return [(one.test.name, other.test.name) for one, other in combinations(self.cases, 2)
                if (one.start, one.test.input, one.test.argument) == (other.start, other.test.input, other.test.argument)
                and compare(replace(one.test, not_compared=one.test.not_compared + other.test.not_compared),
                            Evidence(Ran.ENDED, other.test.return_code, other.test.output))]


def test_of(row: Mapping[str, Any]) -> AgreedTest:
    return AgreedTest(**{**row, "input": tuple(row["input"]), "output": tuple(row["output"]),
                         "not_compared": tuple(NotCompared(**part) for part in row["not_compared"])})


def plain(name: str) -> str:
    """The name of a test in the signs that every page and order takes: another sign becomes a hyphen. Tests are shown as "test NAME", so that
    word before a name is no part of it."""
    return _NOT_IN_A_NAME_RE.sub(" - ", name).strip(" -_").removeprefix("test ")[:40].strip(" -_")


def _named_apart(test: AgreedTest, names: set[str]) -> AgreedTest:
    name, at = test.name, 1
    while name in names:
        at += 1
        name = f"{test.name[:36]} {at}"
    names.add(name)
    return replace(test, name=name)


def drafted(args: Mapping[str, Any], system: str, languages: Mapping[str, Language], limits: Mapping[str, int],
            brought: Sequence[AgreedTest] = ()) -> Proposal:
    """What the model proposes. It needs no test of its own where its user `brought` some that it sees. `NotUsable` says in words for the
    model what is wrong."""
    def text(of: Mapping[str, Any], key: str, most: int = WORDS_MAX) -> str:
        value = of.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > most:
            raise NotUsable(f'"{key}" must be a text of 1 to {most} characters')
        return value.strip()

    def items(key: str, least: int = 1) -> Sequence[Mapping[str, Any]]:
        value = args.get(key) or []
        if not isinstance(value, list) or len(value) < least or not all(isinstance(one, dict) for one in value):
            raise NotUsable(f'"{key}" must be a list of objects')
        return value

    goal = text(args, "goal", REQUEST_CHARS_MAX)
    files = tuple(File(str(one.get("name", "")).strip().upper(), str(one.get("language", "")).strip().lower(), text(one, "does"))
                  for one in items("files"))
    if len(files) > FILES_MAX:
        raise NotUsable(f"there may be at most {FILES_MAX} files")
    if len({one.name for one in files}) != len(files) or not all(_NAME_RE.fullmatch(one.name) for one in files):
        raise NotUsable("each file needs a name of its own: 1 to 8 letters and digits, a letter first")
    if unknown := sorted({one.language for one in files} - set(languages)):
        raise NotUsable(f"{system} cannot run {', '.join(unknown)}. It can run: {', '.join(languages)}")
    start = text(args, "start", 8).upper()
    names = {one.name for one in files}
    if start not in names:
        raise NotUsable(f'"start" must name one of the files: {", ".join(sorted(names))}')
    tests, enough = items("tests", 0), any(any(test.output) for test in brought)
    if len(tests) > OWN_TESTS_MAX:
        raise NotUsable(f"there may be at most {OWN_TESTS_MAX} tests")
    cases = []
    for number, one in enumerate(tests, 1):
        case = Case(str(one.get("start") or start).strip().upper(), _test(one, number))
        if case.start not in names:
            raise NotUsable(f"test {number} starts {case.start}, which is none of the files")
        check_test(case.test, number)
        cases.append(case)
    if len({case.test.name for case in cases}) != len(cases):
        raise NotUsable("two tests have the same name")
    started = {start, *(case.start for case in cases)}
    if alone := next((title.title for one in files if (title := languages[one.language]).only_started and one.name not in started), None):
        raise NotUsable(f"no other file can start one in {alone}, so the user or a test must start it")
    if not enough and not any(case.start == start and any(case.test.output) for case in cases):
        raise NotUsable(f"at least one test must start {start}, the file that the user will start, and expect an output")
    return Proposal(system, goal, files, start, tuple(cases), text(args, "may_touch"), text(args, "not_tested"), tuple(sorted(limits.items())))


def _test(one: Mapping[str, Any], number: int) -> AgreedTest:
    try:
        return AgreedTest(
            plain(str(one["name"])) or f"test {number}", lines_of(one.get("input", "")), lines_of(one["output"]), int(one.get("return_code", 0)), True,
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
