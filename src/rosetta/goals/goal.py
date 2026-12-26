"""A goal that ends in programs which passed the agreed tests (ADR-0029).

The model decides what to read, what to write, what to try and when it hands in. The user agrees, and to every change of the agreement
again. This module holds what may depend on neither: that nothing runs before the yes, which files a run gets, that one piece of work is one
run, what a run showed, and whether the end is reached. All of it is read from the rows of the log.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from rosetta.agent.script_repair import repaired
from rosetta.coding_loop.agreement import AgreedTest, NotUsable, check_test, checksum
from rosetta.coding_loop.answer import NoProgram, records
from rosetta.coding_loop.evidence import Evidence, Ran, Unknown, compare
from rosetta.coding_loop.proposal import written
from rosetta.coding_loop.run_ids import new_run
from rosetta.goals import texts
from rosetta.goals.agreement import (
    FILES_MAX,
    OWN_TESTS_MAX,
    Case,
    Proposal,
    drafted,
    lines_of,
    plain,
    test_of,
)
from rosetta.goals.limits import Limits
from rosetta.goals.log import Log, Row, newest, of, since
from rosetta.goals.loop import Refused, Stop, Tool, fit
from rosetta.goals.place import (
    NOT_KNOWN,
    CannotRun,
    NotReady,
    OtherRun,
    Place,
    Spoken,
    evidence_of,
)
from rosetta.goals.refused import Statement, refused
from rosetta.zos_jobs.connection import SOURCE_LINES_MAX

OUTPUT_CHARS = 4000  # of OUT, in the finding of a run
_TEXT: Mapping[str, Any] = {"type": "string"}
type Second = Callable[[str, str, Callable[[Sequence[AgreedTest]], Proposal]], Awaitable[Proposal]]
type Explain = Callable[[Sequence[str], str, Sequence[Statement]], Awaitable[str]]


async def _nothing(said: Sequence[str], code: str, statements: Sequence[Statement]) -> str:
    return ""


def users_words(rows: Sequence[Row]) -> str:
    """The goal as it was typed and what its user answered since. The second writer hears these and the tests that the user shows, no more."""
    later = [body["text"] for body in of(rows, "order") if body.get("text")]
    return "\n\n".join([str(rows[0].body["goal"]), *([texts.SAID_LATER, *later] if later else [])])


def runs_of(rows: Sequence[Row]) -> list[Mapping[str, Any]]:
    """The runs that count: not those whose files the connector refused, because no job came of them."""
    refused_ = {body["id"] for body in of(rows, "ran") if body["evidence"] is None}
    return [body for body in of(rows, "job") if body["id"] not in refused_]


def proposal_of(rows: Sequence[Row]) -> Proposal | None:
    """The newest proposal, agreed to or not."""
    body = newest(rows, "proposal")
    return Proposal.from_text(body["text"]) if body else None


def agreed(rows: Sequence[Row]) -> Proposal | None:
    """The newest proposal, if the newest yes names exactly this one; without the held-back tests that the yes leaves out."""
    found, yes = proposal_of(rows), newest(rows, "yes")
    return found.without(yes["without"]) if found and yes and yes["code"] == found.code else None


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


def passed(found: Mapping[str, Any] | None) -> bool:
    return found is not None and all(one["passed"] for one in found["results"])


@dataclass(frozen=True, slots=True)
class Found:
    """What came of one run: its evidence, or why these files could not be sent."""

    evidence: Evidence | None
    cannot: str = ""
    file: str = ""  # the one at fault, where that is known
    whole: bool = True

    @classmethod
    def from_row(cls, body: Mapping[str, Any]) -> Found:
        if (evidence := body["evidence"]) is None:
            return cls(None, body["cannot"], body["file"])
        return cls(evidence_of(evidence), "", evidence.get("file") or "", evidence.get("whole", True))

    @property
    def tells(self) -> bool:
        """Whether it tells something of the files. A fault of the place does not."""
        return self.evidence is None or self.evidence.ran not in (Ran.NOT_KNOWN, Ran.NOT_STARTED, Ran.ELSEWHERE)


def not_tested(evidence: Evidence, system: str) -> str:
    """Why a run tested nothing, or ""."""
    return {Ran.NOT_KNOWN: texts.NO_END, Ran.ELSEWHERE: texts.ELSEWHERE.format(system=system),
            Ran.NOT_STARTED: texts.NOT_STARTED}.get(evidence.ran, "")


def judged(case: Case, found: Found, wrote: str, system: str) -> tuple[bool | None, str]:
    """Whether a shown test passed, None when nothing was tested; and why, in words for the model."""
    test, evidence = case.test, found.evidence
    if evidence is None:
        return False, f"Test {test.name}: {found.cannot}"
    if why := not_tested(evidence, system):
        return None, f"Test {test.name} was not tested: {why}."
    fault = compare(test, evidence, wrote=wrote)
    if fault is None:
        return True, f"Test {test.name} passed."
    file = f"\nThe file at fault: {found.file}." if found.file else ""
    out = f"\nAll of OUT{'' if found.whole else ', the first lines'}:\n{fit(chr(10).join(evidence.output), OUTPUT_CHARS)}" \
        if evidence.ran is Ran.ENDED and evidence.output else ""
    return False, fault.text + file + out


def held_failures(found: Mapping[str, Any]) -> list[str]:
    """The held-back tests that a check found to fail."""
    return [one["test"] for one in found["results"] if one["passed"] is False and not one["shown"]]


def tried(found: Found, wrote: str, system: str) -> str:
    """What came of a try, for the model."""
    evidence = found.evidence
    if evidence is None:
        return found.cannot
    if why := not_tested(evidence, system):
        return f"It is not known what came: {why}."
    code = f", code {evidence.code}" if evidence.code else ""
    how = {Ran.ENDED: f"It ended with return code {evidence.return_code}.", Ran.ABNORMAL: f"It ended abnormally{code}.",
           Ran.REFUSED: "The system refused it.", Ran.CHANGED: "It ended, and it changed its own files or its input."}.get(evidence.ran, "")
    file = f" The file at fault: {found.file}." if found.file else ""
    out = f"\nOUT, {len(evidence.output)} lines{'' if found.whole else ', the first ones'}:\n{fit(chr(10).join(evidence.output), OUTPUT_CHARS)}"
    said = f"\n{wrote}:\n" + "\n".join(evidence.said) if evidence.said else ""
    return f"{how}{file}{out}{said}"


def tests_text(tests: Sequence[AgreedTest], start: str = "") -> str:
    return "\n".join(line for test in tests for line in written(test, start))


class Goal:
    """One goal of a user on the test system of `place`. `second` writes the tests that are held back; `explain` gives what the manuals say
    of a finding: of its messages, its code and the statements that were refused."""

    def __init__(self, log: Log, task: str, place: Place, spoken: Spoken, second: Second, limits: Limits, explain: Explain = _nothing,
                 ids: Callable[[], tuple[str, str]] = new_run, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self.log, self.task, self.place, self.spoken, self.second, self.limits = log, task, place, spoken, second, limits
        self._explain, self._ids, self._sleep = explain, ids, sleep

    def rows(self) -> list[Row]:
        return self.log.rows(self.task)

    def begin(self, reads: str = "", found: str = "") -> list[tuple[str, Any]]:
        """The rows that begin the conversation of a new goal. `reads` is the step in which it may look something up, if there is one, and
        `found` what code looked up already."""
        header = self.rows()[0].body
        tests = tuple(map(test_of, header["tests"]))
        shown, held = [test for test in tests if test.shown], sum(not test.shown for test in tests)
        steps = [reads] * bool(reads) + list(texts.STEPS)
        system = texts.SYSTEM.format(
            system=self.place.system, steps="\n".join(f"{n}. {step}" for n, step in enumerate(steps, 1)),
            languages="\n\n".join(f"{one.title} (\"{name}\"):\n{one.about}" for name, one in self.spoken.languages.items()),
            together=self.spoken.together, calls=self.limits.calls, jobs=self.limits.jobs)
        goal = [texts.GOAL.format(system=self.place.system, goal=header["goal"])]
        if shown:
            goal.append(texts.USERS_TESTS.format(tests=tests_text(shown)))
        if held:
            goal.append(texts.USERS_HELD.format(n=_tests(held), them="it" if held == 1 else "them"))
        if found:
            goal.append(f"{texts.FIRST_LOOK}\n{found}")
        return [("start", [{"role": "system", "content": system}]), ("question", {"role": "user", "content": "\n\n".join(goal)})]

    # The tools

    def tools(self) -> dict[str, Tool]:
        a_try = {"start": {**_TEXT, "description": "the file that is started; without it the file that the user will start"}, "argument": _TEXT,
                 "input": {**_TEXT, "description": f"the records of DD IN, line by line, at most {SOURCE_LINES_MAX}"}}
        test = {"type": "object", "properties": {
            "name": {**_TEXT, "description": "1 to 40 letters, digits, blanks and hyphens"}, **a_try,
            "output": {**_TEXT, "description": "the whole of DD OUT, line by line"}, "return_code": {"type": "integer"},
            "not_compared": {"type": "array", "description": "columns that differ from run to run, such as a date", "items": {
                "type": "object", "properties": {name: {"type": "integer"} for name in ("first", "last", "line")},
                "required": ["first", "last"]}}}, "required": ["name", "output"]}
        file = {"type": "object", "properties": {"name": {**_TEXT, "description": "1 to 8 letters and digits, a letter first"},
                                                 "language": {**_TEXT, "enum": list(self.spoken.languages)},
                                                 "does": {**_TEXT, "description": "what it does, in one sentence"}},
                "required": ["name", "language", "does"]}
        made: tuple[tuple[str, str, Mapping[str, Any], list[str], Callable[[dict[str, Any], str], Awaitable[str]]], ...] = (
            ("propose", texts.PROPOSE, {
                "goal": {**_TEXT, "description": texts.IN_WORDS}, "files": {"type": "array", "items": file, "maxItems": FILES_MAX},
                "start": {**_TEXT, "description": "the file that the user will start"},
                "tests": {"type": "array", "items": test, "maxItems": OWN_TESTS_MAX, "description": texts.TESTS},
                "may_touch": {**_TEXT, "description": texts.TOUCH}, "not_tested": {**_TEXT, "description": texts.CANNOT_SHOW}},
             ["goal", "files", "start", "tests", "may_touch", "not_tested"], self._propose),
            ("write_file", texts.WRITE_FILE, {"name": _TEXT, "text": {**_TEXT, "description": "all of its lines"}}, ["name", "text"], self._write),
            ("run_test", texts.RUN_TEST, {"test": {**_TEXT, "description": "the name of a shown test"}, **a_try}, [], self._run_test),
            ("ask_user", texts.ASK_USER, {"question": _TEXT}, ["question"], self._ask),
            ("stop_here", texts.STOP_HERE, {"why": _TEXT}, ["why"], self._stop_here))
        return {name: Tool(name, about, {"type": "object", "properties": takes, "required": need, "additionalProperties": False}, run)
                for name, about, takes, need, run in made}

    async def _propose(self, args: dict[str, Any], call: str) -> str:
        rows = self.rows()
        if not any(body["call"] == call for body in of(rows, "proposal")):
            users, said = tuple(map(test_of, rows[0].body["tests"])), users_words(rows)
            shown = [test for test in users if test.shown]
            try:
                draft = drafted(args, self.place.system, self.spoken.languages, self.limits.agreed(), shown)
            except NotUsable as fault:
                raise Refused(f"Not proposed: {fault}.") from None

            def with_tests(added: Sequence[AgreedTest] = ()) -> Proposal:
                return draft.with_tests(f"{said}\n{draft.goal}", users, added)
            try:
                try:
                    proposal = with_tests()
                except NotUsable:  # the user holds none back, or none that is new to the model and tells enough
                    titles = " and ".join(dict.fromkeys(self.spoken.languages[one.language].title for one in draft.files))
                    heard = f"{said}\n\n{texts.USER_SHOWS.format(tests=tests_text(shown))}" if shown else said
                    proposal = await self.second(titles, heard, with_tests)
            except NotUsable:
                # Its own words could hold something of a test that is held back.
                raise Refused(texts.NO_SECOND.format(start=draft.start)) from None
            self.log.add(self.task, ("proposal", {"call": call, "text": proposal.text, "own": len(draft.cases), "users": len(users)}))
            rows = self.rows()
        body = next(body for body in reversed(of(rows, "proposal")) if body["call"] == call)
        proposal = Proposal.from_text(body["text"])
        added = [case.test for case in proposal.cases[body["own"] + body["users"]:]]
        if not added:
            return texts.WITH_USERS + texts.TELL
        shown, held = [test for test in added if test.shown], sum(not test.shown for test in added)
        return (texts.ADDED_SHOWN.format(tests=tests_text(shown, proposal.start)) if shown else "The proposal is shown to the user.") + \
            texts.ADDED_HELD.format(n=_tests(held).capitalize(), are="is" if held == 1 else "are", them="it" if held == 1 else "them") + texts.TELL

    async def _write(self, args: dict[str, Any], call: str) -> str:
        rows = self.rows()
        proposal = proposal_of(rows)
        languages = {one.name: one.language for one in proposal.files} if proposal else {}
        name, text = str(args.get("name", "")).strip().upper(), args.get("text")
        if name not in languages:
            raise Refused(texts.NOT_A_FILE.format(name=name, names=", ".join(languages) or "none, because nothing is proposed yet"))
        if not isinstance(text, str) or not text.strip():
            raise Refused('"text" must hold all lines of the file.')
        told = repaired(languages[name], text.replace("\r\n", "\n").rstrip("\n").split("\n"))
        text = "\n".join(told.lines)
        body = {"name": name, "language": languages[name], "text": text}
        if next((one for one in reversed(of(rows, "file")) if one["name"] == name), None) != body:
            self.log.add(self.task, ("file", body))
        # The connector refuses these too, and more, but only when the file is sent.
        faults = [f"Line {one.line}: {one.text}" for one in told.findings]
        try:
            records(text)
        except NoProgram as fault:
            faults.append(str(fault).replace(", so it was not run", ""))
        found = Found(None, " ".join(faults), name)
        return (texts.STORED.format(name=name, n=_count(len(told.lines), "line"))
                + (texts.REPAIRED.format(changed="; ".join(told.changed)) if told.changed else "")
                + (texts.FORM.format(fault=found.cannot) + await self._explained(found, {name: (languages[name], text)}, name) if faults else ""))

    async def _run_test(self, args: dict[str, Any], call: str) -> str:
        rows = self.rows()
        proposal = agreed(rows)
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
        found = await self._run(call, case, proposal, stored, keep=len(proposal.cases))
        wrote = self._wrote(proposal, case)
        ok, text = judged(case, found, wrote, self.place.system) if name else (False, tried(found, wrote, self.place.system))
        return text if ok else text + await self._explained(found, _with_languages(proposal, stored), case.start)

    async def _explained(self, found: Found, files_: Mapping[str, tuple[str, str]], start: str) -> str:
        """What the manuals say of files that were refused or of a run that broke off, if anything."""
        evidence, said, code = found.evidence, [found.cannot], ""
        if evidence is not None:
            if evidence.ran is Ran.ENDED and not evidence.return_code:
                return ""
            said, code = list(evidence.said), evidence.code or ""
        told = await self._explain(said, code, refused(said, files_, found.file or start, ours=evidence is None))
        return f"\n{told}" if told else ""

    def _wrote(self, proposal: Proposal, case: Case) -> str:
        spoken = self.spoken.languages.get(proposal.language_of(case.start))
        return spoken.wrote if spoken else "It wrote"

    async def _ask(self, args: dict[str, Any], call: str) -> str:
        return self._say("asked", {"question": str(args.get("question") or "").strip()}, call, texts.WAIT)

    async def _stop_here(self, args: dict[str, Any], call: str) -> str:
        return self._say("cannot", {"why": str(args.get("why") or "").strip()}, call, texts.ENDS)

    def _say(self, kind: str, body: Mapping[str, str], call: str, answer: str) -> str:
        if not all(body.values()):
            raise Refused(f'"{next(iter(body))}" must not be empty.')
        if not any(one["call"] == call for one in of(self.rows(), kind)):
            self.log.add(self.task, (kind, {**body, "call": call}))
        return answer

    # The runs

    async def _run(self, work: str, case: Case, proposal: Proposal, stored: Mapping[str, str], keep: int = 0) -> Found:
        """What one start of exactly these files gives, in data sets of its own. `work` names what it is for: after a restart, or when an
        answer was lost, the same work is the same run. Runs come one after another, and `keep` of them are left for later. When the place
        was at fault the work is done once more, under a new id, which counts too."""
        alone = {name for name, one in self.spoken.languages.items() if one.only_started}
        sent = [{"name": one.name, "language": one.language, "text": stored[one.name]} for one in proposal.files
                if one.language not in alone or one.name == case.start]
        run = {"system": self.place.system, "files": sent, "start": case.start, "argument": case.test.argument, "input": list(case.test.input)}
        while True:
            rows = self.rows()
            jobs, ended = of(rows, "job"), {body["id"]: Found.from_row(body) for body in of(rows, "ran")}
            job = next((one for one in jobs if one["id"] not in ended), None)
            if job is None:
                done = [ended[one["id"]] for one in jobs if one["work"] == work]
                if done and (done[-1].tells or len(done) > 1):
                    return done[-1]
                await self._clear(rows)
                if len(runs_of(rows)) >= self.limits.jobs - keep:
                    raise Refused(texts.KEPT.format(n=keep) if keep else texts.NO_RUN)
                used = {body["id"] for _, (_, body, _) in self.log.all("job")}
                run_id, mark = next(pair for pair in iter(self._ids, None) if pair[0] not in used)
                job = {"id": run_id, "work": work, "shown": case.test.shown, "test": case.test.name}
                self.log.add(self.task, ("sent", {"id": run_id, "mark": mark, **run}), ("job", job))
            await self._finish(job)

    async def _finish(self, job: Mapping[str, Any]) -> None:
        """Send a run, or after a restart send the same one again, and write down how it ended."""
        sent, at = next((row.body, row.at) for row in self.rows() if row.kind == "sent" and row.body["id"] == job["id"])
        until = at + self.limits.run_minutes * 60
        evidence: Mapping[str, Any] | None = NOT_KNOWN
        cannot, file = "", ""
        where: dict[str, Any] = {}
        try:
            while True:
                if not where.get("number"):  # not confirmed: only a start sends a job that is not there
                    where = dict(await self._answered(partial(self.place.start, sent), until))
                seen = await self._answered(partial(self.place.look, sent), until)
                where = dict(seen.job)
                if seen.state not in ("waiting", "running"):
                    break
                if self.log.clock() > until:
                    raise TimeOver
                await self._sleep(self.limits.look_s)
            evidence = seen.evidence
        except CannotRun as fault:
            evidence, cannot, file = None, fault.text, fault.file or ""
        except (OtherRun, TimeOver):
            pass
        self.log.add(self.task, ("ran", {"id": job["id"], "evidence": evidence, "cannot": cannot, "file": file, "job": where}))
        if evidence and evidence.get("unknown") == Unknown.LOGON:
            raise Stop("logon", texts.LOGON.format(system=self.place.system))
        await self._clear(self.rows())
        if evidence and evidence["ran"] == Ran.NOT_STARTED and evidence["said"]:  # no other run changes that
            raise Stop("system", texts.LACKS.format(system=self.place.system, said=" ".join(evidence["said"])), final=False)

    async def _clear(self, rows: Sequence[Row]) -> None:
        """Delete what ended runs left, so that no later run can read a held-back test there; `Stop` when something of it stays."""
        gone, begun = {body["id"] for body in of(rows, "cleared")}, {body["id"] for body in of(rows, "clearing")}
        for run_id, number in [(body["id"], (body["job"] or {}).get("number")) for body in of(rows, "ran") if body["id"] not in gone]:
            if run_id not in begun:
                self.log.add(self.task, ("clearing", {"id": run_id}))
            until = self.log.clock() + self.limits.clear_minutes * 60
            left = [f"the run {run_id}"]
            try:
                while left := await self._answered(partial(self.place.delete, run_id, number), until):
                    if self.log.clock() > until:
                        raise TimeOver
                    await self._sleep(self.limits.look_s)
            except TimeOver:
                raise Stop("left", texts.LEFT.format(names=", ".join(left)), final=False) from None
            self.log.add(self.task, ("cleared", {"id": run_id}))

    async def _answered[T](self, ask: Callable[[], Awaitable[T]], until: float) -> T:
        return await answered(self.place, ask, until, self.log.clock, self.limits.look_s, self._sleep)

    async def gate(self, words: str, may: bool) -> str | None:
        """The model says that it is done: what is missing, or None when its turn ends. When every shown test passed and a held-back one did
        not, the model hears of it once; after that the user says who is wrong."""
        rows = self.rows()
        if any(row.kind in ("asked", "cannot") for row in since(rows, "question")) or (proposal := agreed(rows)) is None:
            return None
        count = len(of(since(rows, "yes"), "hand_in"))
        if not of(since(rows, "message"), "hand_in"):  # else it was at this hand-in when the worker ended
            if count >= self.limits.hand_ins:
                return None
            self.log.add(self.task, ("hand_in", None))
            count += 1
        more, stored = may and count < self.limits.hand_ins, files(rows, proposal)
        if missing := _not_written(proposal, stored):
            return texts.NOT_FINISHED.format(fault=missing) if more else None
        found = newest(since(rows, "message"), "verdict")
        if found is None:
            found = await self._check(proposal, stored)
            self.log.add(self.task, ("verdict", found))
        if found["faults"]:
            return texts.FAILED.format(faults=fit("\n\n".join(found["faults"]), self.limits.one_result)) if more else None
        if not (failed := held_failures(found)):
            return None
        times = sum(one["agreed"] == proposal.code and not one["faults"] and bool(held_failures(one)) for one in of(self.rows(), "verdict"))
        if not more or times > 1:
            self.log.add(self.task, ("doubt", {"tests": failed}))
            return None
        what = "The held-back test" if len(proposal.held) == 1 else f"{len(failed)} of the {len(proposal.held)} held-back tests"
        return texts.FAILED.format(faults=texts.HELD_FAILED.format(what=what, how=texts.ABNORMAL if found["abnormal"] else ""))

    async def _check(self, proposal: Proposal, stored: Mapping[str, str]) -> Mapping[str, Any]:
        """Every agreed test in a new run on exactly the files as they are, the held-back ones only once every shown one passed. No earlier
        run counts."""
        number = len(of(self.rows(), "hand_in"))
        results: list[dict[str, Any]] = []
        faults: list[str] = []
        abnormal, cannot = 0, False
        for case in (*proposal.shown, *proposal.held):
            ok: bool | None = None
            if not cannot and (case.test.shown or all(one["passed"] for one in results if one["shown"])):
                try:
                    run = await self._run(f"{number}:{case.start}:{case.test.name}", case, proposal, stored)
                    ok, why = judged(case, run, self._wrote(proposal, case), self.place.system)
                    if ok is False and case.test.shown:
                        faults.append(why + await self._explained(run, _with_languages(proposal, stored), case.start))
                    cannot = run.evidence is None  # the same files would be refused again
                    abnormal += not case.test.shown and run.evidence is not None and run.evidence.ran is Ran.ABNORMAL
                except Refused:  # no run is left, which only the user can change
                    pass
            results.append({"test": case.test.name, "shown": case.test.shown, "passed": ok})
        return {"tree": tree(proposal, stored), "agreed": proposal.code, "results": results, "faults": faults, "abnormal": abnormal}

    def state(self) -> str:
        """What a new conversation begins with, from the rows: what the user said, the agreement, the files as they are, the last findings
        and what was read."""
        rows = self.rows()
        parts = ["What the user said, in this order:", *(f"- {body['content']}" for body in of(rows, "question"))]
        if proposal := proposal_of(rows):
            yes = agreed(rows) is not None
            parts.append(texts.AGREEMENT.format(code=proposal.code, yes="the user agreed to it" if yes else "it waits for the user's yes"))
            parts += [f"Goal: {proposal.goal}", f"The user will start: {proposal.start}", f"It may change: {proposal.may_touch}",
                      f"Not tested: {proposal.not_tested}", "The tests that you may see:",
                      *(tests_text([case.test], case.start) for case in proposal.shown), f"Held back from you: {len(proposal.held)}."]
            stored = files(rows, proposal)
            room = self.limits.window // 2 // max(1, len(stored))  # characters, so about a fifth of the window for all of them
            for one in proposal.files:
                text = f"\n```\n{fit(stored[one.name], room)}\n```" if one.name in stored else " not written yet"
                parts.append(f"{one.name} ({one.language}): {one.does}.{text}")
            if faults := (verdict(rows, proposal) or {"faults": []})["faults"]:
                parts += ["The last check found:", *faults]
        reads = [f"- {body['at']} {body['tool']} {body['what']}: {'; '.join(body['came'])}" for body in of(rows, "read")]
        return "\n".join(parts + (["What was read:", *reads] if reads else []))


class TimeOver(Exception):
    pass


async def answered[T](place: Place, ask: Callable[[], Awaitable[T]], until: float, clock: Callable[[], float], every_s: float,
                      sleep: Callable[[float], Awaitable[None]]) -> T:
    """The connector's answer, asked again until there is one or the time is over. When a person must act first, the task ends."""
    while True:
        try:
            return await ask()
        except NotReady as fault:
            if fault.final:
                raise Stop("connector", texts.CONNECTOR.format(system=place.system, text=fault.text)) from None
            if clock() > until:
                raise TimeOver from None
        await sleep(every_s)


def _not_written(proposal: Proposal, stored: Mapping[str, str]) -> str:
    """Which files are missing, in words for the model, or ""."""
    missing = [one.name for one in proposal.files if one.name not in stored]
    return texts.NOT_WRITTEN.format(names=f"{', '.join(missing)} {'is' if len(missing) == 1 else 'are'}") if missing else ""


def _with_languages(proposal: Proposal, stored: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    return {name: (proposal.language_of(name), text) for name, text in stored.items()}


def _count(n: int, what: str) -> str:
    return f"{n} {what}{'' if n == 1 else 's'}"


def _tests(n: int) -> str:
    return "one test" if n == 1 else f"{n} tests"
