"""What a user sees of a goal, computed from its rows: how it stands, the proposal to agree to, the result (ADR-0029).

What the model wrote is marked as its words. Everything else is what this package wrote down while it happened, and what is not tested
stands first.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from rosetta.coding_loop.evidence import Evidence, Ran
from rosetta.goals import texts
from rosetta.goals.agreement import Case, Proposal
from rosetta.goals.goal import (
    Found,
    agreed,
    files,
    judged,
    passed,
    proposal_of,
    runs_of,
    tests_text,
    tree,
    verdict,
)
from rosetta.goals.log import Row, newest, of, since
from rosetta.goals.loop import calls_of, tokens_of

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

    def block(self, kind: str, text: str) -> None:
        if text.strip():
            self.parts.append((kind, text.split("\n")))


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
    """One task in a list. Who may not see it learns its state and its sources."""
    state = state_of(rows)
    return {"code": code, "system": rows[0].body["system"], "state": state, "at": rows[0].at, "sources": sources(rows),
            "said": texts.STATES["waits" if waits else "on_request" if _on_request(rows) else state], "about": about(rows) if sees else ""}


def _on_request(rows: Sequence[Row]) -> bool:
    return (newest(rows, "stopped") or {}).get("reason") == "user"


def page(code: str, rows: Sequence[Row], sees: bool, owns: bool, waits: bool = False) -> Page:
    """All of it, for a user who may see this task. Only its owner is told the orders that change something."""
    head = line(code, rows, sees, waits)
    state, system = head["state"], head["system"]
    out = Page(task={name: head[name] for name in ("code", "system", "state", "at", "sources", "about")})
    out.say(texts.HEAD.format(code=code, system=system, state=head["said"], at=when(rows[0].at)))
    if not sees:
        out.say(texts.NOT_FOR_YOU.format(system=system, sources=", ".join(map(texts.source_name, head["sources"])) or "nothing so far"))
        return out
    now = since(list(rows), "question")
    proposal, told = agreed(rows) or proposal_of(rows), _told(now)
    out.task |= {"told": told, "proposal": proposal.code if proposal else "", "question": (newest(now, "asked") or {}).get("question", ""),
                 "start": proposal.start if proposal else "", "files": [
                     {"name": one.name, "language": one.language, "text": files(rows, proposal)[one.name]}
                     for one in proposal.files if one.name in files(rows, proposal)] if proposal else []}
    if state == "works":
        out.say(texts.SO_FAR.format(calls=len(calls_of(of(rows, "message"))), runs=len(runs_of(rows))))
        out.block("data", "\n".join(_steps(rows)[-STEPS_SHOWN:]))
    elif state in ("paused", "stopped"):
        out.say(str(newest(now, "stopped")["text"]))  # type: ignore[index]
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
        pairs, held = shown.against(), [case.test.name for case in shown.held]
        if not pairs:
            out.orders.append(f"agree {shown.code}")
            lines.append(texts.TO_AGREE.format(code=shown.code))
        if len(held) > 1:
            lines.append(texts.TO_LEAVE_OUT.format(code=shown.code, name=next((name for pair in pairs for name in pair if name in held), held[0])))
    if shown and state == "doubts":
        lines.append(texts.TEST_IS_WRONG.format(code=shown.code, names=", ".join((newest(rows, "doubt") or {})["tests"])))
    if state in texts.TO_ANSWER:
        lines.append(texts.USED_UP if used_up and state in ENDED else texts.TO_ANSWER[state].format(code=code))
    if state == "works":
        out.orders.append(f"result of task {code}")
        lines.append(texts.TO_SEE.format(code=code))
    if state in ("works", "asks", "doubts", "proposes", "paused"):
        out.orders.append(f"stop task {code}")
        lines.append(texts.TO_STOP.format(code=code))
    if lines:
        out.say("\n".join(f"- {one}" for one in lines))


def _proposal(out: Page, rows: Sequence[Row], proposal: Proposal, told: str) -> None:
    out.block("model", told)
    out.say(texts.IT_WILL_BE)
    out.block("model", proposal.goal)
    out.say("\n".join(f"- {texts.FILE.format(name=one.name, language=one.language, does=one.does)}" for one in proposal.files),
            texts.YOU_START.format(start=proposal.start))
    held = _names(proposal.held)
    out.say(texts.TESTS_ARE.format(system=proposal.system) + (" " + texts.HELD_ARE.format(names=held) if held else ""))
    out.block("form", "\n\n".join(tests_text([case.test], case.start) for case in proposal.cases))
    if pairs := proposal.against():
        out.say(texts.AGAINST.format(pairs=", ".join(f"{one} and {other}" for one, other in pairs)))
    out.say(texts.MAY_CHANGE)
    out.block("model", proposal.may_touch)
    out.say(texts.NOT_SHOWN)
    out.block("model", proposal.not_tested)
    out.say(texts.LIMITS.format(**{name: f"{value:,}" for name, value in proposal.limits}))


def _doubt(out: Page, rows: Sequence[Row], proposal: Proposal, names: Sequence[str]) -> None:
    out.say(texts.WHO_IS_WRONG)
    for case in proposal.held:
        if case.test.name in names:
            out.block("form", tests_text([case.test], case.start))
            out.block("data", _why(rows, case, proposal))


def _result(out: Page, rows: Sequence[Row], proposal: Proposal, told: str) -> None:
    yes = newest(rows, "yes") or {}
    first = [texts.ONE_SYSTEM.format(system=proposal.system), texts.NOT_LOOKED_AT]
    if left := ", ".join(yes.get("without", ())):
        first.append(texts.LEFT_AT_YES.format(names=left))
    first += [texts.PART_NOT_COMPARED.format(name=case.test.name) for case in proposal.cases if case.test.not_compared]
    out.say(texts.NOT_TESTED, "\n".join(f"- {one}" for one in first), texts.MODEL_SAYS_NOT_TESTED)
    out.block("model", proposal.not_tested)
    ended = next(row.at for row in reversed(rows) if row.kind == "verdict")
    out.say(texts.TESTED.format(n=len(proposal.cases), system=proposal.system, at=when(ended), sum=tree(proposal, files(rows, proposal))[:12]),
            _writers(rows, proposal))
    out.block("form", "\n".join(_outcomes(rows, proposal)))
    out.say(texts.CHANGES)
    out.block("model", proposal.may_touch)
    out.say(texts.TO_USE.format(start=proposal.start, others=texts.OTHERS if len(proposal.files) > 1 else ""))
    _files(out, rows, proposal)
    out.say(texts.RESTS_ON)
    out.block("model", proposal.goal)
    out.block("data", "\n".join(_reads(rows)))
    out.say(texts.LAST_WORDS)
    out.block("model", told)


def _so_far(out: Page, rows: Sequence[Row], proposal: Proposal | None, why: str, told: str, tests: bool) -> None:
    if why or told:
        out.say(texts.LAST_WORDS)
        out.block("model", why)
        out.block("model", told)
    if proposal is None or not files(rows, proposal):
        return
    if tests and agreed(rows):
        out.say(texts.TESTS_NOW)
        out.block("form", "\n".join(_outcomes(rows, proposal)))
    out.say(texts.FILES_NOW + ("" if passed(verdict(rows, proposal)) else texts.NOT_PASSED))
    _files(out, rows, proposal)


def _files(out: Page, rows: Sequence[Row], proposal: Proposal) -> None:
    stored = files(rows, proposal)
    for one in proposal.files:
        out.say(texts.FILE.format(name=one.name, language=one.language, does=one.does) + ("" if one.name in stored else f" {texts.NOT_THERE}"))
        out.block(one.language, stored.get(one.name, ""))


def _outcomes(rows: Sequence[Row], proposal: Proposal) -> list[str]:
    """Each agreed test, and what the last check of exactly these files says of it."""
    last = {one["test"]: one["passed"] for one in (verdict(rows, proposal) or {"results": ()})["results"]}
    words = {True: "passed", False: "failed", None: "not tested"}
    lines = []
    for case in proposal.cases:
        name = case.test.name + ("" if case.test.shown else ", held back from the model")
        lines.append(f"{name}: {words[last.get(case.test.name)]}")
        if last.get(case.test.name) is False:
            lines += [f"  {one}" for one in _why(rows, case, proposal).split("\n")]
    return lines


def _writers(rows: Sequence[Row], proposal: Proposal) -> str:
    """How many of the tests each of the three wrote."""
    body, still = newest(rows, "proposal") or {}, {case.test.name for case in proposal.cases}
    names = [case.test.name for case in Proposal.from_text(body["text"]).cases]
    mine, users = body["own"], body["own"] + body["users"]
    counts = {"model": names[:mine], "user": names[mine:users], "second": names[users:]}
    return texts.WRITERS.format(names=", ".join(
        f"{texts.WROTE[who]} ({n})" for who, wrote in counts.items() if (n := len(still.intersection(wrote)))))


def _why(rows: Sequence[Row], case: Case, proposal: Proposal) -> str:
    """What the newest check of an agreed test showed. The user sees of a held-back test what the model sees of a shown one."""
    ended, work = {body["id"]: body for body in of(rows, "ran")}, f":{case.start}:{case.test.name}"
    run = next((ended[job["id"]] for job in reversed(of(rows, "job")) if job["work"].endswith(work) and job["id"] in ended), None)
    seen = replace(case, test=replace(case.test, shown=True))
    return judged(seen, Found.from_row(run), "It wrote", proposal.system)[1] if run else ""


def _reads(rows: Sequence[Row]) -> list[str]:
    """What was read, source by source: the books of the manuals, or the names in a live source and what could not be read there."""
    lines: list[str] = []
    for source in dict.fromkeys(body["source"] for body in of(rows, "read")):
        reads, name = [body for body in of(rows, "read") if body["source"] == source], texts.source_name(source)
        got, missed, system = [one for one in reads if one["got"]], [one for one in reads if not one["got"]], f"{source.partition(' ')[2]}:"
        parts = [(texts.BOOKS.format(n=len(got)), [book for one in got for book in one["came"]])] if source == "manuals" else [
            (texts.READ.format(source=name, first=_minute(reads[0]["at"]), last=_minute(reads[-1]["at"])),
             [one["what"].removeprefix(system) for one in got]),
            (texts.NOT_READ.format(source=name), [f"{one['what'].removeprefix(system)}: {one['came'][0]}" for one in missed])]
        lines += [line for head, items in parts if items for line in (head, *(f"  {item}" for item in dict.fromkeys(items)))]
    return lines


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
            lines.append(f"{when(at)} ran {tests[body['id']]}: {_ended(Found.from_row(body).evidence)}")
        elif kind == "verdict":
            good = sum(one["passed"] is True for one in body["results"])
            lines.append(f"{when(at)} checked: {good} of {len(body['results'])} tests passed")
    return lines


def _ended(evidence: Evidence | None) -> str:
    if evidence is None:
        return "not run"
    return f"return code {evidence.return_code}" if evidence.ran is Ran.ENDED else str(evidence.ran.value).replace("_", " ")


def _names(cases: Collection[Case]) -> str:
    return ", ".join(case.test.name for case in cases)
