"""A goal that ends in a report, or in programs which passed their tests (ADR-0029).

The model decides what to read, what to write, what to try and when it hands in; its order is the goal, and nobody agrees to a plan first.
This module holds what may not depend on the model: which files a run gets, that one piece of work is one run, what a run showed, which
tests are held back, and whether the end is reached. All of it is read from the rows of the log.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, replace
from functools import partial
from typing import Any

from rosetta.agent.script_repair import repaired
from rosetta.coding_loop.agreement import (
    AgreedTest,
    NotUsable,
    check_test,
    checksum,
    given_in,
)
from rosetta.coding_loop.answer import Cut
from rosetta.coding_loop.evidence import Evidence, Ran, compare
from rosetta.coding_loop.proposal import written
from rosetta.coding_loop.run_ids import new_run
from rosetta.goals import copy_texts, texts
from rosetta.goals.agreement import (
    PIECES_MAX,
    Case,
    Proposal,
    Rests,
    drafted,
    lines_of,
    plain,
    proposal_from,
    test_of,
)
from rosetta.goals.copies import standing
from rosetta.goals.door import heard
from rosetta.goals.limits import Limits
from rosetta.goals.log import TURN, Log, Row, newest, of, since
from rosetta.goals.loop import (
    Refused,
    Stop,
    Tool,
    args_of,
    calls_of,
    fit,
    taken_up,
    unheard,
)
from rosetta.goals.place import (
    COUNTED,
    NOT_KNOWN,
    CannotRun,
    Kept,
    NotReady,
    OtherRun,
    Place,
    Seen,
    Spoken,
    evidence_of,
)
from rosetta.goals.refused import Statement, refused
from rosetta.goals.rests import Source, read_texts, run_texts, with_source
from rosetta.zos_jobs.connection import SOURCE_LINES_MAX
from rosetta.zos_names import bare

OUTPUT_CHARS = 4000  # of OUT, in the finding of a run
NAMES_SHOWN = 10
NO_ACCESS_RUNS = 3  # from this one on the model is told to ask its user, because refusals that add up can suspend the user of the jobs
_NO_ACCESS_RE = re.compile(r"\bIEC150I 913-|\bICH408I\b|\bTSS7\d{3}E\b")  # of an open, and of two security products
_DATA_SET_RE = re.compile(r"\b[A-Z][A-Z0-9@#$-]{0,7}(?:\.[A-Z@#$][A-Z0-9@#$-]{0,7})+")
# After a compaction, in characters: what is known always has so many, one part of it at most a share, a list or the summary less, and all files together.
ROOM_MIN, SHARE_CHARS, LIST_CHARS, FILES_CHARS = 8_000, 40_000, 20_000, 131_072
SILENT_S = 60.0  # between two calls, at most, while the system gives no answer
REFUSALS = 3  # of one step by z/OS, after which the task waits for its user
REPORT_PIECES, REPORT_OPEN = 30, 20  # that a report may name
_TEXT: Mapping[str, Any] = {"type": "string"}
type Second = Callable[[str, str, Callable[[Sequence[AgreedTest]], Proposal]], Awaitable[Proposal]]
type Explain = Callable[[Sequence[str], str, Sequence[Statement]], Awaitable[str]]


def tests_of(rows: Sequence[Row]) -> tuple[list[AgreedTest], set[AgreedTest]]:
    """The tests of its user, those of the goal and then those of each later message; and the cases, without a name, that its user takes for
    wrong. The newest word on a case counts."""
    theirs, wrong = list[AgreedTest](), set[AgreedTest]()
    for kind, body, _ in rows:
        if kind in ("task", "tests", "wrong"):
            tests = [test_of(one) for one in body["tests"]]
            cases = set(map(case_of, tests))
            wrong = wrong | cases if kind == "wrong" else wrong - cases
            theirs = [test for test in theirs if case_of(test) not in wrong] + ([] if kind == "wrong" else tests)
    return theirs, wrong


def case_of(test: AgreedTest) -> AgreedTest:
    """What a test says, whatever its name is and whoever sees it."""
    return replace(test, name="", shown=True)


def told_of(tests: Sequence[AgreedTest], held: int) -> list[str]:
    """What the model hears when its user brings tests: the shown ones, and only how many are held back from it by now."""
    shown = [test for test in tests if test.shown]
    return [*([texts.USERS_TESTS.format(tests=tests_text(shown))] if shown else []), *([texts.USERS_HELD.format(n=held)] if held else [])]


def users_words(rows: Sequence[Row]) -> str:
    """The goal as it was typed and what its user answered since."""
    later = [body["text"] for body in of(rows, "order") if body.get("text")]
    return "\n\n".join([str(rows[0].body["goal"]), *([texts.SAID_LATER, *later] if later else [])])


def sites_words(rows: Sequence[Row], most: int) -> str:
    """What the live tools brought, as it came, for the second writer: the newest reads, up to so many characters."""
    came = {body["tool_call_id"]: body["content"] for body in of(heard(rows), "message") if body["role"] == "tool"}
    kept: dict[str, str] = {}
    for text in (came.get(body["call"], "") for body in reversed(of(rows, "read")) if body["got"] and body["source"] != "manuals"):
        read = text.partition("\n")[2]  # the first line tells the time, so without it the same thing read twice is one
        if read and read not in kept and len(text) <= most:
            kept[read] = text
            most -= len(text)
    return "\n\n".join(reversed(kept.values()))


def runs_of(rows: Sequence[Row]) -> list[Mapping[str, Any]]:
    """The runs that count: not those whose files the connector refused, because no job came of them."""
    not_sent = {body["id"] for body in of(rows, "ran") if not body["sent"]}
    return [body for body in of(rows, "job") if body["id"] not in not_sent]


def given_up(rows: Sequence[Row]) -> list[tuple[str, Any]]:
    """The rows for runs that nobody waits for any more. What comes of them is not known, so whoever goes on makes new ones."""
    ended = {body["id"] for body in of(rows, "ran")}
    return [("ran", {"id": body["id"], "evidence": NOT_KNOWN, "sent": True, "job": {}, "late": _late(rows)}) for body in of(rows, "job")
            if body["id"] not in ended]


def _late(rows: Sequence[Row]) -> bool:
    """Whether the newest run went on for longer than one may, so that its task had to wait for its user."""
    return any(body["reason"] == "run" for body in of(since(list(rows), "job"), "stopped"))


def left_of(rows: Sequence[Row]) -> dict[str, tuple[str | None, bool]]:
    """The runs whose data may still be on z/OS, each with the number of its job where that is known, and whether its end is."""
    gone = {body["id"] for body in of(rows, "cleared")}
    ran = {body["id"]: (body["job"].get("number"), body["evidence"]["ran"] != Ran.NOT_KNOWN) for body in of(rows, "ran")}
    return {body["id"]: ran.get(body["id"], (None, False)) for body in of(rows, "job") if body["id"] not in gone}


def proposal_of(rows: Sequence[Row]) -> Proposal | None:
    """The plan of now: the newest one."""
    body = newest(rows, "proposal")
    return replace(proposal_from(body["text"]), kept=body["code"]) if body else None


def reported(rows: Sequence[Row]) -> Mapping[str, Any] | None:
    """The newest report, until the model plans programs with tests after it."""
    at = max((n for n, row in enumerate(rows) if row.kind == "report"), default=None)
    if at is None or any(body["call"] and proposal_from(body["text"]).cases for body in of(rows[at:], "proposal")):
        return None
    return rows[at].body  # type: ignore[no-any-return]


def needs_an_answer(now: Sequence[Row]) -> bool:
    """Whether the model asked its user something without which it can do nothing."""
    return any(not body.get("meanwhile") for body in of(now, "asked"))


def planned_anew(rows: Sequence[Row], stands: Proposal, tests: Sequence[AgreedTest] = (), out: Collection[str] = ()) -> Mapping[str, Any]:
    """The plan that `stands` as a new one that has also these `tests` of its user, and none with a name in `out`. No model takes part."""
    body: Mapping[str, Any] = of(rows, "proposal")[-1]
    names, left = [case.test.name for case in stands.cases], stands.without(out)
    own, users = (sum(name not in out for name in some_) for some_ in (names[:body["own"]], names[body["own"]:body["own"] + body["users"]]))
    made = left.also(tests, own + users)
    read = _read_there(made, read_texts(rows, users_words(rows)))
    return {**body, "call": "", "code": made.code, "text": made.text, "own": own, "users": users + len(tests), "read": read}


def _read_there(proposal: Proposal, places: Iterable[Source]) -> list[str]:
    """The held-back tests whose case the model has read on the site. The second writer reads it as well, and may take an example from it."""
    there = [place.text for place in places if not place.manual]
    return [case.test.name for case in proposal.held if any(given_in(text, case.test) for text in there)]


def files(rows: Sequence[Row], proposal: Proposal) -> dict[str, str]:
    """The newest text of each file of the plan, in the language that it has there."""
    known = {(body["name"], body["language"]): body["text"] for body in of(rows, "file")}
    return {one.name: known[one.name, one.language] for one in proposal.files if (one.name, one.language) in known}


def tree(proposal: Proposal, texts_: Mapping[str, str]) -> str:
    """Names exactly these files in these languages."""
    return checksum(json.dumps([[one.name, one.language, texts_.get(one.name)] for one in proposal.files]))


def verdict(rows: Sequence[Row], proposal: Proposal) -> Mapping[str, Any] | None:
    """The newest check of all tests of the plan on exactly the files as they are now."""
    now = tree(proposal, files(rows, proposal))
    return next((body for body in reversed(of(rows, "verdict")) if body["tree"] == now and body["agreed"] == proposal.code), None)


def _planned_last(rows: Sequence[Row]) -> tuple[int | None, bool]:
    """Where the newest plan of the model stands, and whether its user has written words since, which the second writer has not heard."""
    at = max((n for n, row in enumerate(rows) if row.kind == "proposal" and row.body["call"]), default=None)
    return at, at is not None and any(one.get("text") for one in of(rows[at:], "order"))


def _planned_before(rows: Sequence[Row], args: Mapping[str, Any]) -> str:
    """The answer to a call that makes the newest plan once more. "" for another one, and once its user has written something."""
    at, words = _planned_last(rows)
    if at is None or words or args_of(next(one for one in calls_of(of(rows, "message")) if one["id"] == rows[at].body["call"])) != args:
        return ""
    return texts.SAME_PLAN.format(code=(newest(rows, "proposal") or {})["code"])


def _came_before(rows: Sequence[Row], run: Mapping[str, Any], call: str) -> Evidence | None:
    """What came of exactly this run since the last word of its user, when the model may see that run and it was not for this very call."""
    sent = {body["id"]: body for body in of(rows, "sent")}
    seen = {body["id"] for body in of(rows, "job") if body["shown"] and body["work"] != call}
    found = [evidence_of(body["evidence"]) for body in of(since(list(rows), *TURN), "ran") if body["id"] in seen and run.items() <= sent[body["id"]].items()]
    return found[-1] if found and not not_tested(found[-1]) else None


def passed(found: Mapping[str, Any] | None) -> bool:
    return found is not None and bool(found["results"]) and all(one["passed"] for one in found["results"])


def held_failures(found: Mapping[str, Any] | None) -> list[str]:
    """The held-back tests that a check found to fail. They run only once every shown one passed."""
    return [one["test"] for one in found["results"] if one["passed"] is False and not one["shown"]] if found else []


def faults_of(found: Mapping[str, Any]) -> list[str]:
    """What the model is told of a check: why each shown test failed."""
    return [one["why"] + one["more"] for one in found["results"] if one["passed"] is False and one["shown"]]


def only_own_failed(rows: Sequence[Row], proposal: Proposal, found: Mapping[str, Any]) -> list[str]:
    """The model's own tests that failed, when its user brought tests that it may see and all that others wrote passed. [] else: then nothing but the
    model speaks for its files. A held-back test never counts, or the answer would tell of it."""
    body: Mapping[str, Any] = newest(rows, "proposal") or {"own": 0, "users": 0}
    own = {case.test.name for case in proposal.cases[:body["own"]]}
    users = any(case.test.shown for case in proposal.cases[body["own"]:body["own"] + body["users"]])
    shown = [one for one in found["results"] if one["shown"]]
    if not users or not all(one["passed"] for one in shown if one["test"] not in own):
        return []
    return [one["test"] for one in shown if one["passed"] is False]


def not_tested(evidence: Evidence, system: str = "") -> str:
    """Why a run tells nothing of the files: a fault of the place. "" when it does."""
    return {Ran.NOT_KNOWN: texts.NO_END, Ran.ELSEWHERE: texts.ELSEWHERE.format(system=system),
            Ran.NOT_STARTED: texts.NOT_STARTED}.get(evidence.ran, "")


def no_access(runs: Iterable[Mapping[str, Any]]) -> tuple[int, list[str]]:
    """In how many of these ended runs z/OS refused the programs an access, and to which data sets, as far as its messages name them."""
    found = [(one.get("code"), [line for line in one.get("said") or () if _NO_ACCESS_RE.search(line)]) for one in (body["evidence"] for body in runs)]
    return (sum(code == "S913" or bool(lines) for code, lines in found),
            list(dict.fromkeys(name for _, lines in found for line in lines for name in _DATA_SET_RE.findall(line))))


def some(names: Sequence[str]) -> str:
    """The newest of many names, and how many others there are."""
    return ", ".join(names[-NAMES_SHOWN:]) + (f" and {len(names) - NAMES_SHOWN} others" if len(names) > NAMES_SHOWN else "")


def never_ran(evidence: Evidence) -> bool:
    """The files were refused as a whole, so what is said of them are not the words of a program."""
    return evidence.ran is Ran.REFUSED and evidence.return_code is None


def judged(case: Case, evidence: Evidence, wrote: str, system: str) -> tuple[bool | None, str]:
    """Whether a test passed, None when nothing was tested; and why, for whoever may see the test."""
    name = case.test.name
    if why := not_tested(evidence, system):
        return None, f"Test {name} was not tested: {why}."
    fault = compare(replace(case.test, shown=True), evidence, wrote=wrote)
    return (True, f"Test {name} passed.") if fault is None else (False, fault.text + _left(evidence))


def tried(evidence: Evidence, wrote: str, system: str) -> str:
    """What came of a try, for the model."""
    if why := not_tested(evidence, system):
        return f"It is not known what came: {why}."
    code = f", code {evidence.code}" if evidence.code else ""
    how = {Ran.ENDED: f"It ended with return code {evidence.return_code}.", Ran.ABNORMAL: f"It ended abnormally{code}.",
           Ran.REFUSED: "The system refused it.", Ran.CHANGED: "It ended, and it changed its own files or its input."}.get(evidence.ran, "")
    said = "\n".join([f"\n{'The system said' if never_ran(evidence) else wrote}:", *evidence.said]) if evidence.said else ""
    return how + _left(evidence) + said


def _left(evidence: Evidence) -> str:
    """The file at fault and the output of a run."""
    file, out = f"\nThe file at fault: {evidence.file}." if evidence.file else "", evidence.output
    return file + (f"\nOUT (lines: {len(out)}):\n{fit(chr(10).join(out), OUTPUT_CHARS)}" if evidence.ran is Ran.ENDED else "")


def tests_text(tests: Sequence[AgreedTest], start: str = "") -> str:
    return "\n".join(line for test in tests for line in written(test, start))


class Goal:
    """One goal of a user on the test system of `place`. `second` writes the tests that are held back; `explain` gives what the manuals say
    of a finding: of its messages, its code and the statements that were refused; `may` raises `Stop` when nobody may act for the user."""

    def __init__(self, log: Log, task: str, place: Place, spoken: Spoken, second: Second, explain: Explain, limits: Limits,
                 sleep: Callable[[float], Awaitable[None]], may: Callable[[], None]) -> None:
        self.log, self.task, self.place, self.spoken, self.second, self.limits = log, task, place, spoken, second, limits
        self._explain, self._sleep, self._may = explain, sleep, may

    def rows(self) -> list[Row]:
        return self.log.rows(self.task)

    def begin(self, reads: str = "", found: str = "") -> list[tuple[str, Any]]:
        """The rows that begin the conversation of a new goal. `reads` is the step in which it may look something up, if there is one, and
        `found` what code looked up already."""
        rows = self.rows()
        header, tests = rows[0].body, [test_of(one) for one in rows[0].body["tests"]]
        system = texts.SYSTEM.format(
            system=self.place.system, steps="\n".join(f"{n}. {step}" for n, step in enumerate(filter(None, (reads, *texts.STEPS)), 1)),
            languages="\n\n".join(f"{one.title} (\"{name}\"):\n{one.about}" for name, one in self.spoken.languages.items()),
            together=self.spoken.together, calls=self.limits.calls, jobs=self.limits.jobs)
        goal = [texts.GOAL.format(system=self.place.system, goal=header["goal"]), *told_of(tests, sum(not test.shown for test in tests))]
        # What its user wrote while it had not begun: the conversation begins behind these rows.
        goal += [body["content"] for body in of(rows, "question") if body["content"].casefold() != texts.GOES_ON]
        if found:
            goal.append(f"{texts.FIRST_LOOK}\n{found}")
        return [("start", [{"role": "system", "content": system}]), ("question", {"role": "user", "content": "\n\n".join(goal)})]

    # The tools

    def tools(self) -> dict[str, Tool]:
        a_try = {"start": {**_TEXT, "description": "the file that is started; without it the file that the user will start"}, "argument": _TEXT,
                 "input": {**_TEXT, "description": f"the records of DD IN, line by line, at most {SOURCE_LINES_MAX}"}}
        rests = {"type": "array", "maxItems": PIECES_MAX, "items": _TEXT, "description": texts.PIECES}
        test = {"type": "object", "properties": {
            "name": {**_TEXT, "description": "1 to 40 letters, digits, blanks and hyphens"}, **a_try,
            "output": {**_TEXT, "description": "the whole of DD OUT, line by line"}, "return_code": {"type": "integer"}, "rests_on": rests,
            "not_compared": {"type": "array", "description": "columns that differ from run to run, such as a date", "items": {
                "type": "object", "properties": {name: {"type": "integer"} for name in ("first", "last", "line")},
                "required": ["first", "last"]}}}, "required": ["name", "output"]}

        def words(name: str) -> Mapping[str, Any]:
            most, what = texts.FIELDS[name]
            return {**_TEXT, "description": f"at most {most} words: {what}"}

        def entries(name: str, one: Mapping[str, Any]) -> Mapping[str, Any]:
            most, what = texts.LISTS[name]
            return {"type": "array", "description": f"at most {most}: {what}", "maxItems": most, "items": one}
        file = {"type": "object", "properties": {"name": {**_TEXT, "description": "1 to 8 letters and digits, a letter first"},
                                                 "language": {**_TEXT, "enum": list(self.spoken.languages)}, "does": words("does")},
                "required": ["name", "language", "does"]}
        made: tuple[tuple[str, str, Mapping[str, Any], list[str], Callable[[dict[str, Any], str], Awaitable[str]]], ...] = (
            ("plan", texts.PLAN, {
                "goal": words("goal"), "assumed": entries("assumed", words("assumed")),
                "files": entries("files", file), "start": {**_TEXT, "description": "the file that the user will start"},
                "tests": entries("tests", test), "may_touch": words("may_touch"), "not_tested": entries("not_tested", words("not_tested"))},
             ["goal", "assumed", "files", "start", "tests", "may_touch", "not_tested"], self._plan),
            ("write_file", texts.WRITE_FILE, {"name": _TEXT, "text": {**_TEXT, "description": "all of its lines"}}, ["name", "text"], self._write),
            ("run_test", texts.RUN_TEST, {"test": {**_TEXT, "description": "the name of a shown test"}, **a_try}, [], self._run_test),
            ("ask_user", texts.ASK_USER, {"question": _TEXT, "meanwhile": {**_TEXT, "description": texts.MEANWHILE}}, ["question"], self._ask),
            ("report", texts.REPORT, {
                "report": _TEXT, "rests_on": {"type": "array", "maxItems": REPORT_PIECES, "items": _TEXT, "description": texts.RESTS_ON_THIS},
                "not_checked": {"type": "array", "minItems": 1, "maxItems": REPORT_OPEN, "items": _TEXT, "description": texts.NOT_CHECKED}},
             ["report", "rests_on", "not_checked"], self._report),
            ("stop_here", texts.STOP_HERE, {"why": _TEXT}, ["why"], self._cannot))
        return {name: Tool(name, about, {"type": "object", "properties": takes, "required": need, "additionalProperties": False}, run)
                for name, about, takes, need, run in made}

    async def _plan(self, args: dict[str, Any], call: str) -> str:
        rows = self.rows()
        if not any(body["call"] == call for body in of(rows, "proposal")):
            if same := _planned_before(rows, args):
                return same
            (users, wrong), said = tests_of(rows), users_words(rows)
            shown = [test for test in users if test.shown]
            try:
                draft = drafted(args, self.place.system, self.spoken.languages, shown)
            except NotUsable as fault:
                raise Refused(f"Not planned: {fault}.") from None
            again = [case.test.name for case in draft.cases if case_of(case.test) in wrong]
            places = list(read_texts(rows, said))
            draft = replace(draft.without(again), rests=tuple(with_source(places, one) for one in draft.rests if one.name not in again))
            self._once_without_source(rows, draft.rests)

            def with_tests(added: Sequence[AgreedTest] = (), one_new: bool = True) -> Proposal:
                added = [test for test in added if case_of(test) not in wrong]
                return draft.with_tests("\n".join((said, draft.goal, *draft.points)), users, added, one_new)
            proposal = await self._with_held(rows, draft, users, said, with_tests) if draft.cases or users or again else draft
            if unheard(self.rows()):  # its user may have brought a test, or taken one out, while the second writer wrote
                raise Refused(texts.HEAR_FIRST)
            use = {one.name: words for one in draft.files if (words := self.spoken.languages[one.language].use)}
            self.log.add(self.task, ("proposal", {
                "call": call, "code": proposal.code, "text": proposal.text, "own": len(draft.cases), "users": len(users), "use": use,
                "read": _read_there(proposal, places), "again": again}))
            rows = self.rows()
        body = next(body for body in reversed(of(rows, "proposal")) if body["call"] == call)
        proposal = proposal_from(body["text"])
        added = [case.test for case in proposal.cases[body["own"] + body["users"]:]]
        shown, held, again = [test for test in added if test.shown], sum(not test.shown for test in added), body.get("again", [])
        copies = len(tests) - body["own"] - len(again) if isinstance(tests := args.get("tests"), list) else 0
        return "\n".join([texts.PLANNED if proposal.cases else texts.TO_LOOK, *([texts.COPIES.format(n=copies)] if copies else []),
                          *([texts.WRONG_AGAIN.format(names=", ".join(again))] if again else []),
                          *([texts.ADDED_SHOWN.format(tests=tests_text(shown, proposal.start))] if shown else []),
                          *([texts.ADDED_HELD.format(n=held)] if held else []),
                          *([texts.AGAINST_OURS.format(pairs=pairs)] if (pairs := _against(proposal)) else [])])

    async def _with_held(self, rows: Sequence[Row], draft: Proposal, users: Sequence[AgreedTest], said: str,
                         with_tests: Callable[..., Proposal]) -> Proposal:
        """The plan with the tests of its user and of the second writer. That one writes them once, and anew only after new words of the user:
        else the model could plan until easier ones came."""
        stood = newest(rows, "proposal")
        theirs = [case.test for case in proposal_from(stood["text"]).cases[stood["own"] + stood["users"]:]] if stood else []
        if theirs and not _planned_last(rows)[1]:
            return with_tests(theirs, one_new=False)
        if not theirs:
            with contextlib.suppress(NotUsable):
                return with_tests()  # the user holds one back that is new to the model and tells enough
        titles = " and ".join(dict.fromkeys(self.spoken.languages[one.language].title for one in draft.files))
        site, shown = sites_words(rows, self.limits.window), [test for test in users if test.shown]
        heard = [said, *([texts.USER_SHOWS.format(tests=tests_text(shown))] if shown else []), *([texts.SITE_SAYS.format(reads=site)] if site else [])]
        try:
            return await self.second(titles, "\n\n".join(heard), with_tests)
        except (NotUsable, Cut) as fault:  # why is not told, because its words could hold something of a test that is held back
            refusal = texts.SECOND_CUT if isinstance(fault, Cut) else texts.NO_SECOND.format(start=draft.start)
            if not theirs and all(test.shown for test in users) and not any(body["content"] == refusal for body in of(rows, "message")):
                raise Refused(refusal) from None
            return with_tests(theirs, one_new=False)  # and the page says so where no test is new to the model

    def _once_without_source(self, rows: Sequence[Row], rests: Sequence[Rests], none: str = "") -> None:
        """Refuse a plan or a report once, when the words that it names stand nowhere, or with `none` when it names nothing."""
        missing = ", ".join(f'"{one.text}"' for one in rests if not one.source)
        told = tuple(text.partition("{")[0] for text in (texts.NO_SOURCE, texts.NO_PIECES))
        if (missing or none and not rests) and not any(str(body["content"]).startswith(told) for body in of(since(list(rows), "question"), "message")):
            raise Refused(texts.NO_SOURCE.format(pieces=missing) if missing else none)

    async def _write(self, args: dict[str, Any], call: str) -> str:
        rows = self.rows()
        proposal = proposal_of(rows)
        languages = {one.name: one.language for one in proposal.files} if proposal else {}
        name, text = str(args.get("name", "")).strip().upper(), args.get("text")
        if name not in languages:
            raise Refused(texts.NOT_A_FILE.format(name=name, names=", ".join(languages) or "none, because nothing is planned yet"))
        if not isinstance(text, str) or not text.strip():
            raise Refused('"text" must hold all lines of the file.')
        told = repaired(languages[name], text.replace("\r\n", "\n").rstrip("\n").split("\n"))
        body = {"name": name, "language": languages[name], "text": "\n".join(told.lines)}
        if next((one for one in reversed(of(rows, "file")) if one["name"] == name), None) != body:
            self.log.add(self.task, ("file", body))
        stored = texts.STORED.format(name=name, n=len(told.lines)) + (
            texts.REPAIRED.format(changed="; ".join(told.changed)) if told.changed else "")
        if not told.findings:
            return stored
        # The connector refuses these too, but only when the file is sent.
        found = Evidence(Ran.REFUSED, said=tuple(f"Line {one.line}: {one.text}" for one in told.findings), file=name)
        return stored + texts.FORM.format(fault=" ".join(found.said)) + await self._explained(found, {name: (languages[name], body["text"])}, name)

    async def _run_test(self, args: dict[str, Any], call: str) -> str:
        rows = self.rows()
        proposal = proposal_of(rows)
        if proposal is None:
            raise Refused(texts.BEFORE_PLAN)
        stored = files(rows, proposal)
        if missing := _not_written(proposal, stored):
            raise Refused(f"Not run: {missing}.")
        if name := args.get("test"):
            case = next((one for one in proposal.shown if one.test.name in (name, plain(str(name)))), None)
            if case is None:
                raise Refused(texts.NO_TEST.format(name=name, names=", ".join(one.test.name for one in proposal.shown)))
        else:
            start = str(args.get("start") or proposal.start).strip().upper()
            if not args or start not in stored:
                raise Refused(texts.TRY)
            try:
                case = Case(start, AgreedTest("a try", lines_of(args.get("input") or ""), (), argument=str(args.get("argument") or "")))
                check_test(case.test, 1)
            except (NotUsable, TypeError) as fault:
                raise Refused(f"Not run: {str(fault).removeprefix('test 1: ')}.") from None
        came = _came_before(rows, self._start(case, proposal, stored), call)
        found = came or await self._run(call, case, proposal, stored, keep=len(proposal.cases))
        wrote = self._wrote(proposal, case)
        ok, text = judged(case, found, wrote, self.place.system) if name else (False, tried(found, wrote, self.place.system))
        if came:
            return f"{texts.SAME_RUN}\n{text}"
        return text if ok else text + await self._explained(found, _with_languages(proposal, stored), case.start)

    async def _explained(self, found: Evidence, files_: Mapping[str, tuple[str, str]], start: str) -> str:
        """What the manuals say of files that were refused or of a run that broke off, if anything, and whether to ask the user for access."""
        if found.ran is Ran.ENDED and not found.return_code:
            return ""
        told = await self._explain(found.said, found.code or "", refused(found.said, files_, found.file or start, ours=never_ran(found)))
        rows = self.rows()
        shown = {body["id"] for body in of(rows, "job") if body["shown"]}
        n, names = no_access(body for body in of(rows, "ran") if body["id"] in shown)
        ask = n >= NO_ACCESS_RUNS and no_access([{"evidence": {"said": found.said, "code": found.code}}])[0]
        more = texts.ASK_FOR_ACCESS.format(system=self.place.system, n=n, names=some(names).replace(", ", "\n") or "it names no data set") if ask else ""
        return "".join(f"\n{one}" for one in (told, more) if one)

    def _wrote(self, proposal: Proposal, case: Case) -> str:
        spoken = self.spoken.languages.get(proposal.language_of(case.start))
        return spoken.wrote if spoken else "It wrote"

    async def _ask(self, args: dict[str, Any], call: str) -> str:
        """A question to its user. With the assumption for the time until the answer the work goes on; else the next words end the turn."""
        question, meanwhile = (str(args.get(name) or "").strip() for name in ("question", "meanwhile"))
        if not question:
            raise Refused('"question" must not be empty.')
        there = of(since(self.rows(), "question"), "asked")
        if any(one["question"] == question and one["call"] != call for one in there):
            return texts.SAME_QUESTION
        if not any(one["call"] == call for one in there):
            self.log.add(self.task, ("asked", {"question": question, "meanwhile": meanwhile, "call": call}))
        return texts.MEANWHILE_ON if meanwhile else texts.WAIT

    async def _cannot(self, args: dict[str, Any], call: str) -> str:
        """Why the goal cannot be reached; its next words end the turn."""
        if not (why := str(args.get("why") or "").strip()):
            raise Refused('"why" must not be empty.')
        if not any(one["call"] == call for one in of(self.rows(), "cannot")):
            self.log.add(self.task, ("cannot", {"why": why, "call": call}))
        return texts.ENDS

    async def _report(self, args: dict[str, Any], call: str) -> str:
        """The report for its user, with the lines that hold what it names, and what it says it did not check; its next words end the turn."""
        rows = self.rows()
        if not any(one["call"] == call for one in of(rows, "report")):
            pieces, open_ = (_listed(args.get(name)) for name in ("rests_on", "not_checked"))
            if not (text := str(args.get("report") or "").strip()):
                raise Refused('"report" must hold the whole report.')
            if not open_:
                raise Refused('"not_checked" must name at least one thing that you did not check.')
            places = [*read_texts(rows, users_words(rows)), *run_texts(rows)]
            rests = [with_source(places, Rests("", one)) for one in pieces[:REPORT_PIECES]]
            self._once_without_source(rows, rests, texts.NO_PIECES)
            self.log.add(self.task, ("report", {"call": call, "report": text, "rests": [asdict(one) for one in rests], "not_checked": open_[:REPORT_OPEN]}))
        return texts.REPORTED

    # The runs

    def _start(self, case: Case, proposal: Proposal, stored: Mapping[str, str]) -> dict[str, Any]:
        """What a run of a case is sent, but for its id."""
        alone = {name for name, one in self.spoken.languages.items() if one.only_started}
        sent = [{"name": one.name, "language": one.language, "text": stored[one.name]} for one in proposal.files
                if one.language not in alone or one.name == case.start]
        return {"system": self.place.system, "files": sent, "start": case.start, "argument": case.test.argument, "input": list(case.test.input)}

    def _hangs(self, stored: Mapping[str, str]) -> bool:
        """Whether the last run of files that are still the same had to be ended by somebody, so that they would only hang again."""
        rows = self.rows()
        ran = {body["id"]: body for body in of(rows, "ran")}
        same = [ran[body["id"]] for body in of(rows, "sent") if body["id"] in ran and all(stored.get(one["name"]) == one["text"] for one in body["files"])]
        return bool(same) and bool(same[-1].get("late")) and same[-1]["evidence"]["ran"] != Ran.ENDED

    async def _run(self, work: str, case: Case, proposal: Proposal, stored: Mapping[str, str], keep: int = 0) -> Evidence:
        """What one start of exactly these files gives, in data sets of its own. `work` names what it is for: after a restart, or when an
        answer was lost, the same work is the same run. Runs come one after another, and `keep` of them are left for later. When the place
        was at fault the work is done once more, under a new id, which counts too."""
        run = self._start(case, proposal, stored)
        while True:
            rows = self.rows()
            jobs, ended = of(rows, "job"), {body["id"]: evidence_of(body["evidence"]) for body in of(rows, "ran")}
            job = next((one for one in jobs if one["id"] not in ended), None)
            if job is None:
                await self._clear(rows)  # also what the last run of all left, when the worker died before it was deleted
                done = [ended[one["id"]] for one in jobs if one["work"] == work]
                if done and (not not_tested(done[-1]) or sum(one["work"] == work for one in of(since(rows, *TURN), "job")) > 1):
                    return done[-1]
                if len(runs_of(rows)) >= self.limits.jobs - keep:
                    raise Refused(texts.KEPT.format(n=keep) if keep else texts.NO_RUN)
                used = {body["id"] for _, (_, body, _) in self.log.all("job")}
                run_id, mark = next(pair for pair in iter(new_run, None) if pair.id not in used)
                job = {"id": run_id, "work": work, "shown": case.test.shown, "test": case.test.name}
                self.log.add(self.task, ("sent", {"id": run_id, "mark": mark, **run}), ("job", job))
            await self._finish(job)

    async def _finish(self, job: Mapping[str, Any]) -> None:
        """Send a run, or after a restart send the same one again, and write down how it ended. While it goes on there, or nothing is known of it,
        it is never given up: then the task waits for its user, and the same run is looked at again."""
        sent = next(body for body in of(self.rows(), "sent") if body["id"] == job["id"])
        evidence: Mapping[str, Any] = NOT_KNOWN
        where: Mapping[str, Any] = {}
        taken = True

        async def look() -> Seen:
            nonlocal where
            if not where.get("number"):  # not confirmed: only a start sends a job that is not there
                where = await self.place.start(sent)
            seen = await self.place.look(sent)
            where = seen.job
            return seen
        try:
            seen = await self._until("refused", job["id"], look, lambda seen: seen.state not in ("waiting", "running"))
            if seen.state in ("waiting", "running"):
                raise Stop("run", texts.RUN_LONG.format(system=self.place.system, minutes=f"{self.limits.run_minutes:g}",
                                                         job=" ".join(filter(None, (where.get("name"), where.get("number")))) or job["id"]))
            evidence = seen.evidence or NOT_KNOWN
        except CannotRun as fault:
            evidence, taken = {"ran": Ran.REFUSED, "said": [fault.text], "file": fault.file or None}, False
        except OtherRun:
            pass
        self.log.add(self.task, ("ran", {"id": job["id"], "evidence": evidence, "sent": taken, "job": where, "late": _late(self.rows())}))
        await self._clear(self.rows())
        if evidence["ran"] == Ran.NOT_STARTED and evidence.get("said"):  # no other run changes that
            raise Stop("system", texts.LACKS.format(system=self.place.system, said=" ".join(evidence["said"])))

    async def _clear(self, rows: Sequence[Row]) -> None:
        """Delete what ended runs left, so that no later run can read a held-back test there; `Stop` when something of it stays."""
        for run_id, (number, over) in left_of(rows).items():
            if kept := await self._until("kept", run_id, partial(self._delete, run_id, number, over), lambda kept: kept is None):
                raise self._stop("kept", kept.names, "in_use")
            self.log.add(self.task, ("cleared", {"id": run_id}))

    async def _delete(self, run_id: str, number: str | None, over: bool) -> Kept | None:
        """What a job of the run still holds. `NotReady` for what z/OS refused to delete."""
        kept = await self.place.delete(run_id, number)
        if kept and kept.refused(over):
            raise NotReady(kept.why, left=kept.names, what=kept.what)
        return kept

    async def _until[T](self, kind: str, run_id: str, ask: Callable[[], Awaitable[T]], ended: Callable[[T], bool]) -> T:
        """`asked`, for a run. What z/OS refuses is a row of this `kind`, and it is sent no more than REFUSALS times until its user writes again,
        also by a worker that starts anew. After "not authorized" it is not sent again at all, as a read is not: refusals add up, and can suspend
        the user of the jobs."""
        def may_send() -> None:
            told = [body for body in of(since(self.rows(), *TURN), kind) if body["id"] == run_id]
            if told and (len(told) >= REFUSALS or told[-1]["why"] == "not_authorized"):
                raise self._stop(kind, told[-1]["left"], told[-1]["why"], told[-1]["what"], len(told))

        async def once() -> T:
            may_send()
            try:
                return await ask()
            except NotReady as fault:
                if fault.why in COUNTED:
                    self.log.add(self.task, (kind, {"id": run_id, "why": fault.why, "what": fault.what, "left": list(fault.left)}))
                    may_send()
                raise
        return await asked(self.log, self.task, self.place.system, once, ended, self.limits, self._sleep, self._may, run_id, slower=kind == "kept")

    def _stop(self, kind: str, names: Sequence[str], why: str, what: str = "", n: int = 0) -> Stop:
        """The task waits for its user, because a run was `refused` or its data were `kept`."""
        why = texts.why_not(self.place.system, why, what)
        if kind == "kept":
            return Stop("left", texts.LEFT.format(names=", ".join(names), why=why))
        return Stop("refused", texts.RUN_REFUSED.format(why=why, times="once" if n == 1 else f"{n} times"))

    async def gate(self, may: bool) -> str | None:
        """The model says that it is done: what is missing, or None when its turn ends. Its files are handed in when all are written and no check
        has seen them like this since its user's last words, or, after a report, when none has seen them at all. When every shown test passed and
        a held-back one did not, the model hears of it once; after that the user says who is wrong."""
        rows = self.rows()
        now, proposal, told = since(rows, "question"), proposal_of(rows), reported(rows) is not None
        if of(now, "cannot") or needs_an_answer(now):
            return None
        if proposal is None or not proposal.cases:  # there is nothing that could pass
            return None if told or not may else texts.NOT_HANDED_IN.format(fault=texts.NOTHING_THERE)
        stored, found = files(rows, proposal), verdict(rows, proposal)
        if passed(found) or told and found:  # and nothing has changed since
            return None
        if not of(since(rows, "message"), "hand_in"):  # else it was at this hand-in when the worker ended
            checked = found if any(body == found for body in of(now, "verdict")) else None
            if checked and not faults_of(checked):  # the rest is for its user to say
                return None
            fault = _not_written(proposal, stored) or (texts.CANNOT_PASS.format(pairs=pairs) if (pairs := _against(proposal)) else "") or (
                texts.NOT_CHANGED if checked else texts.HUNG if self._hangs(stored) else "")
            if fault:
                return texts.NOT_HANDED_IN.format(fault=fault) if may and not told else None
            self.log.add(self.task, ("hand_in", None))
        more = may and not told and len(of(since(self.rows(), "question"), "hand_in")) < self.limits.hand_ins
        found = newest(since(rows, "message"), "verdict")
        if found is None:
            found = await self._check(proposal, stored)
            if found is None:  # its user wrote something, which the model reads first
                return None
            self.log.add(self.task, ("verdict", found))
        if faults := faults_of(found):
            own = texts.OWN_FAILED.format(names=", ".join(names)) if (names := only_own_failed(rows, proposal, found)) else ""
            return texts.FAILED.format(faults=fit("\n\n".join(faults), self.limits.one_result)) + own if more else None
        failed, times = held_failures(found), sum(one["agreed"] == proposal.code and bool(held_failures(one)) for one in of(self.rows(), "verdict"))
        if not failed or not more or times > 1:
            return None
        what = "The held-back test" if len(proposal.held) == 1 else f"{len(failed)} of the {len(proposal.held)} held-back tests"
        return texts.FAILED.format(faults=texts.HELD_FAILED.format(what=what))

    async def _check(self, proposal: Proposal, stored: Mapping[str, str]) -> Mapping[str, Any] | None:
        """Every test in a new run on exactly the files as they are, the held-back ones only once every shown one passed, and none after one that
        could not run at all or had to be ended. No earlier run counts. None when its user wrote something before all had run."""
        number, stopped = len(of(self.rows(), "hand_in")), False
        results: list[dict[str, Any]] = []
        for case in (*proposal.shown, *proposal.held):
            if unheard(self.rows()):
                return None
            name, shown, ok, why, more = case.test.name, case.test.shown, None, "", ""
            if not stopped and (shown or all(one["passed"] for one in results if one["shown"])):
                with contextlib.suppress(Refused):  # no run is left, which only the user can change
                    seen = await self._run(f"{number}:{case.start}:{name}", case, proposal, stored)
                    ok, why = judged(case, seen, self._wrote(proposal, case), self.place.system)
                    more = await self._explained(seen, _with_languages(proposal, stored), case.start) if shown and ok is False else ""
                    stopped = never_ran(seen) or self._hangs(stored)
            results.append({"test": name, "shown": shown, "passed": ok, "why": why, "more": more})
        return {"tree": tree(proposal, stored), "agreed": proposal.code, "results": results}

    def begins(self, note: str, room: int) -> tuple[str, str]:
        """What a conversation holds after a compaction besides its newest steps, from the rows and in at most so many characters: before these the
        plan, the files as they are, the last findings, what was asked and reported, what was read and the model's own `note`; behind them what may
        be changed and what the user said, because a rule that stands far back is forgotten. Each has a bound of its own, so none grows from one
        compaction to the next."""
        rows, room = self.rows(), max(room, ROOM_MIN)
        share = min(room // 8, SHARE_CHARS)
        proposal, new = proposal_of(rows), len(unheard(rows))
        goal, _, looked = str(of(rows, "question")[0]["content"]).partition(f"\n\n{texts.FIRST_LOOK}\n")
        said = _each([goal, *(str(body["content"]) for body in of(rows, "question")[1:])], share)
        may = (texts.ONLY_THIS.format(system=self.place.system, may_touch=proposal.may_touch) if proposal
               else texts.NOTHING_RUNS.format(system=self.place.system))
        behind = texts.FROM_HERE.format(may=may, words="\n".join(f"- {one}" for one in said[:len(said) - new]))
        behind += texts.NEW_WORDS.format(words="\n".join(f"- {one}" for one in said[len(said) - new:])) if new else ""
        about = [fit("\n".join(self._as_planned(rows, proposal)), 2 * share)] if proposal else []
        about += [f"{head}\n{fit(text, share // 2)}" for head, text in self._told_so_far(rows)]
        reads = self._reads_listed(rows, min(share, LIST_CHARS))
        brought = [f"{texts.FIRST_LOOK}\n{fit(looked, share)}"] if looked else []
        note = texts.SUMMARY.format(note=fit(note, min(share, LIST_CHARS))) if note.strip() else texts.NO_SUMMARY
        stored = files(rows, proposal) if proposal else {}
        left = room - sum(map(len, (behind, note, *about, *reads, *brought)))
        each = max(0, min(left // 2, FILES_CHARS)) // max(1, len(stored))
        written = [f"{one.name} ({one.language}): {one.does}." + (f"\n```\n{fit(stored[one.name], each)}\n```" if one.name in stored else " not written yet")
                   for one in proposal.files] if proposal else []
        return texts.GO_ON.format(state="\n".join([*about, *written, *brought, *reads]), note=note), behind

    def _as_planned(self, rows: list[Row], proposal: Proposal) -> list[str]:
        """The plan that stands, and what the last check found."""
        found = verdict(rows, proposal)
        faults = faults_of(found) if found else []
        return [texts.PLAN_NOW.format(code=proposal.code, stands=texts.HAS_PASSED if passed(found) else ""), f"Goal: {proposal.goal}", "Assumed:",
                *proposal.points, f"The user will start: {proposal.start}", f"It may change: {proposal.may_touch}", "Not tested:", proposal.not_tested,
                "The tests that you may see:", *(tests_text([case.test], case.start) for case in proposal.shown),
                f"Held back from you: {len(proposal.held)}.", *(["The last check found:", *faults] if faults else [])]

    def _told_so_far(self, rows: list[Row]) -> list[tuple[str, str]]:
        """What the user was asked and has not answered, with what the model takes as true until then, and the report that they have. Words that no
        reply has taken up may be the answer, so the question stands beside them."""
        asked_ = [f"- {body['question']} - {body['meanwhile']}" for body in of(since(taken_up(rows), "question"), "asked") if body.get("meanwhile")]
        report = reported(rows)
        return [*([(texts.YOU_ASKED, "\n".join(asked_))] if asked_ else []), *([(texts.YOU_REPORTED, report["report"])] if report else [])]

    def _reads_listed(self, rows: list[Row], most: int) -> list[str]:
        """What was read, each thing once and as it was last read, and where its text is kept. The newest are listed, up to so many characters."""
        copies = [one for reads in standing(rows).values() for one in reads]
        last: dict[tuple[str, ...], Mapping[str, Any]] = {}
        for body in of(rows, "read"):
            if "copy" not in body:
                last.pop(of_what := (body["source"], body["tool"], body["what"]), None)
                last[of_what] = body  # so the newest stands last
        lines: list[str] = []
        for body in reversed(last.values()):
            line = f"- {body['at']} {bare(body['source'])}, {body['tool']} {body['what']}: {'; '.join(body['came'])}" + (
                copy_texts.IS_KEPT.format(first=(kept := body["kept"])["first"], last=kept["first"] + kept["lines"] - 1) if body in copies else "")
            most -= len(line) + 1
            if most < 0:
                break
            lines.append(line)
        older = [texts.OLDER_READS.format(n=len(last) - len(lines))] if len(lines) < len(last) else []
        return [texts.READS_LISTED, *older, *reversed(lines)] if last else []


def _each(said: Sequence[str], most: int) -> list[str]:
    """The words of its user, which together may have so many characters: the short ones whole, and of the long ones each the same share."""
    left, longest = most, 0
    for n, one in enumerate(ordered := sorted(said, key=len)):
        longest = left // (len(ordered) - n)
        left -= min(len(one), longest)
    return [one if len(one) <= longest else one[:longest * 2 // 3] + texts.WORDS_CUT.format(n=len(one) - longest * 2 // 3 - longest // 3)
            + one[len(one) - longest // 3:] for one in said]


def _of_its_user(row: Row) -> bool:
    """Whether a row came from its user, which can be while it works, and is no step of the work."""
    return row.kind in ("order", "question", "tests", "wrong") or row.kind == "proposal" and not row.body["call"]


def _worked_at(rows: Sequence[Row]) -> float:
    """The time of the newest row of the work itself, or of the word of its user that set it going again. What its user writes while it works
    gives a run no longer time."""
    at = next(n for n in reversed(range(len(rows))) if not _of_its_user(rows[n]) or n == 0)
    return next((row.at for row in rows[at:] if row.kind in TURN), rows[at].at) if rows[at].kind in ("stopped", "end") else rows[at].at


def silence(rows: Sequence[Row]) -> tuple[float, str, str] | None:
    """Since when nothing was learned from the system of a task, as the end of its rows says, and of which run and why. Words of its user do not end it."""
    quiet: list[Row] = []
    for row in reversed(rows):
        if row.kind == "silent" and row.body["why"]:
            quiet.append(row)
        elif not _of_its_user(row):
            break
    return (quiet[-1].at, quiet[0].body["id"], quiet[0].body["why"]) if quiet else None


async def asked[T](log: Log, task: str, system: str, ask: Callable[[], Awaitable[T]], ended: Callable[[T], bool], limits: Limits,
                   sleep: Callable[[float], Awaitable[None]], may: Callable[[], None], run_id: str = "", slower: bool = False) -> T:
    """The connector's answer, asked again until it has `ended` or the time is over: the last one then. The time counts from the newest row, so a
    restart does not begin it anew; and that no answer comes, and why, is a row, and so is the end of that, since nothing was known until then.
    `Stop` when none came for that long, or when the worker `may` not act for its user any more. The pauses grow while no answer comes, and with
    `slower` also while it has not ended."""
    within, wait = limits.run_minutes * 60, limits.look_s
    while True:
        may()
        try:
            last = await ask()
        except NotReady as fault:
            why = texts.why_not(system, fault.why, fault.what)
            if fault.final:
                raise Stop("connector", texts.CONNECTOR.format(why=why)) from None
            if fault.why not in COUNTED:
                quiet = silence(log.rows(task))
                if quiet is None or quiet[2] != fault.why:
                    log.add(task, ("silent", {"id": run_id, "why": fault.why}))
                if quiet and log.clock() - quiet[0] > within:  # it would keep its place at work from goals on other systems
                    raise Stop("silent", texts.GONE_SILENT.format(system=system, minutes=f"{limits.run_minutes:g}", why=why)) from None
            wait = min(2 * wait, SILENT_S)
        else:
            rows = log.rows(task)
            if (quiet := silence(rows)) and quiet[1] == run_id:
                log.add(task, ("silent", {"id": run_id, "why": ""}))
                rows = log.rows(task)
            wait = min(2 * wait, SILENT_S) if slower else limits.look_s
            if ended(last) or log.clock() > _worked_at(rows) + within:
                return last
        await sleep(wait)


def _not_written(proposal: Proposal, stored: Mapping[str, str]) -> str:
    """Which files are missing, in words for the model, or ""."""
    missing = [one.name for one in proposal.files if one.name not in stored]
    return texts.NOT_WRITTEN.format(names=f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'}") if missing else ""


def _listed(value: object) -> list[str]:
    """The texts of a list, and a text alone as a list of one."""
    return [text for one in (value if isinstance(value, list) else [value or ""]) if (text := str(one).strip())]


def _against(proposal: Proposal) -> str:
    """The pairs of tests that the model may see and that no program can pass both, in words for it, or ""."""
    return ", ".join(f"{one} and {other}" for one, other in replace(proposal, cases=proposal.shown).against())


def _with_languages(proposal: Proposal, stored: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    return {name: (proposal.language_of(name), text) for name, text in stored.items()}
