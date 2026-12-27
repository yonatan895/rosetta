# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""An order about a task, which is a goal that Rosetta works on, read from the newest message (docs/agent.md#goals, ADR-0029).

Code reads it, as it reads an order for a job, and hands it to the worker of the goals, which checks it again and answers from what it
wrote down. No model has a tool that gives one. Every order can be sent twice and does nothing twice.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Final, Literal

import httpx2

from rosetta.agent import job_orders, my_tasks, program_orders
from rosetta.agent.live_state import ZOS_OBSERVATION_MARKER
from rosetta.agent.prompt_frames import neutralize_observation_lines
from rosetta.coding_loop import proposal
from rosetta.coding_loop.agreement import CODE_CHARS as PROGRAM_CHARS
from rosetta.config import Settings
from rosetta.goals.agreement import CODE_CHARS
from rosetta.goals.texts import GOES_ON, LISTED, STATES, TEXT_CHARS_MAX
from rosetta.ports import ChatMessage
from rosetta.zos_names import AS, ZOS_ACCOUNT, ZOS_SYSTEM, bare

Action = Literal["new", "agree", "answer", "result", "stop", "delete", "mine", "list"]

ANSWER_S: Final = 20.0  # the worker answers from its rows
_CODE: Final = rf"(?P<code>[0-9A-F]{{{CODE_CHARS}}})"
_ON: Final = rf"(?: ON {ZOS_SYSTEM})?"
_TASK: Final = r"(?:MY |THE |THIS |THAT )?TASK"
_STOP: Final = "(?:STOP|CANCEL|KILL|ABORT|END|HALT|ת?עצור|ת?עצרי|הפסק|הפסיקי|תפסיקי?|ת?בטלי?)"
_FORMS: Final[Mapping[Action, str]] = {
    "result": rf"(?:RESULTS?|STATUS) (?:OF|FOR) {_TASK} {_CODE}{_ON}",
    # Words behind the code change nothing: who stops something is in a hurry, and "go on" takes it up again.
    "stop": rf"{_STOP} (?:(?:{_TASK}|(?:את )?ה?משימה) )?{_CODE}(?:\W.*)?",
    "delete": rf"(?:DELETE|REMOVE) {_TASK} {_CODE}{_ON}",
    "list": rf"(?:LIST |STATUS (?:OF|FOR) )?(?:ALL )?(?:THE )?TASKS ON (?P<system>{ZOS_SYSTEM})",
}
_ORDERS: Final = tuple((action, re.compile(form)) for action, form in _FORMS.items())
_LOOKS: Final = ("result", "list")  # these change nothing, so a question may ask for them
# How each is written alone; a yes keeps its own words, which can name tests to leave out.
_ALONE: Final[Mapping[Action, str]] = {"agree": "agree {code}", "result": "result of task {code}", "stop": "stop task {code}", "delete": "delete task {code}"}
# These hold words of the user, so they are read as they were typed.
_LEAD: Final = r"[\s#*_`\"']*(?:please )?"
_AGREE_BEGINS: Final = re.compile(rf"{_LEAD}(?:i )?agreed?(?: to)?(?: task)? {_CODE}(?!\w)", re.IGNORECASE)
_AGREE: Final = re.compile(rf"{_AGREE_BEGINS.pattern}(?: without (?P<text>.+?))?[\s.!?`*]*", re.IGNORECASE)
_NEW: Final = re.compile(rf"{_LEAD}(?:(?:start|create) )?(?:a )?(?:new +task|משימה חדשה)(?:(?: +(?:on|in|for|על) +| +(?:על ה|[בל])(?:מערכת +| *[-־] *| +)?)"
                          rf"(?P<system>{ZOS_SYSTEM}))?(?![\w#$@])"
                          r"(?P<rest>.*)", re.IGNORECASE)
