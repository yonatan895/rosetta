"""What a user sees of a goal, computed from its rows: how it stands, what is planned, the report, the programs (ADR-0029).

What the model wrote is marked as its words. Everything else is what this package wrote down while it happened, and what is not tested
stands first.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from rosetta.coding_loop.evidence import Evidence, Ran
from rosetta.goals import copy_texts, texts
from rosetta.goals.agreement import Case, Proposal, Rests, proposal_from
from rosetta.goals.context import told as context_of
from rosetta.goals.goal import (
    case_of,
    files,
    held_failures,
    left_of,
    needs_an_answer,
    no_access,
    passed,
    proposal_of,
    reported,
    runs_of,
    some,
    tests_of,
    tests_text,
    tree,
    users_words,
    verdict,
)
from rosetta.goals.limits import Limits
from rosetta.goals.log import TURN, Row, newest, of, since
from rosetta.goals.loop import CUTS, calls_of, tokens_of
from rosetta.goals.place import evidence_of
from rosetta.zos_names import bare

ABOUT_CHARS, WISH_CHARS = 60, 200
DAY_S = 86_400.0
STEPS_SHOWN = 10
ENDED = ("passed", "answered", "not_finished", "stopped")
LIVE = ("works", "asks", "paused")
RESUMES = ("paused", "stopped", "asks", "not_finished")  # what goes on when its user says no more than that
LAST = ("task", "order", "end", "stopped")  # the newest of these says how long a task is kept
SMALL = (*LAST, *TURN, "asked", "cannot", "report", "proposal", "job", "file", "verdict", "read")  # for a list

Part = tuple[str, list[str]]  # "say": our sentences; "model": words of the model; "form" and "data": a block; or the language of a file


@dataclass
class Page:
    parts: list[Part] = field(default_factory=list)
    orders: list[str] = field(default_factory=list)  # whole lines that fit next
    task: dict[str, Any] = field(default_factory=dict)  # the same for a program

    def say(self, *lines: str) -> None:
        if lines:
            self.parts.append(("say", list(lines)))

    def block(self, kind: str, text: str, head: str = "") -> None:
        """A block, under a sentence of ours that says what it is. Nothing at all when it is empty."""
        if text.strip():
            self.parts += [*([("say", [head])] if head else []), (kind, text.split("\n"))]


def state_of(rows: Sequence[Row]) -> str:
    """One of the keys of `texts.STATES` but "waits"."""
    now = since(list(rows), *TURN)
    if stop := newest(now, "stopped"):
        return "stopped" if stop["reason"] == "user" else "paused"
    if not of(now, "end"):
        return "works"
    if needs_an_answer(now):
        return "asks"
    proposal = proposal_of(rows)
    if proposal and passed(verdict(rows, proposal)):
        return "passed"
    return "answered" if reported(rows) and not of(now, "cannot") else "not_finished"


def seen(rows: Sequence[Row]) -> bool:
    """Whether its user has given an order since it came to rest, and so knows how it stands."""
    last = next(row for row in reversed(rows) if row.kind in LAST and not (row.kind == "order" and row.body["what"] == "context"))
    return last.kind == "order" or state_of(rows) == "stopped"


def sources(rows: Sequence[Row]) -> list[str]:
    """What a user must be allowed to read to see this task, without the accounts, of which a reader may not know."""
    return sorted({bare(body["source"]) for body in of(rows, "read")})


def about(rows: Sequence[Row]) -> str:
    return _short(str(rows[0].body["goal"]).strip().split("\n")[0], ABOUT_CHARS)


def when(at: float) -> str:
    return f"{datetime.fromtimestamp(at, UTC):%Y-%m-%d %H:%M} UTC"


def line(code: str, rows: Sequence[Row], sees: bool, waits: bool = False) -> dict[str, Any]:
    """One task in a list. Who may not see it learns its state, and once a run of it began also what it has read."""
    state = state_of(rows)
    return {"code": code, "system": rows[0].body["system"], "state": state, "at": rows[0].at, "sources": sources(rows) if sees or of(rows, "job") else [],
            "said": texts.STATES["waits" if waits else state], "about": about(rows) if sees else ""}


def page(code: str, rows: Sequence[Row], sees: bool, owns: bool, limits: Limits, waits: bool = False) -> Page:
    """All of it, for a user who may see this task. Who does not own it is told of one order that changes something, to stop it."""
    out = _begun(code, rows, sees, waits)
    state, system = out.task["state"], out.task["system"]
    if not sees:
        read = ", ".join(map(texts.source_name, sources(rows))) or "nothing so far"
        out.say(texts.NOT_FOR_YOU.format(system=system, sources=read) if owns or of(rows, "job") else texts.NOT_YET)
        _ways(out, code, state, rows, owns, None)
        return out
    now = since(list(rows), "question")
    proposal, told = proposal_of(rows), _told(now)
    stored = files(rows, proposal) if proposal else {}
    question = next((body["question"] for body in reversed(of(now, "asked")) if not body.get("meanwhile")), "")
    out.task |= {"live": bool(runs_of(rows)) or any(source.startswith("zos") for source in sources(rows)), "told": told, "proposal": proposal.code if proposal else "", "question": question,
                 "start": proposal.start if proposal else "",
                 "files": [{"name": name, "language": proposal.language_of(name), "text": text} for name, text in stored.items()] if proposal else []}
    if state in ("not_finished", "answered") or state == "passed" and not told:
        out.say(*([why] if (why := _why_ended(now, limits)) else []))
    used = _used(rows)
    if state == "works":
        steps = _steps(rows)[-STEPS_SHOWN:]
        out.say(texts.SO_FAR.format(calls=f"{used['calls']:,}", most=limits.calls, runs=f"{used['jobs']:,}", jobs=limits.jobs) + (texts.LAST_STEPS if steps else ""))
        out.block("data", "\n".join(steps))
    elif state in ("paused", "stopped"):
        out.say(str(newest(now, "stopped")["text"]) + (_runs_left(rows, system) if state == "stopped" else ""))  # type: ignore[index]
    elif state == "asks":
        out.block("model", question)
    for body in of(now, "asked"):
        if body.get("meanwhile"):
            out.block("model", body["question"], texts.IT_ASKS)
            out.block("model", body["meanwhile"], texts.UNTIL_THEN)
    if report := reported(rows):
        _report(out, rows, report, owns)
    if state == "passed" and proposal:
        _result(out, rows, proposal, told, owns)
    else:
        _so_far(out, rows, proposal, state, (newest(now, "cannot") or {}).get("why", ""), told, owns)
    if of(rows, "in_parts"):
        out.say(texts.IN_PARTS)
    used_up = _used_up(rows, state, limits)
    if used_up or state in (*ENDED, "paused"):
        out.say(texts.USED.format(calls=f"{used['calls']:,} of {limits.calls:,}", jobs=f"{used['jobs']:,} of {limits.jobs:,}"))
    refused, names = no_access(of(rows, "ran"))
    if refused:
        out.say(texts.NO_ACCESS.format(system=system, n=refused, names=f": {some(names)}" if names else ""))
    if state in ENDED:
        out.say(texts.KEPT_UNTIL.format(at=when(max(row.at for row in rows if row.kind in LAST) + limits.keep_days * DAY_S)))
    elif owns:
        out.say(texts.WHO_SEES.format(system=system))
    _ways(out, code, state, rows, owns, used_up)
    return out


def context(code: str, rows: Sequence[Row], owns: bool, limits: Limits, model: tuple[str, str], waits: bool) -> Page:
    """How full its conversation is, for a user who may see this task."""
    out = _begun(code, rows, True, waits)
    out.say(*context_of(rows, limits, model))
    _ways(out, code, out.task["state"], rows, owns, _used_up(rows, out.task["state"], limits))
    return out


def _begun(code: str, rows: Sequence[Row], sees: bool, waits: bool) -> Page:
    """Which task it is and how it stands."""
    head = line(code, rows, sees, waits)
    out = Page(task={name: head[name] for name in ("code", "system", "state", "at", "sources", "about")})
    rests = "" if head["state"] == "works" else texts.RESTS.format(at=when(next(row.at for row in reversed(rows) if row.kind in ("end", "stopped"))))
    out.say(texts.HEAD.format(code=code, system=head["system"], state=head["said"], at=when(rows[0].at), rests=rests))
    if sees:
        out.say(f"> {about(rows)}")  # a quotation: these are the words of its user
    return out


def _used_up(rows: Sequence[Row], state: str, limits: Limits) -> list[str]:
    return [name for name, took in _used(rows).items() if took >= getattr(limits, name)] if state in ENDED else []


def _runs_left(rows: Sequence[Row], system: str) -> str:
    """What is true now of the runs of a task that was stopped."""
    runs = {body["id"] for body in runs_of(rows)}
    left = [run for run in left_of(rows) if run in runs]
    return texts.NOT_GONE.format(system=system, names=", ".join(left)) if left else texts.ALL_GONE.format(system=system) if runs else ""


def _told(now: Sequence[Row]) -> str:
    """The newest words of the model, but not of a reply that was cut, of which nothing is taken."""
    said = [*reversed(of(now, "message"))]
    return next((str(one["content"]) for one, then in zip(said, [{}, *said], strict=False) if one["role"] == "assistant" and one.get("content")
                 and then.get("content") not in CUTS.values()), "")


def _used(rows: Sequence[Row]) -> dict[str, int]:
    """What the goal took of each limit that counts for all of it."""
    return {"calls": len(calls_of(of(rows, "message"))), "jobs": len(runs_of(rows)), "tokens": tokens_of(rows)}


def _why_ended(now: Sequence[Row], limits: Limits) -> str:
    """Why a turn ended, where the model did not end it in its own words."""
    end = newest(now, "end") or {}
    why = end.get("why") or ("hand_ins" if len(of(now, "hand_in")) >= limits.hand_ins else "")
    return texts.WHY_ENDED[why].format(n=end.get("n")) if why else ""


def _ways(out: Page, code: str, state: str, rows: Sequence[Row], owns: bool, used_up: Collection[str] | None) -> None:
    """The orders that fit next, each as a whole line. Its user needs no code in the chat of the task; anybody else does. `used_up` is None when
    they may not see it: to stop and delete it is theirs all the same."""
    lines = _own_ways(out, state, rows, used_up) if owns and used_up is not None else []
    if state in LIVE:
        lines.append((texts.TO_STOP if owns else texts.TO_STOP_ANOTHERS).format(code=code))
    elif owns:
        lines.append(texts.TO_DELETE)
    if lines:
        out.say("\n".join(f"- {one}" for one in lines))


def _own_ways(out: Page, state: str, rows: Sequence[Row], used_up: Collection[str]) -> list[str]:
    lines, proposal = [], proposal_of(rows)
    if state == "not_finished" and "jobs" not in used_up and proposal and proposal.cases:
        found = verdict(rows, proposal) or {"results": ()}
        failed = [one["test"] for one in found["results"] if one["passed"] is False]
        lines.append(texts.TEST_IS_WRONG.format(names=", ".join(failed if 0 < len(failed) < len(proposal.cases) else ["NAME"])))
    lines.append(texts.USED_UP.format(names=", ".join(texts.LIMIT_NAMES[one] for one in used_up)) if used_up else texts.TO_ANSWER[state])
    if state == "asks":
        lines.append(texts.WITHOUT_YOU)
    elif state == "works":
        lines.append(texts.TO_SEE)
        out.orders += ["/progress", "/stop"]
    elif state in RESUMES and not used_up:
        out.orders += ["/resume", *(["/stop"] if state in LIVE else [])]
    return lines


def _planned(out: Page, proposal: Proposal) -> None:
    """What it builds and what that may change: told before the end too, because nobody was asked first."""
    out.block("model", proposal.goal, texts.IT_WILL_BE)
    out.block("model", "\n".join(proposal.points), texts.ASSUMED)
    out.block("model", proposal.may_touch, texts.MAY_CHANGE.format(system=proposal.system))


def _tests(out: Page, rows: Sequence[Row], proposal: Proposal, owns: bool) -> None:
    """The tests in full, and who wrote them."""
    brought, new = _brought(rows, proposal), _new(rows, proposal)
    ours = [case.test.name for case in proposal.cases if case.test.name not in brought]
    made = newest(rows, "proposal") or {"own": 0, "users": 0}
    added = _names(proposal.cases[made["own"] + made["users"]:])
    known = ", ".join(case.test.name for case in proposal.held if case.test.name not in new)
    out.say(*([texts.OURS.format(names=", ".join(ours))] if ours else []), *([texts.BROUGHT.format(names=", ".join(brought))] if brought else []),
            *([texts.HELD_ARE.format(names=", ".join(new))] if new else []), *([texts.ADDED.format(names=added)] if added else []),
            *([texts.KNOWN_ARE.format(names=known)] if known else []), *([texts.OWN_CHANGED.format(names=changed)] if (changed := _own_changed(rows)) else []))
    out.block("form", "\n\n".join(tests_text([case.test], case.start) for case in proposal.cases))
    out.block("data", "\n".join(_rests(proposal.rests, owns)), texts.SHOWN_BY)
    if none := [name for name in ours if not any(one.source for one in proposal.rests if one.name == name)]:
        out.say(texts.NO_SOURCE_FOUND.format(names=", ".join(none)))
    if alone := _never_started(proposal, {}):
        out.say(texts.NOT_BY_ITSELF.format(names=", ".join(alone)))
    _against(out, rows, proposal)
    if owns:
        out.say(texts.YOUR_TEST)


def _against(out: Page, rows: Sequence[Row], proposal: Proposal) -> None:
    """The tests that no program can pass together. The wrong one of two is hardly the one that its user brought."""
    if pairs := proposal.against():
        out.say(texts.AGAINST.format(pairs=", ".join(f"{one} and {other}" for one, other in pairs),
                                     name=next((one for one in reversed(pairs[0]) if one not in _brought(rows, proposal)), pairs[0][1])))


def _own_changed(rows: Sequence[Row]) -> str:
    """The tests that the model planned once and that are not there any more as they were, but for those that its user takes for wrong."""
    plans = [(body["own"], proposal_from(body["text"])) for body in of(rows, "proposal")]
    wrong = tests_of(rows)[1]
    now = {(case.start, case_of(case.test)) for case in plans[-1][1].cases}
    return ", ".join(dict.fromkeys(case.test.name for own, plan in plans for case in plan.cases[:own]
                                   if (case.start, case_of(case.test)) not in now and case_of(case.test) not in wrong))


def _brought(rows: Sequence[Row], proposal: Proposal) -> list[str]:
    """The names of the tests of its user in the newest proposal."""
    made = newest(rows, "proposal") or {"own": 0, "users": 0}
    return [case.test.name for case in proposal.cases[made["own"]:made["own"] + made["users"]]]


def _rests(rests: Sequence[Rests], owns: bool) -> list[str]:
    """The lines that a test or a report rests on, under their source. What the user of a task typed is shown to no other one."""
    lines: list[str] = []
    for one in rests:
        name = f"{one.name}, " if one.name else ""
        if one.source and (owns or one.source != texts.YOUR_WORDS):
            lines += [f"{name}{one.source}:", *(f"  {text}" for text in one.text.split("\n"))]
        elif owns:
            lines.append(f"{one.name or 'the report'}: {texts.FOUND_NOWHERE.format(text=one.text)}")
        elif one.source:
            lines.append(f"{one.name or 'the report'}: {texts.HIDDEN_SOURCE}")
    return lines


def _report(out: Page, rows: Sequence[Row], report: Mapping[str, Any], owns: bool) -> None:
    out.block("model", report["report"], texts.THE_REPORT)
    out.block("model", "\n".join(f"- {one}" for one in report["not_checked"]), texts.REPORT_OPEN)
    rests = [Rests(**one) for one in report["rests"]]
    if any(one.source for one in rests):
        out.block("data", "\n".join(_rests(rests, owns)), texts.REPORT_RESTS)
    else:
        out.say(texts.REPORT_NO_SOURCE)
    _what_was_read(out, rows)


def _what_was_read(out: Page, rows: Sequence[Row]) -> None:
    if reads := _reads(rows):
        out.block("data", "\n".join(reads), texts.WHAT_WAS_READ)
    else:
        out.say(texts.NOTHING_READ)


def _new(rows: Sequence[Row], proposal: Proposal) -> list[str]:
    """The held-back tests of which the model knows nothing."""
    read = (newest(rows, "proposal") or {}).get("read", ())
    return [name for name in proposal.new_to_the_model("\n".join((users_words(rows), proposal.goal, *proposal.points))) if name not in read]


def _not_new(rows: Sequence[Row], proposal: Proposal) -> list[str]:
    """What is said where the model knows every test, and that the second writer was cut, where it was."""
    if _new(rows, proposal):
        return []
    return [texts.NOT_NEW, *([texts.SECOND_WAS_CUT] if any(body["content"] == texts.SECOND_CUT for body in of(rows, "message")) else [])]


def _result(out: Page, rows: Sequence[Row], proposal: Proposal, told: str, owns: bool) -> None:
    first = [texts.ONE_SYSTEM.format(system=proposal.system), texts.NOT_LOOKED_AT, *_left_out(rows), *_wishes(rows)]
    first += [texts.PART_NOT_COMPARED.format(name=case.test.name) for case in proposal.cases if case.test.not_compared]
    first += _not_new(rows, proposal)
    first += [texts.NEVER_STARTED.format(name=name) for name in _never_started(proposal, files(rows, proposal))]
    out.say(texts.NOT_TESTED, "\n".join(f"- {one}" for one in first))
    out.block("model", proposal.not_tested, texts.MODEL_SAYS_NOT_TESTED)
    good, n = verdict(rows, proposal), len(proposal.cases)
    ended = next(row.at for row in reversed(rows) if row.kind == "verdict" and row.body == good)
    ours = n - len(_brought(rows, proposal))
    out.say(texts.TESTED.format(n=n, system=proposal.system, at=when(ended), sum=tree(proposal, files(rows, proposal))[:12],
                                ours=texts.OURS_ALL if ours == n else texts.OURS_SOME.format(k=ours) if ours else ""))
    out.block("form", "\n".join(_outcomes(rows, proposal)))
    out.block("model", proposal.may_touch, texts.CHANGES)
    out.say(texts.TO_USE.format(start=proposal.start, others=texts.OTHERS if len(proposal.files) > 1 else ""),
            *(f"{name}: {words}" for name, words in (newest(rows, "proposal") or {}).get("use", {}).items()))
    _files(out, rows, proposal)
    out.block("model", proposal.goal, texts.RESTS_ON)
    out.block("model", "\n".join(proposal.points), texts.ASSUMED)
    if not reported(rows):
        _what_was_read(out, rows)
    _tests(out, rows, proposal, owns)
    out.block("model", told, texts.LAST_WORDS)


def _never_started(proposal: Proposal, stored: Mapping[str, str]) -> list[str]:
    """The files that no test starts and that none which is started names, also not through another one."""
    reached, new = set[str](), {case.start for case in proposal.cases}
    while new:
        reached |= new
        words = "\n".join(stored.get(name, "") for name in new)
        new = {one.name for one in proposal.files if one.name not in reached and re.search(rf"(?<![\w@#$]){one.name}(?![\w@#$])", words, re.IGNORECASE)}
    return [one.name for one in proposal.files if one.name not in reached]


def _left_out(rows: Sequence[Row]) -> list[str]:
    """The tests that its user took out as wrong, and which of them had failed before."""
    names, failed = list[str](), set[str]()
    for at, row in enumerate(rows):
        if row.kind == "wrong":
            names += [test["name"] for test in row.body["tests"]]
            failed |= {one["test"] for one in (newest(rows[:at], "verdict") or {"results": ()})["results"] if one["passed"] is False}
    parts = ((texts.LEFT_AS_WRONG, [name for name in names if name not in failed]), (texts.FAILED_AND_LEFT, [name for name in names if name in failed]))
    return [text.format(names=", ".join(names)) for text, names in parts if names]


def _wishes(rows: Sequence[Row]) -> list[str]:
    """What the user wrote after the model's newest plan, so that no test looks at it, but for words beside tests of theirs; and for which of it no
    file was changed."""
    at = max(n for n, row in enumerate(rows) if row.kind == "proposal" and row.body["call"])
    last = max((n for n, row in enumerate(rows) if row.kind == "file"), default=0)
    wishes = [(n, f'"{_short(rows[n].body["text"], WISH_CHARS)}"') for n in range(at, len(rows)) if rows[n].kind == "order" and rows[n].body.get("text")
              and [row.kind for row in rows[n + 1:n + 2]] != ["tests"]]
    parts = ((", ".join(wish for n, wish in wishes if n < last), ""), (", ".join(wish for n, wish in wishes if n > last), texts.NO_FILE_CHANGED))
    return [texts.WISHED.format(wishes=some_) + more for some_, more in parts if some_]


def _short(text: str, most: int) -> str:
    first = text.strip().split("\n")[0]
    return first if first == text.strip() and len(first) <= most else first[: most - 3].rstrip() + "..."


def _so_far(out: Page, rows: Sequence[Row], proposal: Proposal | None, state: str, why: str, told: str, owns: bool) -> None:
    """A task that has not passed: the model's words, what it builds, and at rest also the tests and the files."""
    rests = state != "works"
    if rests and state != "asks":
        out.block("model", "\n".join(filter(None, (why, told))), texts.LAST_WORDS)
    if proposal:
        _planned(out, proposal)
    if rests and not reported(rows):
        _what_was_read(out, rows)
    if proposal is None:
        return
    if not rests:
        if proposal.cases:
            out.say(texts.TESTS_SO_FAR.format(names=_names(proposal.cases)))
        _against(out, rows, proposal)
        return
    stored, found = files(rows, proposal), verdict(rows, proposal)
    if proposal.cases:
        _tests(out, rows, proposal, owns)
        out.block("model", proposal.not_tested, texts.NOT_SHOWN)
        for one in _not_new(rows, proposal):
            out.say(one)
    if stored and proposal.cases:
        out.block("form", "\n".join(_outcomes(rows, proposal)), texts.TESTS_NOW)
        failed = held_failures(found)
        out.block("form", "\n\n".join(tests_text([case.test], case.start) for case in proposal.held if case.test.name in failed), texts.WHO_IS_WRONG)
    if stored:
        out.say(texts.FILES_NOW + ("" if passed(found) else texts.NOT_PASSED if proposal.cases else texts.ONLY_TO_LOOK))
        _files(out, rows, proposal)
    for at in reversed(range(len(rows))):
        then = proposal_of(rows[:at]) if rows[at].kind == "verdict" and passed(rows[at].body) and not passed(found) else None
        if then and then.code == rows[at].body["agreed"]:
            out.say(texts.FILES_THAT_PASSED.format(at=when(rows[at].at)))
            _files(out, rows[:at], then)
            return


