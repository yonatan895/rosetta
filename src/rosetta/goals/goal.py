"""A goal that ends in programs which passed the agreed tests (ADR-0029).

The model decides what to read, what to write, what to try and when it hands in. The user agrees, and to every change of the agreement
again. This module holds what may depend on neither: that nothing runs before the yes, which files a run gets, that one piece of work is one
run, what a run showed, and whether the end is reached. All of it is read from the rows of the log.
"""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import replace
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
from rosetta.coding_loop.evidence import Evidence, Ran, compare
from rosetta.coding_loop.proposal import written
from rosetta.coding_loop.run_ids import new_run
from rosetta.goals import copy_texts, texts
from rosetta.goals.agreement import (
    PIECES_MAX,
    Case,
    Proposal,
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
from rosetta.goals.loop import Refused, Stop, Tool, args_of, calls_of, fit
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
from rosetta.goals.rests import Source, read_texts, with_source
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
_TEXT: Mapping[str, Any] = {"type": "string"}
type Second = Callable[[str, str, Callable[[Sequence[AgreedTest]], Proposal]], Awaitable[Proposal]]
type Explain = Callable[[Sequence[str], str, Sequence[Statement]], Awaitable[str]]


def brought(rows: Sequence[Row]) -> list[AgreedTest]:
    """The tests of its user: those of the goal, then those of each answer."""
    return [test_of(one) for body in (rows[0].body, *of(rows, "tests")) for one in body["tests"]]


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


def limits_of(rows: Sequence[Row], limits: Limits) -> Limits:
    """What counts for this goal: what its user agreed to goes before the settings of now."""
    proposal = agreed(rows)
    return replace(limits, **dict(proposal.limits)) if proposal else limits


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
    """The newest proposal, agreed to or not."""
    body = newest(rows, "proposal")
    return replace(proposal_from(body["text"]), kept=body["code"]) if body else None


def agreed(rows: Sequence[Row]) -> Proposal | None:
    """The newest proposal, if the newest yes names exactly this one and no other was made since, because its user has then moved away from it;
    without the tests that the yes leaves out."""
    found, yes = proposal_of(rows), newest(rows, "yes")
    if not found or not yes or any(code != yes["code"] for code in (found.code, *(body["code"] for body in of(since(list(rows), "yes"), "proposal")))):
        return None
    return found.without(yes["without"])


def with_users(rows: Sequence[Row], stands: Proposal, tests: Sequence[AgreedTest]) -> Mapping[str, Any]:
    """The proposal that `stands` as a new one that has also these `tests` of its user. No model takes part, so it can wait for the yes at once."""
    body: Mapping[str, Any] = of(rows, "proposal")[-1]
    names = [case.test.name for case in proposal_from(body["text"]).cases]
    own, users = (sum(case.test.name in some_ for case in stands.cases) for some_ in (names[:body["own"]], names[body["own"]:body["own"] + body["users"]]))
    made = stands.also(tests, own + users)
    read = _read_there(made, read_texts(rows, users_words(rows)))
    return {**body, "call": "", "code": made.code, "text": made.text, "own": own, "users": users + len(tests), "read": read}


def _read_there(proposal: Proposal, places: Iterable[Source]) -> list[str]:
    """The held-back tests whose case the model has read on the site. The second writer reads it as well, and may take an example from it."""
    there = [place.text for place in places if not place.manual]
    return [case.test.name for case in proposal.held if any(given_in(text, case.test) for text in there)]


def may_run(rows: Sequence[Row]) -> Proposal | None:
    """What was agreed to, until all of it passed and its user then wishes for something: that is another agreement, with a yes of its own."""
    return None if of(since(list(rows), "yes"), "wish") else agreed(rows)


def files(rows: Sequence[Row], proposal: Proposal) -> dict[str, str]:
    """The newest text of each file of the proposal, in the language that it has there."""
    known = {(body["name"], body["language"]): body["text"] for body in of(rows, "file")}
    return {one.name: known[one.name, one.language] for one in proposal.files if (one.name, one.language) in known}


def tree(proposal: Proposal, texts_: Mapping[str, str]) -> str:
    """Names exactly these files in these languages."""
    return checksum(json.dumps([[one.name, one.language, texts_.get(one.name)] for one in proposal.files]))


def verdict(rows: Sequence[Row], proposal: Proposal) -> Mapping[str, Any] | None:
    """The newest check of all agreed tests on exactly the files as they are now."""
    now = tree(proposal, files(rows, proposal))
    return next((body for body in reversed(of(rows, "verdict")) if body["tree"] == now and body["agreed"] == proposal.code), None)


def _proposed_before(rows: Sequence[Row], args: Mapping[str, Any]) -> str:
    """The answer to a call that proposes the newest proposal once more. "" for another one, and once its user has said something that the second
    writer of the tests has not heard."""
    at = max((n for n, row in enumerate(rows) if row.kind == "proposal" and row.body["call"]), default=None)  # the model made this one
    if at is None or any(one.get("text") for one in of(rows[at:], "order")):
        return ""
    if args_of(next(one for one in calls_of(of(rows, "message")) if one["id"] == rows[at].body["call"])) != args:
        return ""
    return (texts.SAME_AGREED if agreed(rows) else texts.SAME_PROPOSAL).format(code=(newest(rows, "proposal") or {})["code"])


def _came_before(rows: Sequence[Row], run: Mapping[str, Any], call: str) -> Evidence | None:
    """What came of exactly this run since the last word of its user, when the model may see that run and it was not for this very call."""
    sent = {body["id"]: body for body in of(rows, "sent")}
    seen = {body["id"] for body in of(rows, "job") if body["shown"] and body["work"] != call}
    found = [evidence_of(body["evidence"]) for body in of(since(list(rows), *TURN), "ran") if body["id"] in seen and run.items() <= sent[body["id"]].items()]
    return found[-1] if found and not not_tested(found[-1]) else None


def passed(found: Mapping[str, Any] | None) -> bool:
    return found is not None and all(one["passed"] for one in found["results"])


def held_failures(found: Mapping[str, Any] | None) -> list[str]:
    """The held-back tests that a check found to fail. They run only once every shown one passed."""
    return [one["test"] for one in found["results"] if one["passed"] is False and not one["shown"]] if found else []


def faults_of(found: Mapping[str, Any]) -> list[str]:
    """What the model is told of a check: why each shown test failed."""
    return [one["why"] + one["more"] for one in found["results"] if one["passed"] is False and one["shown"]]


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
        point = {"type": "object", "properties": {**{name: words(name) for name in ("point", "proposed")}, "rests_on": rests}, "required": ["point", "proposed"]}
        file = {"type": "object", "properties": {"name": {**_TEXT, "description": "1 to 8 letters and digits, a letter first"},
                                                 "language": {**_TEXT, "enum": list(self.spoken.languages)}, "does": words("does")},
                "required": ["name", "language", "does"]}
        made: tuple[tuple[str, str, Mapping[str, Any], list[str], Callable[[dict[str, Any], str], Awaitable[str]]], ...] = (
            ("propose", texts.PROPOSE, {
                "goal": words("goal"), "to_decide": entries("to_decide", point), "assumed": entries("assumed", words("assumed")),
                "files": entries("files", file), "start": {**_TEXT, "description": "the file that the user will start"},
                "tests": entries("tests", test), "may_touch": words("may_touch"), "not_tested": entries("not_tested", words("not_tested"))},
             ["goal", "to_decide", "assumed", "files", "start", "tests", "may_touch", "not_tested"], self._propose),
            ("write_file", texts.WRITE_FILE, {"name": _TEXT, "text": {**_TEXT, "description": "all of its lines"}}, ["name", "text"], self._write),
            ("run_test", texts.RUN_TEST, {"test": {**_TEXT, "description": "the name of a shown test"}, **a_try}, [], self._run_test),
            ("ask_user", texts.ASK_USER, {"question": _TEXT}, ["question"], partial(self._say, "asked", "question", texts.WAIT)),
            ("stop_here", texts.STOP_HERE, {"why": _TEXT}, ["why"], partial(self._say, "cannot", "why", texts.ENDS)))
        return {name: Tool(name, about, {"type": "object", "properties": takes, "required": need, "additionalProperties": False}, run)
                for name, about, takes, need, run in made}

    async def _propose(self, args: dict[str, Any], call: str) -> str:
        rows = self.rows()
        if not any(body["call"] == call for body in of(rows, "proposal")):
            if same := _proposed_before(rows, args):
                return same
            users, said = brought(rows), users_words(rows)
            shown = [test for test in users if test.shown]
            try:
                # A wish makes the code another one, so that an old yes is not taken for the new proposal, however alike they are.
                draft = replace(drafted(args, self.place.system, self.spoken.languages, self.limits.agreed(), shown),
                                task=f"{self.task}.{len(of(rows, 'wish'))}")
            except NotUsable as fault:
                raise Refused(f"Not proposed: {fault}.") from None
            places = list(read_texts(rows, said))
            draft = replace(draft, rests=tuple(with_source(places, one) for one in draft.rests))
            missing, refusal = [f'"{one.text}"' for one in draft.rests if not one.source], texts.NO_SOURCE.partition("{")[0]
            if missing and not any(str(body["content"]).startswith(refusal) for body in of(since(rows, "question"), "message")):
                raise Refused(texts.NO_SOURCE.format(pieces=", ".join(missing)))

            def with_tests(added: Sequence[AgreedTest] = (), one_new: bool = True) -> Proposal:
                return draft.with_tests("\n".join((said, draft.goal, *draft.points)), users, added, one_new)
            stood, proposal = newest(rows, "proposal"), None
            if not stood or len(proposal_from(stood["text"]).cases) == stood["own"] + stood["users"]:  # else what the second writer added would be gone
                with contextlib.suppress(NotUsable):
                    proposal = with_tests()
            if proposal is None:  # the user holds none back, or none that is new to the model and tells enough
                titles = " and ".join(dict.fromkeys(self.spoken.languages[one.language].title for one in draft.files))
                site = sites_words(rows, self.limits.window)
                heard = [said, *([texts.USER_SHOWS.format(tests=tests_text(shown))] if shown else []),
                         *([texts.SITE_SAYS.format(reads=site)] if site else [])]
                try:
                    proposal = await self.second(titles, "\n\n".join(heard), with_tests)
                except NotUsable:  # why is not told, because its words could hold something of a test that is held back
                    refusal = texts.NO_SECOND.format(start=draft.start)
                    if all(test.shown for test in users) and not any(body["content"] == refusal for body in of(rows, "message")):
                        raise Refused(refusal) from None
                    proposal = with_tests(one_new=False)  # and the page says that no test is new to the model
            use = {one.name: words for one in draft.files if (words := self.spoken.languages[one.language].use)}
            self.log.add(self.task, ("proposal", {
                "call": call, "code": proposal.code, "text": proposal.text, "own": len(draft.cases), "users": len(users), "use": use,
                "read": _read_there(proposal, places)}))
            rows = self.rows()
        body = next(body for body in reversed(of(rows, "proposal")) if body["call"] == call)
        proposal = proposal_from(body["text"])
        added = [case.test for case in proposal.cases[body["own"] + body["users"]:]]
        shown, held = [test for test in added if test.shown], sum(not test.shown for test in added)
        copies = len(tests) - body["own"] if isinstance(tests := args.get("tests"), list) else 0
        return "\n".join([texts.PROPOSED, *([texts.COPIES.format(n=copies)] if copies else []), *([texts.ADDED_SHOWN.format(tests=tests_text(shown, proposal.start))] if shown else []),
                          *([texts.ADDED_HELD.format(n=held)] if held else []), texts.TELL])

    async def _write(self, args: dict[str, Any], call: str) -> str:
        rows = self.rows()
        proposal = proposal_of(rows)
        if agreed(rows) and not may_run(rows):
            raise Refused(texts.NOT_STORED)
        languages = {one.name: one.language for one in proposal.files} if proposal else {}
        name, text = str(args.get("name", "")).strip().upper(), args.get("text")
        if name not in languages:
            raise Refused(texts.NOT_A_FILE.format(name=name, names=", ".join(languages) or "none, because nothing is proposed yet"))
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
        proposal = may_run(rows)
        if proposal is None:
            raise Refused(texts.BEFORE_YES)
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

    async def _say(self, kind: str, key: str, answer: str, args: dict[str, Any], call: str) -> str:
        """What the model asks its user, or why it cannot go on; its next words end the turn."""
        if not (words := str(args.get(key) or "").strip()):
            raise Refused(f'"{key}" must not be empty.')
        if not any(one["call"] == call for one in of(self.rows(), kind)):
            self.log.add(self.task, (kind, {key: words, "call": call}))
        return answer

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
        has seen them like this since its user's last words. When every shown test passed and a held-back one did not, the model hears of it
        once; after that the user says who is wrong."""
        rows = self.rows()
        now = since(rows, "question")
        if any(row.kind in ("asked", "cannot") for row in now) or (proposal := may_run(rows)) is None:
            return None
        stored = files(rows, proposal)
        if not of(since(rows, "message"), "hand_in"):  # else it was at this hand-in when the worker ended
            checked = next((body for body in reversed(of(now, "verdict")) if (body["tree"], body["agreed"]) == (tree(proposal, stored), proposal.code)), None)
            if checked and not faults_of(checked):  # the rest is for its user to say
                return None
            if fault := _not_written(proposal, stored) or (texts.NOT_CHANGED if checked else texts.HUNG if self._hangs(stored) else ""):
                return texts.NOT_HANDED_IN.format(fault=fault) if may else None
            self.log.add(self.task, ("hand_in", None))
        more = may and len(of(since(self.rows(), "question"), "hand_in")) < self.limits.hand_ins
        found = newest(since(rows, "message"), "verdict")
        if found is None:
            found = await self._check(proposal, stored)
            self.log.add(self.task, ("verdict", found))
        if faults := faults_of(found):
            return texts.FAILED.format(faults=fit("\n\n".join(faults), self.limits.one_result)) if more else None
        failed, told = held_failures(found), sum(one["agreed"] == proposal.code and bool(held_failures(one)) for one in of(self.rows(), "verdict"))
        if not failed or not more or told > 1:
            return None
        what = "The held-back test" if len(proposal.held) == 1 else f"{len(failed)} of the {len(proposal.held)} held-back tests"
        return texts.FAILED.format(faults=texts.HELD_FAILED.format(what=what))

    async def _check(self, proposal: Proposal, stored: Mapping[str, str]) -> Mapping[str, Any]:
        """Every agreed test in a new run on exactly the files as they are, the held-back ones only once every shown one passed, and none after
        one that could not run at all or had to be ended. No earlier run counts."""
        number, stopped = len(of(self.rows(), "hand_in")), False
        results: list[dict[str, Any]] = []
        for case in (*proposal.shown, *proposal.held):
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
        """What a conversation holds after a compaction besides its newest steps, from the rows and in at most so many characters: before these what
        was agreed, the files as they are, the last findings, what was read and the model's own `note`; behind them what may be changed and what the
        user said, because a rule that stands far back is forgotten. Each has a bound of its own, so none grows from one compaction to the next."""
        rows, room = self.rows(), max(room, ROOM_MIN)
        share = min(room // 8, SHARE_CHARS)
        proposal, asked = agreed(rows) or proposal_of(rows), [str(body["content"]) for body in of(rows, "question")]
        goal, _, looked = "\n".join(asked[:1]).partition(f"\n\n{texts.FIRST_LOOK}\n")
        may = (texts.ONLY_THIS.format(system=self.place.system, may_touch=proposal.may_touch) if proposal and may_run(rows)
               else texts.MAY_NOT_RUN.format(system=self.place.system))
        behind = texts.FROM_HERE.format(may=may, words=fit("\n".join(f"- {one}" for one in (goal, *asked[1:])), share))
        about = [fit("\n".join(self._agreement(rows, proposal)), 2 * share)] if proposal else []
        reads = self._reads_listed(rows, min(share, LIST_CHARS))
        brought = [f"{texts.FIRST_LOOK}\n{fit(looked, share)}"] if looked else []
        note = texts.SUMMARY.format(note=fit(note, min(share, LIST_CHARS))) if note.strip() else texts.NO_SUMMARY
        stored = files(rows, proposal) if proposal else {}
        left = room - sum(map(len, (behind, note, *about, *reads, *brought)))
        each = min(left // 2, FILES_CHARS) // max(1, len(stored))
        written = [f"{one.name} ({one.language}): {one.does}." + (f"\n```\n{fit(stored[one.name], each)}\n```" if one.name in stored else " not written yet")
                   for one in proposal.files] if proposal else []
        return texts.GO_ON.format(state="\n".join([*about, *written, *brought, *reads]), note=note), behind

    def _agreement(self, rows: list[Row], proposal: Proposal) -> list[str]:
        """What was agreed or is proposed, and what the last check found."""
        stands = "agreed" if may_run(rows) else "passed" if agreed(rows) else "waits"
        faults = faults_of(found) if (found := verdict(rows, proposal)) else []
        return [texts.AGREEMENT.format(code=proposal.code, stands=texts.STANDS[stands]), f"Goal: {proposal.goal}", "Decided and assumed:", *proposal.points,
                f"The user will start: {proposal.start}", f"It may change: {proposal.may_touch}", "Not tested:", proposal.not_tested,
                "The tests that you may see:", *(tests_text([case.test], case.start) for case in proposal.shown),
                f"Held back from you: {len(proposal.held)}.", *(["The last check found:", *faults] if faults else [])]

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
        return ["What was read:", *older, *reversed(lines)] if last else []


def silence(rows: Sequence[Row]) -> tuple[float, str, str] | None:
    """Since when nothing was learned from the system of a task, as the end of its rows says, and of which run and why. Looks of its user do not end it."""
    quiet: list[Row] = []
    for row in reversed(rows):
        if row.kind == "silent" and row.body["why"]:
            quiet.append(row)
        elif row.kind != "order":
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
            if ended(last) or log.clock() > next(row.at for row in reversed(rows) if row.kind != "order") + within:
                return last
        await sleep(wait)


def _not_written(proposal: Proposal, stored: Mapping[str, str]) -> str:
    """Which files are missing, in words for the model, or ""."""
    missing = [one.name for one in proposal.files if one.name not in stored]
    return texts.NOT_WRITTEN.format(names=f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'}") if missing else ""


def _with_languages(proposal: Proposal, stored: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    return {name: (proposal.language_of(name), text) for name, text in stored.items()}