_ANSWER: Final = re.compile(rf"{_LEAD}answer (?:to )?{_TASK} {_CODE}(?![\w#$@])(?: on {ZOS_SYSTEM}(?=:))?(?P<rest>.*)", re.IGNORECASE)
_AROUND: Final = " .:,-`*\"'"
# The head of a page of a task and the lines with orders at its end; and a program of the older loop that waits for a yes, or is at work.
_OF_TASK, _OF_PROGRAM = (rf"[0-9a-f]{{{chars}}}" for chars in (CODE_CHARS, PROGRAM_CHARS))
_HEAD: Final = re.compile(rf"\*\*Task (?P<code>{_OF_TASK}) on \S+(?:{AS}\S+)?: (?P<state>{'|'.join(map(re.escape, STATES.values()))})\b.*")
_OFFER: Final = re.compile(rf"- .*`(?:agree|(?:answer|result of|stop) task) {_OF_TASK}\b.*")
_PROGRAM: Final = re.compile(rf"`(?P<line>(?P<order>agree|stop program) (?P<code>{_OF_PROGRAM}) on (?P<system>{ZOS_ACCOUNT}))`")
_WAITS: Final = tuple(STATES[one] for one in ("asks", "proposes", "paused", "not_finished"))
_AT_WORK: Final = (STATES["works"], STATES["waits"])
_NAMES_ONE: Final = re.compile(rf"(?<!\w)(?:{_OF_TASK}|{_OF_PROGRAM})(?!\w)")
SHORT_CHARS: Final = 100
# What a stop can name, or say of when.
_WHAT: Final = (
    rf"(?:IT|THIS|THAT|THEM|ALL|EVERYTHING|(?:RIGHT )?NOW|AT ONCE|IMMEDIATELY|PLEASE|{_TASK}|(?:THE |THIS |MY )?(?:GOAL|JOBS?|RUNS?|PROGRAMS?)"
    r"|עכשיו|מיד|בבקשה|(?:את )?(?:זה|הכול|הכל|ה?משימה|התוכנית))")
# A stop in words alone. Other words behind it can belong to a question for the manuals, as in "cancel a job in JES3".
_BARE_STOP: Final = re.compile(rf"{_STOP}(?: {_WHAT})*")
_BEGINS_STOP: Final = re.compile(rf"{_STOP}(?!\w).*")
_GOES_ON: Final = re.compile(rf"{GOES_ON.upper()}|CONTINUE|RESUME|CARRY ON|המשך|המשיכי|ת?משיך|ת?משיכי")
# "Cancel: what does it do?" asks what the word means. A question why, one to Rosetta, or one about what goes on now is about the task. And
# where the question holds an order again, at the start of a clause or with what it names, the message orders too.
_ASKS_OF_IT: Final = re.compile(rf"(?:{_STOP}|{_GOES_ON.pattern})\s*:\s*(?P<rest>(?:WHAT|WHICH|WHO|WHEN|WHERE|HOW|מה|מי|מתי|איפה|היכן|איך|כיצד|האם)\b[^?]*)")
_OF_THE_TASK: Final = re.compile(
    rf"(?<!\w)(?:YOU|YOUR|STILL|NOW|PLEASE|אתה|אתם|עדיין|עכשיו|בבקשה|{_STOP} {_WHAT})(?!\w)|[^\w\s](?:\s|AND |THEN |SO )*(?:{_STOP}|{_GOES_ON.pattern})(?!\w)")
_HEBREW: Final = re.compile("[\N{HEBREW LETTER ALEF}-\N{HEBREW LETTER TAV}]")
_ITEM: Final = re.compile(r"\s*(?:(?:[-*>]|\d+\.)\s+)?")

# proposed 2026-12-26, as every text below
NO_GOAL: Final = (
    "Nothing was started. Write under the line `new task on {system}` what you want to have in the end: what the programs get, what they "
    "give, and what they do with input that is empty or wrong. If you know tests already, add them in this form. Otherwise a model proposes "
    "some, and you see all of it before anything runs."
)
NOT_ALONE: Final = (
    "This looks like an order about a task, but the message holds more than that, so nothing was done. Write the order alone, for "
    "example: `{example}`"
)
MEANT: Final = (
    "Nothing was done. Write one of these lines, alone in a message. A question about something else ends with a question mark.\n\n{shown}"
)
A_PROGRAM: Final = {"agree": "**The program that was proposed for {system}:**", "stop program": "**The program at work on {system}:**"}
LEFT: Final = "**Not done, because one message gives one order:** `{order}`. Send this alone."
TESTS_LEFT: Final = (
    "**The tests in your message were not taken.** To give them to the task, write `answer task {code}:`, under it a line `tests:`, and "
    "under that the tests."
)
NO_ANSWER: Final = "The service that works on tasks gave no answer, so this may have been done or not. Look first: `{look}`"
TOO_LONG: Final = "Nothing was done: this has {n:,} characters. A goal with its tests, or an answer, may have {most:,}."
TASKS_ON: Final = f"**The tasks on {{system}}**, of everybody, the newest first, at most {LISTED}:"
NONE_ON: Final = "No task on {system} is kept that you may see."
SHOWN_CHANGED: Final = (
    "**Not shown as they are:** lines {lines}, counted from 1. They look like the marks that Rosetta sets around what it reads from a system. "
    "Have them written in another way before you copy this."
)
_HEADS: Final = ("When (UTC)", "What", "What was asked for", "State", "To see it, write")
_FORM: Final = program_orders.FORM