def _files(out: Page, rows: Sequence[Row], proposal: Proposal) -> None:
    stored = files(rows, proposal)
    for one in proposal.files:
        out.say(texts.FILE.format(name=one.name, language=one.language) + ("" if one.name in stored else f" {texts.NOT_THERE}"))
        out.block("model", one.does)
        out.block(one.language, stored.get(one.name, ""))


def _outcomes(rows: Sequence[Row], proposal: Proposal) -> list[str]:
    """Each test, and what the last check of exactly these files says of it. The user sees also why a held-back one failed."""
    last = {one["test"]: one for one in (verdict(rows, proposal) or {"results": ()})["results"]}
    lines, new = [], _new(rows, proposal)
    for case in proposal.cases:
        found = last.get(case.test.name, {"passed": None, "why": ""})
        held = "" if case.test.shown else ", held back from the model" if case.test.name in new else ", held back, but the model knows this case"
        lines.append(f"{case.test.name}{held}: {({True: 'passed', False: 'failed', None: 'not tested'})[found['passed']]}")
        lines += [f"  {one}" for one in found["why"].split("\n")] if found["passed"] is False else []
    return lines


def _reads(rows: Sequence[Row]) -> list[str]:
    """What was read, source by source: the books of the manuals in one line, or the names in a live source, a line for each library, and what
    could not be read there."""
    lines: list[str] = []
    for source in dict.fromkeys(bare(body["source"]) for body in of(rows, "read")):
        reads, name = [body for body in of(rows, "read") if bare(body["source"]) == source], texts.source_name(source)
        again = Counter(copy_texts.AGAIN.format(what=one["what"], at=_minute(one["as_of"])) for one in reads if "copy" in one)
        reads = [one for one in reads if "copy" not in one]
        got, missed = [one for one in reads if one["got"]], [one for one in reads if not one["got"]]
        parts = [(texts.BOOKS.format(n=len(got)), ["; ".join(dict.fromkeys(book for one in got for book in one["came"]))])] if source == "manuals" else [
            (texts.READ.format(source=name, first=_minute(reads[0]["at"]), last=_minute(reads[-1]["at"])),
             _by_library([one["what"] for one in got])),
            (texts.NOT_READ.format(source=name), [f"{one['what']}: {one['came'][0]}" for one in missed]),
            (copy_texts.LOOKED_AGAIN.format(source=name), [f"{what} (times: {n})" for what, n in again.items()])]
        lines += [line for head, items in parts if any(items) for line in (head, *(f"  {item}" for item in dict.fromkeys(items)))]
    return lines


