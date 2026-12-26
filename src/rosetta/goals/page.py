"""What a user sees of a goal, computed from its rows: how it stands, the proposal to agree to, the result (ADR-0029).

What the model wrote is marked as its words. Everything else is what this package wrote down while it happened, and what is not tested
stands first.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from rosetta.coding_loop.evidence import Evidence, Ran
from rosetta.goals import texts
from rosetta.goals.agreement import Case, Proposal
from rosetta.goals.goal import (
    agreed,
    files,
    passed,
    proposal_of,
    runs_of,
    tests_text,
    tree,
    users_words,
    verdict,
)
from rosetta.goals.log import Row, newest, of, since
from rosetta.goals.loop import calls_of, tokens_of
from rosetta.goals.place import evidence_of

ABOUT_CHARS = 60
STEPS_SHOWN = 10
ENDED = ("passed", "not_finished", "stopped")
SMALL = ("task", "order", "question", "asked", "cannot", "doubt", "proposal", "yes", "file", "verdict", "read", "stopped", "end")  # for a list

Part = tuple[str, list[str]]  # "say": our sentences; "model": words of the model; "form" and "data": a block; or the language of a file


@dataclass
class Page:
    parts: list[Part] = field(default_factory=list)
    orders: list[str] = field(default_factory=list)  # whole lines that fit next
    task: dict[str, Any] = field(default_factory=dict)  # the same for a program

    def say(self, *lines: str) -> None:
        self.parts.append(("say", list(lines)))

    def block(self, kind: str, text: str, head: str = "") -> None:
        """A block, under a sentence of ours that says what it is. Nothing at all when it is empty."""
        if text.strip():
            self.parts += [*([("say", [head])] if head else []), (kind, text.split("\n"))]


def state_of(rows: Sequence[Row]) -> str:
    """One of the keys of `texts.STATES` but "waits"."""
    now = since(list(rows), "question")
    if stop := newest(now, "stopped"):
        return "stopped" if stop["final"] else "paused"
    if not of(now, "end"):
        return "works"
    if of(now, "asked"):
        return "asks"
    if of(now, "doubt"):
        return "doubts"
    proposal = agreed(rows)
    if proposal is None and proposal_of(rows) is not None and not of(now, "cannot"):
        return "proposes"
    return "passed" if proposal and passed(verdict(rows, proposal)) else "not_finished"


def sources(rows: Sequence[Row]) -> list[str]:
    """What a user must be allowed to read to see this task."""
    return sorted({body["source"] for body in of(rows, "read")})


def about(rows: Sequence[Row]) -> str:
    first = str(rows[0].body["goal"]).strip().split("\n")[0]
    return first if len(first) <= ABOUT_CHARS else first[: ABOUT_CHARS - 3].rstrip() + "..."


def when(at: float) -> str:
    return f"{datetime.fromtimestamp(at, UTC):%Y-%m-%d %H:%M} UTC"


def line(code: str, rows: Sequence[Row], sees: bool, waits: bool = False) -> dict[str, Any]:
    """One task in a list. Who may not see it learns its state, and once it was agreed to also what it has read."""
    state = state_of(rows)
    return {"code": code, "system": rows[0].body["system"], "state": state, "at": rows[0].at, "sources": sources(rows) if sees or of(rows, "yes") else [],
            "said": texts.STATES["waits" if waits else state], "about": about(rows) if sees else ""}


def page(code: str, rows: Sequence[Row], sees: bool, owns: bool, waits: bool = False) -> Page:
    """All of it, for a user who may see this task. Only its owner is told the orders that change something."""
    head = line(code, rows, sees, waits)
    state, system = head["state"], head["system"]
    out = Page(task={name: head[name] for name in ("code", "system", "state", "at", "sources", "about")})
    out.say(texts.HEAD.format(code=code, system=system, state=head["said"], at=when(rows[0].at)))
    if not sees:
        read = ", ".join(map(texts.source_name, sources(rows))) or "nothing so far"
        out.say(texts.NOT_FOR_YOU.format(system=system, sources=read) if owns or of(rows, "yes") else texts.NOT_YET)
        return out
    now = since(list(rows), "question")
    proposal, told = agreed(rows) or proposal_of(rows), _told(now)
    stored = files(rows, proposal) if proposal else {}
    out.task |= {"told": told, "proposal": proposal.code if proposal else "", "question": (newest(now, "asked") or {}).get("question", ""),
                 "start": proposal.start if proposal else "",
                 "files": [{"name": name, "language": proposal.language_of(name), "text": text} for name, text in stored.items()] if proposal else []}
    if agreed(rows) and state != "passed":
        at, left = next((row.at, row.body["without"]) for row in reversed(rows) if row.kind == "yes")
        more = texts.ANOTHER_YES.format(code=out.task["proposal"]) if owns and state == "works" else ""
        out.say(texts.AGREED.format(at=when(at), left=f"without these tests: {', '.join(left)}" if left else "with all tests of the proposal") + more)
    if state == "works":
        steps = _steps(rows)[-STEPS_SHOWN:]
        out.say(texts.SO_FAR.format(calls=len(calls_of(of(rows, "message"))), runs=len(runs_of(rows))) + (texts.LAST_STEPS if steps else ""))
        out.block("data", "\n".join(steps))
    elif state in ("paused", "stopped"):
        out.say(str(newest(now, "stopped")["text"]) + (_runs_left(rows, system) if state == "stopped" else ""))  # type: ignore[index]
    elif state == "asks":
        out.block("model", out.task["question"])
    elif state == "doubts" and proposal:
        _doubt(out, rows, proposal, newest(now, "doubt")["tests"])  # type: ignore[index]
    elif state == "proposes" and proposal:
        _proposal(out, rows, proposal, told)
    elif state == "passed" and proposal:
        _result(out, rows, proposal, told)
    if state in ("doubts", "not_finished", "paused", "stopped"):
        _so_far(out, rows, proposal, (newest(now, "cannot") or {}).get("why", ""), told, tests=state != "doubts")
    used = _used(rows, proposal) if proposal and state in ENDED + ("doubts", "paused") else {}
    if used:
        out.say(texts.USED.format(**{name: f"{took:,} of {most:,}" for name, (took, most) in used.items()}))
    _ways(out, code, state, rows, owns, any(took >= most for took, most in used.values()))
    return out


def _runs_left(rows: Sequence[Row], system: str) -> str:
    """What is true now of the runs of a task that was stopped."""
    gone, runs = {body["id"] for body in of(rows, "cleared")}, [body["id"] for body in runs_of(rows)]
    left = [run for run in runs if run not in gone]
    return texts.NOT_GONE.format(system=system, names=", ".join(left)) if left else texts.ALL_GONE.format(system=system) if runs else ""


def _told(now: Sequence[Row]) -> str:
    return next((str(body["content"]) for body in reversed(of(now, "message")) if body["role"] == "assistant" and body.get("content")), "")


def _used(rows: Sequence[Row], proposal: Proposal) -> dict[str, tuple[int, int]]:
    """What the goal took of each agreed limit, and the limit."""
    took = {"calls": len(calls_of(of(rows, "message"))), "jobs": len(runs_of(rows)), "hand_ins": len(of(since(list(rows), "yes"), "hand_in")),
            "tokens": tokens_of(rows)}
    return {name: (took[name], most) for name, most in proposal.limits}


def _ways(out: Page, code: str, state: str, rows: Sequence[Row], owns: bool, used_up: bool) -> None:
    """The orders that fit next, each as a whole line."""
    if not owns:
        return
    lines, shown = [], proposal_of(rows)
    if shown and state == "proposes":
        pairs = shown.against()
        if not pairs:
            out.orders.append(f"agree {shown.code}")
            lines.append(texts.TO_AGREE.format(code=shown.code))
        lines.append(texts.TO_LEAVE_OUT.format(code=shown.code, name=pairs[0][1] if pairs else "NAME, NAME"))
    if shown and state == "doubts":
        lines.append(texts.TEST_IS_WRONG.format(code=shown.code, names=", ".join((newest(rows, "doubt") or {})["tests"])))
    if state in texts.TO_ANSWER and (state != "stopped" or newest(rows, "stopped")["reason"] == "user"):  # type: ignore[index]
        lines.append(texts.USED_UP if used_up and state in ENDED else texts.TO_ANSWER[state].format(code=code))
    if state == "works":  # else the chat would put an end into the field where an answer is asked for
        out.orders += [f"result of task {code}", f"stop task {code}"]
        lines.append(texts.TO_SEE.format(code=code))
    if state in ("works", "asks", "doubts", "proposes", "paused"):
        lines.append(texts.TO_STOP.format(code=code))
    if lines:
        out.say("\n".join(f"- {one}" for one in lines))


def _proposal(out: Page, rows: Sequence[Row], proposal: Proposal, told: str) -> None:
    points, first = proposal.points, len(proposal.to_decide)
    before = rows[: len(rows) - len(since(list(rows), "question"))]
    if last := agreed(before) or proposal_of(before):
        out.say(_changed(last, proposal, next(row.at for row in reversed(before) if row.kind == "proposal")))
    out.block("model", told)
    out.block("model", "\n".join(points[:first]), texts.TO_DECIDE)
    out.block("model", "\n".join(points[first:]), texts.ASSUMED)
    if reads := _reads(rows):
        out.block("data", "\n".join(reads), texts.WHAT_WAS_READ)
    else:
        out.say(texts.NOTHING_READ)
    out.block("model", proposal.goal, texts.IT_WILL_BE)
    out.say("\n".join(f"- {texts.FILE.format(name=one.name, language=one.language, does=one.does)}" for one in proposal.files),
            texts.YOU_START.format(start=proposal.start))
    held = _names(proposal.held)
    asked = newest(rows, "proposal") or {"own": 0, "users": 0}
    added = _names(proposal.cases[asked["own"] + asked["users"]:])
    out.say(texts.TESTS_ARE.format(system=proposal.system) + (" " + texts.HELD_ARE.format(names=held) if held else ""),
            *([texts.ADDED.format(names=added)] if added else []), *([] if _any_new(rows, proposal) else [texts.NOT_NEW]))
    out.block("form", "\n\n".join(tests_text([case.test], case.start) for case in proposal.cases))
    if pairs := proposal.against():
        out.say(texts.AGAINST.format(pairs=", ".join(f"{one} and {other}" for one, other in pairs)))
    out.block("model", proposal.may_touch, texts.MAY_CHANGE)
    out.block("model", proposal.not_tested, texts.NOT_SHOWN)
    out.say(texts.LIMITS.format(**{name: f"{value:,}" for name, value in proposal.limits}), texts.WHO_SEES.format(system=proposal.system))


def _changed(old: Proposal, new: Proposal, at: float) -> str:
    """What a proposal has otherwise than the one that its user saw before."""
    if old == new:
        return texts.UNCHANGED
    was, now = ({case.test.name: case for case in one.cases} for one in (old, new))
    tests = [[name for name in now if name in was and now[name] != was[name]], [name for name in now if name not in was],
             [name for name in was if name not in now]]
    parts = [f"{what} ({', '.join(names)})" for what, names in zip(texts.TESTS_THAT, tests, strict=True) if names]
    parts += [what for name, what in texts.PARTS.items() if getattr(old, name) != getattr(new, name)]
    return texts.CHANGED.format(at=when(at), parts=", ".join(parts))


def _any_new(rows: Sequence[Row], proposal: Proposal) -> bool:
    return bool(proposal.new_to_the_model("\n".join((users_words(rows), proposal.goal, *proposal.points))))


def _doubt(out: Page, rows: Sequence[Row], proposal: Proposal, names: Sequence[str]) -> None:
    out.say(texts.WHO_IS_WRONG)
    why = {one["test"]: one["why"] for one in (verdict(rows, proposal) or {"results": ()})["results"]}
    for case in proposal.held:
        if case.test.name in names:
            out.block("form", tests_text([case.test], case.start))
            out.block("data", why.get(case.test.name, ""))


def _result(out: Page, rows: Sequence[Row], proposal: Proposal, told: str) -> None:
    yes = newest(rows, "yes") or {}
    first = [texts.ONE_SYSTEM.format(system=proposal.system), texts.NOT_LOOKED_AT]
    if left := ", ".join(yes.get("without", ())):
        first.append(texts.LEFT_AT_YES.format(names=left))
    first += [texts.PART_NOT_COMPARED.format(name=case.test.name) for case in proposal.cases if case.test.not_compared]
    first += [] if _any_new(rows, proposal) else [texts.NOT_NEW]
    out.say(texts.NOT_TESTED, "\n".join(f"- {one}" for one in first))
    out.block("model", proposal.not_tested, texts.MODEL_SAYS_NOT_TESTED)
    ended = next(row.at for row in reversed(rows) if row.kind == "verdict")
    out.say(texts.TESTED.format(n=len(proposal.cases), system=proposal.system, at=when(ended), sum=tree(proposal, files(rows, proposal))[:12]))
    out.block("form", "\n".join(_outcomes(rows, proposal)))
    out.block("model", proposal.may_touch, texts.CHANGES)
    out.say(texts.TO_USE.format(start=proposal.start, others=texts.OTHERS if len(proposal.files) > 1 else ""))
    _files(out, rows, proposal)
    out.block("model", "\n".join((proposal.goal, *proposal.points)), texts.RESTS_ON)
    out.block("data", "\n".join(_reads(rows)))
    out.block("model", told, texts.LAST_WORDS)


def _so_far(out: Page, rows: Sequence[Row], proposal: Proposal | None, why: str, told: str, tests: bool) -> None:
    out.block("model", "\n".join(filter(None, (why, told))), texts.LAST_WORDS)
    if proposal is None or not files(rows, proposal):
        return
    if tests and agreed(rows):
        out.block("form", "\n".join(_outcomes(rows, proposal)), texts.TESTS_NOW)
    out.say(texts.FILES_NOW + ("" if passed(verdict(rows, proposal)) else texts.NOT_PASSED))
    _files(out, rows, proposal)


def _files(out: Page, rows: Sequence[Row], proposal: Proposal) -> None:
    stored = files(rows, proposal)
    for one in proposal.files:
        out.say(texts.FILE.format(name=one.name, language=one.language, does=one.does) + ("" if one.name in stored else f" {texts.NOT_THERE}"))
        out.block(one.language, stored.get(one.name, ""))


def _outcomes(rows: Sequence[Row], proposal: Proposal) -> list[str]:
    """Each agreed test, and what the last check of exactly these files says of it. The user sees also why a held-back one failed."""
    last = {one["test"]: one for one in (verdict(rows, proposal) or {"results": ()})["results"]}
    lines = []
    for case in proposal.cases:
        found = last.get(case.test.name, {"passed": None, "why": ""})
        held = "" if case.test.shown else ", held back from the model"
        lines.append(f"{case.test.name}{held}: {({True: 'passed', False: 'failed', None: 'not tested'})[found['passed']]}")
        lines += [f"  {one}" for one in found["why"].split("\n")] if found["passed"] is False else []
    return lines


def _reads(rows: Sequence[Row]) -> list[str]:
    """What was read, source by source: the books of the manuals in one line, or the names in a live source, a line for each library, and what
    could not be read there."""
    lines: list[str] = []
    for source in dict.fromkeys(body["source"] for body in of(rows, "read")):
        reads, name = [body for body in of(rows, "read") if body["source"] == source], texts.source_name(source)
        got, missed = [one for one in reads if one["got"]], [one for one in reads if not one["got"]]
        parts = [(texts.BOOKS.format(n=len(got)), ["; ".join(dict.fromkeys(book for one in got for book in one["came"]))])] if source == "manuals" else [
            (texts.READ.format(source=name, first=_minute(reads[0]["at"]), last=_minute(reads[-1]["at"])),
             _by_library([one["what"] for one in got])),
            (texts.NOT_READ.format(source=name), [f"{one['what']}: {one['came'][0]}" for one in missed])]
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
            lines.append(f"{when(at)} read in {texts.source_name(body['source'])}: {body['what']}" + ("" if body["got"] else f", but {body['came'][0]}"))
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
