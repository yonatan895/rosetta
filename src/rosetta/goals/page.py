"""What a user sees of a goal, computed from its rows: how it stands, the proposal to agree to, the result (ADR-0029).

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
from rosetta.goals.agreement import Case, Proposal
from rosetta.goals.goal import (
    agreed,
    files,
    held_failures,
    left_of,
    may_run,
    no_access,
    passed,
    proposal_of,
    runs_of,
    some,
    tests_text,
    tree,
    users_words,
    verdict,
)
from rosetta.goals.limits import Limits
from rosetta.goals.log import TURN, Row, newest, of, since
from rosetta.goals.loop import calls_of, tokens_of
from rosetta.goals.place import evidence_of
from rosetta.zos_names import bare

ABOUT_CHARS, WISH_CHARS = 60, 200
DAY_S = 86_400.0
STEPS_SHOWN = 10
ENDED = ("passed", "not_finished", "stopped")
LIVE = ("works", "asks", "proposes", "paused")
LAST = ("task", "order", "end", "stopped")  # the newest of these says how long a task is kept
SMALL = (*LAST, *TURN, "asked", "cannot", "proposal", "yes", "file", "verdict", "read")  # for a list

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
    now = since(list(rows), *TURN)
    if stop := newest(now, "stopped"):
        return "stopped" if stop["reason"] == "user" else "paused"
    if not of(now, "end"):
        return "works"
    if of(now, "asked"):
        return "asks"
    proposal = agreed(rows)
    if proposal is None and proposal_of(rows) is not None and not of(now, "cannot"):
        return "proposes"
    return "passed" if proposal and passed(verdict(rows, proposal)) else "not_finished"


def seen(rows: Sequence[Row]) -> bool:
    """Whether its user has given an order since it came to rest, and so knows how it stands."""
    return next(row.kind for row in reversed(rows) if row.kind in LAST) == "order" or state_of(rows) == "stopped"


def sources(rows: Sequence[Row]) -> list[str]:
    """What a user must be allowed to read to see this task, without the accounts, of which a reader may not know."""
    return sorted({bare(body["source"]) for body in of(rows, "read")})


def about(rows: Sequence[Row]) -> str:
    return _short(str(rows[0].body["goal"]).strip().split("\n")[0], ABOUT_CHARS)


def when(at: float) -> str:
    return f"{datetime.fromtimestamp(at, UTC):%Y-%m-%d %H:%M} UTC"


def line(code: str, rows: Sequence[Row], sees: bool, waits: bool = False) -> dict[str, Any]:
    """One task in a list. Who may not see it learns its state, and once it was agreed to also what it has read."""
    state = state_of(rows)
    return {"code": code, "system": rows[0].body["system"], "state": state, "at": rows[0].at, "sources": sources(rows) if sees or of(rows, "yes") else [],
            "said": texts.STATES["waits" if waits else state], "about": about(rows) if sees else ""}


def page(code: str, rows: Sequence[Row], sees: bool, owns: bool, limits: Limits, waits: bool = False) -> Page:
    """All of it, for a user who may see this task. Who does not own it is told of one order that changes something, to stop it."""
    head = line(code, rows, sees, waits)
    state, system = head["state"], head["system"]
    out = Page(task={name: head[name] for name in ("code", "system", "state", "at", "sources", "about")})
    rests = "" if state == "works" else texts.RESTS.format(at=when(next(row.at for row in reversed(rows) if row.kind in ("end", "stopped"))))
    out.say(texts.HEAD.format(code=code, system=system, state=head["said"], at=when(rows[0].at), rests=rests))
    if sees:
        out.say(f"> {about(rows)}")  # a quotation: these are the words of its user
    if not sees:
        read = ", ".join(map(texts.source_name, sources(rows))) or "nothing so far"
        out.say(texts.NOT_FOR_YOU.format(system=system, sources=read) if owns or of(rows, "yes") else texts.NOT_YET)
        _ways(out, code, state, rows, False, ())
        return out
    now = since(list(rows), "question")
    proposal, told = agreed(rows) or proposal_of(rows), _told(now)
    stored = files(rows, proposal) if proposal else {}
    out.task |= {"live": bool(runs_of(rows)) or any(source.startswith("zos") for source in sources(rows)), "told": told, "proposal": proposal.code if proposal else "", "question": (newest(now, "asked") or {}).get("question", ""),
                 "start": proposal.start if proposal else "",
                 "files": [{"name": name, "language": proposal.language_of(name), "text": text} for name, text in stored.items()] if proposal else []}
    if may_run(rows) and state != "passed":
        yes = next(row for row in reversed(rows) if row.kind == "yes")
        left = f"without these tests: {', '.join(yes.body['without'])}" if yes.body["without"] else "with all tests of the proposal"
        more = texts.ANOTHER_YES.format(code=yes.body["code"]) if owns and state == "works" else ""
        out.say(texts.AGREED.format(at=when(yes.at), left=left) + more)
    if (state == "not_finished" or state in ("proposes", "passed") and not told) and (why := _why_ended(now, limits)):
        out.say(why)
    if state == "works":
        steps = _steps(rows)[-STEPS_SHOWN:]
        out.say(texts.SO_FAR.format(calls=len(calls_of(of(rows, "message"))), runs=len(runs_of(rows))) + (texts.LAST_STEPS if steps else ""))
        out.block("data", "\n".join(steps))
    elif state in ("paused", "stopped"):
        out.say(str(newest(now, "stopped")["text"]) + (_runs_left(rows, system) if state == "stopped" else ""))  # type: ignore[index]
    elif state == "asks":
        out.block("model", out.task["question"])
    elif state == "proposes" and proposal:
        _proposal(out, rows, proposal, told, owns)
    elif state == "passed" and proposal:
        _result(out, rows, proposal, told)
    if state in ("not_finished", "paused", "stopped"):
        _so_far(out, rows, proposal, (newest(now, "cannot") or {}).get("why", ""), told)
    if of(rows, "in_parts"):
        out.say(texts.IN_PARTS)
    used = _used(rows)
    used_up = [name for name, took in used.items() if took >= getattr(limits, name)] if state in ENDED else []
    if used_up or agreed(rows) and state in (*ENDED, "paused"):
        out.say(texts.USED.format(calls=f"{used['calls']:,} of {limits.calls:,}", jobs=f"{used['jobs']:,} of {limits.jobs:,}"))
    refused, names = no_access(of(rows, "ran"))
    if refused:
        out.say(texts.NO_ACCESS.format(system=system, n=refused, names=f": {some(names)}" if names else ""))
    if state in ENDED:
        out.say(texts.KEPT_UNTIL.format(at=when(max(row.at for row in rows if row.kind in LAST) + limits.keep_days * DAY_S)))
    _ways(out, code, state, rows, owns, used_up)
    return out


def _runs_left(rows: Sequence[Row], system: str) -> str:
    """What is true now of the runs of a task that was stopped."""
    runs = {body["id"] for body in runs_of(rows)}
    left = [run for run in left_of(rows) if run in runs]
    return texts.NOT_GONE.format(system=system, names=", ".join(left)) if left else texts.ALL_GONE.format(system=system) if runs else ""


def _told(now: Sequence[Row]) -> str:
    """The newest words of the model, but not of a reply that was cut, of which nothing is taken."""
    said = [*reversed(of(now, "message"))]
    return next((str(one["content"]) for one, then in zip(said, [{}, *said], strict=False) if one["role"] == "assistant" and one.get("content")
                 and then.get("content") != texts.CUT), "")


def _used(rows: Sequence[Row]) -> dict[str, int]:
    """What the goal took of each limit that counts for all of it."""
    return {"calls": len(calls_of(of(rows, "message"))), "jobs": len(runs_of(rows)), "tokens": tokens_of(rows)}


def _why_ended(now: Sequence[Row], limits: Limits) -> str:
    """Why a turn ended, where the model did not end it in its own words."""
    why = (newest(now, "end") or {}).get("why") or ("hand_ins" if len(of(now, "hand_in")) >= limits.hand_ins else "")
    return texts.WHY_ENDED[why] if why else ""


def _ways(out: Page, code: str, state: str, rows: Sequence[Row], owns: bool, used_up: Collection[str]) -> None:
    """The orders that fit next, each as a whole line."""
    lines = _own_ways(out, code, state, rows, used_up) if owns else []
    if state in LIVE:
        lines.append(texts.TO_STOP.format(code=code))
    if lines:
        out.say("\n".join(f"- {one}" for one in lines))


def _own_ways(out: Page, code: str, state: str, rows: Sequence[Row], used_up: Collection[str]) -> list[str]:
    lines, shown = [], proposal_of(rows)
    if shown and state == "proposes":
        pairs = shown.against()
        if not pairs:
            out.orders.append(f"agree {shown.code}")
            lines.append(texts.TO_AGREE.format(code=shown.code))
        theirs = _brought(rows, shown)  # the wrong one of two is hardly the one that its user brought
        lines.append(texts.TO_LEAVE_OUT.format(code=shown.code, name=next(
            (one for one in reversed(pairs[0]) if one not in theirs), pairs[0][1]) if pairs else "NAME, NAME"))
        out.say(texts.COMPARE.format(code=code))
    if state == "not_finished" and "jobs" not in used_up and (proposal := agreed(rows)):
        yes, found = newest(rows, "yes") or {}, verdict(rows, proposal) or {"results": ()}
        failed = [one["test"] for one in found["results"] if one["passed"] is False]
        lines.append(texts.TEST_IS_WRONG.format(code=yes["code"], names=", ".join([*yes["without"], *(
            failed if 0 < len(failed) < len(proposal.cases) else ["NAME"])])))
    if state in texts.TO_ANSWER:
        lines.append(texts.USED_UP.format(names=", ".join(texts.LIMIT_NAMES[one] for one in used_up)) if used_up
                     else texts.TO_ANSWER[state].format(code=code))
    if state == "works":  # else the chat would put an end into the field where an answer is asked for
        out.orders += [f"result of task {code}", f"stop task {code}"]
        lines.append(texts.TO_SEE.format(code=code))
    return lines


def _proposal(out: Page, rows: Sequence[Row], proposal: Proposal, told: str, owns: bool) -> None:
    points, first = proposal.points, len(proposal.to_decide)
    before = rows[: len(rows) - len(since(list(rows), "question"))]
    if last := agreed(before) or proposal_of(before):
        out.say(_changed(last, proposal, next(row.at for row in reversed(before) if row.kind == "proposal")))
    out.block("model", told, texts.LAST_WORDS)
    out.block("model", "\n".join(points[:first]), texts.TO_DECIDE)
    out.block("model", "\n".join(points[first:]), texts.ASSUMED)
    if reads := _reads(rows):
        out.block("data", "\n".join(reads), texts.WHAT_WAS_READ)
    else:
        out.say(texts.NOTHING_READ)
    out.block("model", proposal.goal, texts.IT_WILL_BE)
    out.block("model", "\n".join(f"{one.name} ({one.language}): {one.does}" for one in proposal.files), texts.THE_FILES.format(start=proposal.start))
    new = _new(rows, proposal)
    known = ", ".join(case.test.name for case in proposal.held if case.test.name not in new)
    asked = newest(rows, "proposal") or {"own": 0, "users": 0}
    added = _names(proposal.cases[asked["own"] + asked["users"]:])
    out.say(texts.TESTS_ARE.format(system=proposal.system) + (" " + texts.HELD_ARE.format(names=", ".join(new)) if new else ""),
            *([texts.ADDED.format(names=added)] if added else []), *([texts.KNOWN_ARE.format(names=known)] if known else []), *([] if new else [texts.NOT_NEW]))
    out.block("form", "\n\n".join(tests_text([case.test], case.start) for case in proposal.cases))
    out.block("data", "\n".join(_rests(proposal, owns)), texts.SHOWN_BY)
    named = [*(f"point {n}" for n in range(1, len(points) + 1)), *(case.test.name for case in proposal.cases if case.test.name not in _brought(rows, proposal))]
    if none := [name for name in named if not any(one.source for one in proposal.rests if one.name == name)]:
        out.say(texts.NO_SOURCE_FOUND.format(names=", ".join(none)))
    if alone := _never_started(proposal, {}):
        out.say(texts.NOT_BY_ITSELF.format(names=", ".join(alone)))
    if pairs := proposal.against():
        out.say(texts.AGAINST.format(pairs=", ".join(f"{one} and {other}" for one, other in pairs)))
    out.block("model", proposal.may_touch, texts.MAY_CHANGE)
    out.say(texts.THEY_CAN.format(system=proposal.system))
    out.block("model", proposal.not_tested, texts.NOT_SHOWN)
    used, most = _used(rows), dict(proposal.limits)
    out.say(texts.LIMITS.format(calls=f"{most['calls']:,}", jobs=f"{most['jobs']:,}", used=f"{used['calls']:,}", runs=f"{used['jobs']:,}"),
            texts.WHO_SEES.format(system=proposal.system))


def _brought(rows: Sequence[Row], proposal: Proposal) -> list[str]:
    """The names of the tests of its user in the newest proposal."""
    made = newest(rows, "proposal") or {"own": 0, "users": 0}
    return [case.test.name for case in proposal.cases[made["own"]:made["own"] + made["users"]]]


def _rests(proposal: Proposal, owns: bool) -> list[str]:
    """The lines that a test or a point rests on, under their source. What the user of a task typed is shown to no other one."""
    lines: list[str] = []
    for one in proposal.rests:
        if one.source and (owns or one.source != texts.YOUR_WORDS):
            lines += [f"{one.name}, {one.source}:", *(f"  {text}" for text in one.text.split("\n"))]
        elif owns:
            lines.append(f"{one.name}: {texts.FOUND_NOWHERE.format(text=one.text)}")
        elif one.source:
            lines.append(f"{one.name}: {texts.HIDDEN_SOURCE}")
    return lines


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


def _new(rows: Sequence[Row], proposal: Proposal) -> list[str]:
    """The held-back tests of which the model knows nothing."""
    read = (newest(rows, "proposal") or {}).get("read", ())
    return [name for name in proposal.new_to_the_model("\n".join((users_words(rows), proposal.goal, *proposal.points))) if name not in read]


def _result(out: Page, rows: Sequence[Row], proposal: Proposal, told: str) -> None:
    first = [texts.ONE_SYSTEM.format(system=proposal.system), texts.NOT_LOOKED_AT, *_left_out(rows), *_wishes(rows)]
    first += [texts.PART_NOT_COMPARED.format(name=case.test.name) for case in proposal.cases if case.test.not_compared]
    first += [] if _new(rows, proposal) else [texts.NOT_NEW]
    first += [texts.NEVER_STARTED.format(name=name) for name in _never_started(proposal, files(rows, proposal))]
    out.say(texts.NOT_TESTED, "\n".join(f"- {one}" for one in first))
    out.block("model", proposal.not_tested, texts.MODEL_SAYS_NOT_TESTED)
    good = verdict(rows, proposal)
    ended = next(row.at for row in reversed(rows) if row.kind == "verdict" and row.body == good)
    out.say(texts.TESTED.format(n=len(proposal.cases), system=proposal.system, at=when(ended), sum=tree(proposal, files(rows, proposal))[:12]))
    out.block("form", "\n".join(_outcomes(rows, proposal)))
    out.block("model", proposal.may_touch, texts.CHANGES)
    out.say(texts.TO_USE.format(start=proposal.start, others=texts.OTHERS if len(proposal.files) > 1 else ""),
            *(f"{name}: {words}" for name, words in (newest(rows, "proposal") or {}).get("use", {}).items()))
    _files(out, rows, proposal)
    out.block("model", "\n".join((proposal.goal, *proposal.points)), texts.RESTS_ON)
    out.block("data", "\n".join(_reads(rows)))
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
    """The tests that a yes left out, and which of them had failed before it."""
    at = max(n for n, row in enumerate(rows) if row.kind == "yes")
    before = newest(rows[:at], "verdict") or {"results": ()}
    failed = {one["test"] for one in before["results"] if one["passed"] is False}
    left = rows[at].body["without"]
    parts = ((texts.LEFT_AT_YES, [name for name in left if name not in failed]), (texts.FAILED_AND_LEFT, [name for name in left if name in failed]))
    return [text.format(names=", ".join(names)) for text, names in parts if names]


def _wishes(rows: Sequence[Row]) -> list[str]:
    """What the user asked for after the yes, so that no agreed test looks at it. The first message after a yes is the yes itself."""
    wishes = [body["content"].strip() for body in of(since(list(rows), "yes"), "question")[1:]]
    wishes = [f'"{_short(one, WISH_CHARS)}"' for one in wishes if one.casefold() != texts.GOES_ON]
    changed = of(since(list(rows), "question"), "file")
    return [texts.WISHED.format(wishes=", ".join(wishes)) + ("" if changed else texts.NO_FILE_CHANGED)] if wishes else []


def _short(text: str, most: int) -> str:
    first = text.strip().split("\n")[0]
    return first if first == text.strip() and len(first) <= most else first[: most - 3].rstrip() + "..."


def _so_far(out: Page, rows: Sequence[Row], proposal: Proposal | None, why: str, told: str) -> None:
    out.block("model", "\n".join(filter(None, (why, told))), texts.LAST_WORDS)
    if proposal is None or not files(rows, proposal):
        return
    found = verdict(rows, proposal)
    if agreed(rows):
        out.block("form", "\n".join(_outcomes(rows, proposal)), texts.TESTS_NOW)
        failed = held_failures(found)
        out.block("form", "\n\n".join(tests_text([case.test], case.start) for case in proposal.held if case.test.name in failed), texts.WHO_IS_WRONG)
    out.say(texts.FILES_NOW + ("" if passed(found) else texts.NOT_PASSED))
    _files(out, rows, proposal)
    at = next((n for n in range(len(rows) - 1, 0, -1) if rows[n].kind == "verdict" and passed(rows[n].body)), 0)
    if at and not passed(found) and (then := agreed(rows[: at + 1])):
        out.say(texts.FILES_THAT_PASSED.format(at=when(rows[at].at)))
        _files(out, rows[: at + 1], then)


def _files(out: Page, rows: Sequence[Row], proposal: Proposal) -> None:
    stored = files(rows, proposal)
    for one in proposal.files:
        out.say(texts.FILE.format(name=one.name, language=one.language) + ("" if one.name in stored else f" {texts.NOT_THERE}"))
        out.block("model", one.does)
        out.block(one.language, stored.get(one.name, ""))


def _outcomes(rows: Sequence[Row], proposal: Proposal) -> list[str]:
    """Each agreed test, and what the last check of exactly these files says of it. The user sees also why a held-back one failed."""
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