def _by_library(names: Collection[str]) -> list[str]:
    """The members of one library stand in one line, in the order in which they were read."""
    members: dict[str, list[str]] = {}
    for name in dict.fromkeys(names):
        library, member, end = name.partition("(")
        members.setdefault(library if name.endswith(")") else name, []).extend([end[:-1]] if member and name.endswith(")") else [])
    return [f"{library}({', '.join(found)})" if found else library for library, found in members.items()]


def _minute(at: str) -> str:
    return f"{at[:10]} {at[11:16]} UTC"


def _steps(rows: Sequence[Row]) -> list[str]:
    """What it did, one line for each step that left a row of its own."""
    tests = {body["id"]: body["test"] for body in of(rows, "job")}
    lines = []
    for kind, body, at in rows:
        if kind == "read":
            how = copy_texts.LOOKED.format(at=_minute(body["as_of"])) if "copy" in body else "read"
            lines.append(f"{when(at)} {how} in {texts.source_name(body['source'])}: {body['what']}" + ("" if body["got"] else f", but {body['came'][0]}"))
        elif kind == "file":
            lines.append(f"{when(at)} wrote {body['name']}, {body['text'].count(chr(10)) + 1} lines")
        elif kind == "ran":
            lines.append(f"{when(at)} ran {tests[body['id']]}: {_ended(evidence_of(body["evidence"]))}")
        elif kind == "verdict":
            good = sum(one["passed"] is True for one in body["results"])
            lines.append(f"{when(at)} checked: {good} of {len(body['results'])} tests passed")
    return lines


def _ended(evidence: Evidence) -> str:
    return f"return code {evidence.return_code}" if evidence.ran is Ran.ENDED else str(evidence.ran.value).replace("_", " ")


def _names(cases: Collection[Case]) -> str:
    return ", ".join(case.test.name for case in cases)