@dataclass(frozen=True)
class Order:
    """What the worker gets. `code` names a proposal to agree to, else a task; `text` is a goal, an answer, or tests to leave out."""

    action: Action
    owner: str
    groups: tuple[str, ...]
    system: str = ""
    code: str = ""
    text: str = ""
    left: str = field(default="", compare=False)  # what the answer says of the rest of the message, which is not done


@dataclass
class _Shown:
    """A task as the newest answer that shows it tells its user; or a program of the older loop."""

    state: str
    lines: list[str]  # its head, the first line of its goal, and the lines with orders
    codes: set[str]  # also those of its older proposals
    task: str = ""


def order(message: str, before: Sequence[ChatMessage], systems: Sequence[str], owner: str, groups: Collection[str]) -> Order | str | None:
    """What the newest message orders for the user with the tag `owner` ("" where no pipe stated one), who may have programs written on
    `systems`; what to answer where it lacks something; None when it is a question like any other."""
    def give(action: Action, system: str = "", code: str = "", text: str = "") -> Order | str:
        # The owner of a task may stop and delete it whatever groups they have now, so the worker judges an order with a code.
        if not owner or not systems and not code:
            return program_orders.NOT_OPEN
        if len(text) > TEXT_CHARS_MAX:
            return TOO_LONG.format(n=len(text), most=TEXT_CHARS_MAX)
        return Order(action, owner, tuple(sorted(groups)), system, code.lower(), text)

    lines = message.replace("\r\n", "\n").split("\n")
    said = job_orders.said(lines)
    if not said:
        return None
    first = lines.index(next(line for line in lines if job_orders.said([line])))
    below = "\n".join(lines[first + 1:]).strip("\n")
    if found := job_orders.taking(_NEW, systems).fullmatch(said[0]):
        rest = found["rest"].strip(_AROUND)
        system, which = job_orders.place((found["system"] or "").upper(), systems)
        # More on that line begins another sentence, unless a colon stands before it.
        whole = not rest or found["rest"].startswith(":")
        if which and (whole or "?" not in program_orders.one_mark(message)):
            return which
        if whole:
            if not systems:
                return give("new") if system else None
            if system not in systems:
                return (program_orders.NOT_THERE if system else program_orders.WHICH).format(
                    system=system, systems=", ".join(systems), example=f"new task on {systems[0]}")
            if text := f"{rest}\n{below}".strip():
                return give("new", system, text=text)
        if system in systems and "?" not in program_orders.one_mark(message):
            return "\n\n".join([NO_GOAL.format(system=system), _FORM])
    question = program_orders.asks(message, lambda line: _is_order(line, systems))
    if (found := job_orders.taking(_ANSWER, systems).fullmatch(said[0])) and not program_orders.one_mark(found["rest"]).lstrip().startswith("?"):
        text, code = f"{found['rest'].lstrip(' :,-')}\n{below}".strip(), found["code"].lower()
        if question and _GOES_ON.fullmatch(program_orders.opening(text.partition("\n")[0], question)):
            return "\n\n".join([NOT_ALONE.format(example=f"answer task {code}: {GOES_ON}"), *_tests_left(message, code)])
        return give("answer", code=found["code"], text=text)
    said = [program_orders.one_mark(line) for line in said]
    orders = [one for line in said if (one := _read_line(line, systems)) is not None]
    if orders and (orders[0][0] in _LOOKS or not question) and (len(said) == 1 or orders[0][0] == "stop" and _read_line(said[0], systems)):
        action, named = orders[0]
        system, which = job_orders.place(named.get("system") or "", systems)
        if action == "list" and system not in systems:
            return which or None  # a person may also ask so for the started tasks of a system
        given = give(action, system, named.get("code") or "", named.get("text") or "")
        others = [code for code in _NAMES_ONE.findall(message.lower()) if code != (named.get("code") or "").lower()] if action == "stop" else []
        left = [LEFT.format(order=f"stop {'task' if len(others[0]) == CODE_CHARS else 'program'} {others[0]}")] if others else []
        return replace(given, left="\n\n".join([*left, *_tests_left(message, given.code)])) if isinstance(given, Order) else given
    for line in said:
        if (one := _read_line(line, systems, question)) and (code := (one[1].get("code") or "").lower()):
            alone = line.partition("?")[0].strip(_AROUND) if one[1].get("text") else _ALONE[one[0]].format(code=code)
            of_task = next((shown.task for shown in _shown(before) if code in shown.codes), "" if one[0] == "agree" else code)
            return "\n\n".join([NOT_ALONE.format(example=alone), *_tests_left(message, of_task)])
    if len(said) == 1 and proposal.YES.fullmatch(said[0]):  # else only the program in the answer right above would be told
        above, waits = _shown(before[-1:]), [one for one in _shown(before) if one.state in _WAITS]
        if len(waits) > 1 and not (above and above[0].task and above[0].state == STATES["asks"]):
            return _lines_of(waits)
    return None


def meant(message: str, before: Sequence[ChatMessage], owner: str, groups: Collection[str]) -> Order | str | None:
    """What a message that is no order means under the pages of this chat; the model that answers from the manuals knows of no task, so it could
    say anything to it. Right under a question of a task all but a question is the answer, and a stop in words alone stops a task whose page
    says that it works. Nothing else is an order without its code: a message that names one of this chat, a yes, a short line that is no
    question under a page that waits, tests, and "go on" after a stop get the lines that are."""
    said, codes = job_orders.said(message.split("\n")), set(_NAMES_ONE.findall(message.lower()))
    shown = _shown(before)
    if not said or not shown:
        return None
    # A held-back test may stand in a message that brings tests, whatever signs it holds, so no model reads it.
    brings, asked = proposal.holds_tests(message), program_orders.asks(message, _is_order)
    word = _ASKS_OF_IT.fullmatch(job_orders.plain(program_orders.one_mark(said[0]))) if asked and len(said) == 1 else None
    of_the_word = word is not None and not _OF_THE_TASK.search(word["rest"])
    first = "" if of_the_word else program_orders.opening(said[0], asked)
    alone = len(said) == 1 and not asked and len(said[0]) <= SHORT_CHARS
    stops = _BARE_STOP.fullmatch(first) is not None
    newest, above = shown[0], _shown(before[-1:])  # of the whole chat, and of the answer right above
    if len(above) == 1 and above[0].task and above[0].state == STATES["asks"] and not asked and not stops:
        text = message.strip()
        return TOO_LONG.format(n=len(text), most=TEXT_CHARS_MAX) if len(text) > TEXT_CHARS_MAX else Order(
            "answer", owner, tuple(sorted(groups)), code=above[0].task, text=text)
    if stops and not asked and newest.task and newest.state in _AT_WORK:
        return Order("stop", owner, tuple(sorted(groups)), code=newest.task, left="".join(_tests_left(message, newest.task)))
    if not any(one.task for one in shown):
        return None
    waits, at_work = ([one for one in shown if one.state in states] for states in (_WAITS, _AT_WORK))
    found = [one for one in shown if one.codes & codes]
    if not found and (stops or alone and newest.state in _AT_WORK and _BEGINS_STOP.match(first)):
        found = at_work + waits
    if not found and (alone and any(one.state in _WAITS for one in above) or len(said) == 1 and proposal.YES.fullmatch(said[0])):
        found = waits
    if not found and _GOES_ON.fullmatch(first):
        found = above or [one for one in shown[:1] if len(said) == 1 and one.state == STATES["stopped"]]
    if not found and brings:
        found = waits or [one for one in shown if one.task][:1]
    return "\n\n".join([_lines_of(found), *_tests_left(message, found[0].task if len(found) == 1 else "")]) if found else None


def _tests_left(message: str, code: str) -> list[str]:
    """What is said where a message brings tests that are not taken, for the task with this code, "" where it is not known."""
    return [TESTS_LEFT.format(code=code or "CODE")] if proposal.holds_tests(message) else []


def _is_order(line: str, systems: Collection[str] = ()) -> bool:
    return bool(_read_line(line, systems) or job_orders.taking(_ANSWER, systems).fullmatch(line) or _BARE_STOP.fullmatch(program_orders.opening(line)))


def _lines_of(found: Sequence[_Shown]) -> str:
    parts: list[str] = []
    for one in found:
        offers = [line for line in one.lines if line.startswith("- ")]
        parts += [*(line for line in one.lines if line not in offers), "\n".join(offers)]
    return MEANT.format(shown="\n\n".join(parts))


def _shown(before: Sequence[ChatMessage]) -> list[_Shown]:
    """The tasks of this chat as the newest answer that shows each tells of it, the newest first, and among them the program of the older loop
    that was proposed or began last. Nothing that stands in a block or in a quotation is an order."""
    found: dict[str, _Shown] = {}
    since = ""  # what the user wrote after an answer
    for one in reversed(before):
        if one.role != "assistant":
            since += f"\n{one.content.lower()}"
            continue
        at, new = None, False
        blocks = job_orders.code_blocks(one.content)
        for line in job_orders.said(blocks[1]) if blocks else ():
            if head := _HEAD.fullmatch(line):
                new = head["code"] not in found  # else a newer answer tells how it stands
                at = found.setdefault(head["code"], _Shown(head["state"], [line], {head["code"]}, head["code"]))
            elif program := _PROGRAM.search(line):
                # What its user wrote with the code since then agreed to it, stopped it, or asked and saw no longer that it works.
                state = "" if program["code"] in since else "proposes" if program["order"] == "agree" else "works"
                found.setdefault("program", _Shown(STATES.get(state, ""), [
                    A_PROGRAM[program["order"]].format(system=program["system"]), f"- `{program['line']}`"], {program["code"]}))
            elif at and _OFFER.fullmatch(line):
                at.codes.update(_NAMES_ONE.findall(line))
                at.lines += [line] if new else []
            elif at and new and len(at.lines) == 1 and line.startswith(">"):
                at.lines.append(line)  # the first line of its goal
    return list(found.values())


def _read_line(line: str, systems: Collection[str], begins: bool = False) -> tuple[Action, Mapping[str, str | None]] | None:
    """The order that a line is, or with `begins` also the one that it begins with."""
    if found := _AGREE.fullmatch(line) or (_AGREE_BEGINS.match(line) if begins else None):
        return "agree", found.groupdict()
    plain, forms = job_orders.plain(line), [(action, job_orders.taking(form, systems)) for action, form in _ORDERS]
    return next(((action, found.groupdict()) for action, form in forms if (found := form.match(plain) if begins else form.fullmatch(plain))
                 and not re.match(r"\w", plain[found.end():])), None)


async def ask(settings: Settings, order: Order) -> Mapping[str, Any] | None:
    """The worker's answer to an order, or None when there is none that can be read."""
    try:
        async with asyncio.timeout(ANSWER_S), client() as http:
            sent = {name: value for name, value in asdict(order).items() if name != "left"}
            reply = await http.post(f"{settings.goals_url.rstrip('/')}/orders", json=sent, timeout=ANSWER_S,
                                    headers={"Authorization": f"Bearer {settings.goals_token}"})
            reply.raise_for_status()
            found = reply.json()
    except (httpx2.HTTPError, TimeoutError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient()


async def mine(settings: Settings, order: Order) -> list[my_tasks.Mine] | None:
    """The user's own tasks for the list "my tasks", None when they could not be read."""
    found = await ask(settings, order)
    return _rows(found) if found is not None and "tasks" in found else None


def _rows(reply: Mapping[str, Any]) -> list[my_tasks.Mine]:
    return [my_tasks.Mine(one["at"], "task", one["system"], one["said"], f"result of task {one['code']}", one["about"]) for one in reply["tasks"]]


def _directed(text: str) -> str:
    """Hebrew lines are laid out from the right: a browser goes by the first letter, which is often one of a name."""
    return "\n".join(_ITEM.sub(r"\g<0>" + "\N{RIGHT-TO-LEFT MARK}", line, count=1) if _HEBREW.search(line) else line for line in text.split("\n"))


def answer(order: Order, reply: Mapping[str, Any] | None, at: str) -> tuple[str, list[str]]:
    """The whole answer and the orders that it offers. What a model wrote stands as a quotation and what a program or a system wrote in a
    block, and at the end the mark of a read of z/OS where the task holds something from there."""
    if reply is None or not ("parts" in reply or "tasks" in reply):
        return NO_ANSWER.format(look=f"result of task {order.code}" if order.code else "my tasks"), []
    if "tasks" in reply:
        rows = _rows(reply)
        return ("\n\n".join([TASKS_ON.format(system=order.system), my_tasks.table(rows, _HEADS)]) if rows
                else NONE_ON.format(system=order.system)), []
    parts = [order.left] if order.left else []
    for kind, lines in reply["parts"]:
        shown = [neutralize_observation_lines(_directed(line) if kind in ("say", "model") else line) for line in lines]
        parts.append("\n".join(f"> {line}".rstrip() for line in shown) if kind == "model" else program_orders.block(kind, shown))
        if kind not in ("say", "model", "data") and (other := [str(n) for n, pair in enumerate(zip(lines, shown, strict=True), 1) if pair[0] != pair[1]]):
            parts.append(SHOWN_CHANGED.format(lines=", ".join(other)))
    if reply["task"].get("live") and any(kind != "say" for kind, _ in reply["parts"]):
        parts.append(job_orders.READ_MARK.format(marker=ZOS_OBSERVATION_MARKER, system=bare(reply["task"]["system"]), what="tasks", at=at))
    return "\n\n".join(parts), list(reply["orders"])
