# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""An order about a task, which is a goal that Rosetta works on, read from the newest message (docs/agent.md#goals, ADR-0029).

Code reads it, as it reads an order for a job, and hands it to the worker of the goals, which checks it again and answers from what it
wrote down. No model has a tool that gives one. Every order can be sent twice and does nothing twice.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Final, Literal

import httpx2

from rosetta.agent import job_orders, my_tasks, program_orders
from rosetta.agent.live_state import ZOS_OBSERVATION_MARKER
from rosetta.agent.prompt_frames import neutralize_observation_lines
from rosetta.coding_loop import proposal
from rosetta.config import Settings
from rosetta.goals.texts import LISTED, STATES, TEXT_CHARS_MAX
from rosetta.ports import ChatMessage
from rosetta.zos_names import ZOS_SYSTEM

Action = Literal["new", "agree", "answer", "result", "stop", "delete", "mine", "list"]

ANSWER_S: Final = 20.0  # the worker answers from its rows
_CODE: Final = r"(?P<code>[0-9A-F]{8})"
_ON: Final = rf"(?: ON {ZOS_SYSTEM})?"
_TASK: Final = r"(?:MY |THE |THIS |THAT )?TASK"
_FORMS: Final[Mapping[Action, str]] = {
    "result": rf"(?:RESULTS?|STATUS) (?:OF|FOR) {_TASK} {_CODE}{_ON}",
    # Words behind the code change nothing: who stops something is in a hurry, and "go on" takes it up again.
    "stop": rf"(?:STOP|CANCEL|KILL|ABORT|END|עצור|עצרי|הפסק|הפסיקי|בטל|בטלי) (?:(?:{_TASK}|(?:את )?ה?משימה) )?{_CODE}(?:\W[^?]*)?",
    "delete": rf"(?:DELETE|REMOVE) {_TASK} {_CODE}{_ON}",
    "list": rf"(?:LIST |STATUS (?:OF|FOR) )?(?:ALL )?(?:THE )?TASKS ON (?P<system>{ZOS_SYSTEM})",
}
_ORDERS: Final = tuple((action, re.compile(form)) for action, form in _FORMS.items())
# These hold words of the user, so they are read as they were typed.
_LEAD: Final = r"[\s#*_`\"']*(?:please )?"
_AGREE: Final = re.compile(rf"{_LEAD}(?:i )?agreed?(?: to)?(?: task)? {_CODE}(?: without (?P<text>.+?))?[\s.!`*]*", re.IGNORECASE)
_NEW: Final = re.compile(rf"{_LEAD}(?:(?:start|create) )?(?:a )?(?:new +task|משימה חדשה)(?:(?: +(?:on|in|for|על) +| +ב-?)(?P<system>{ZOS_SYSTEM}))?(?![\w#$@])"
                          r"(?P<rest>.*)", re.IGNORECASE)
_ANSWER: Final = re.compile(rf"{_LEAD}answer (?:to )?{_TASK} {_CODE}(?![\w#$@])(?: on {ZOS_SYSTEM}(?=:))?(?P<rest>.*)", re.IGNORECASE)
_AROUND: Final = " .:,-`*\"'"
# The head of a page of a task, the states in which it waits for its user, and the lines with orders at its end.
_HEAD: Final = re.compile(r"\*\*Task [0-9a-f]{8} on \S+: (?P<state>.*)")
_WAITS: Final = tuple(STATES[one] for one in ("asks", "proposes", "paused", "not_finished"))
_OFFER: Final = re.compile(r"- .*`(?:agree|(?:answer|result of|stop) task) (?P<code>[0-9a-f]{8})\b.*")
_NAMES_ONE: Final = re.compile(r"(?<!\w)[0-9a-f]{8}(?!\w)")
SHORT_CHARS: Final = 100
_HEBREW: Final = re.compile("[\N{HEBREW LETTER ALEF}-\N{HEBREW LETTER TAV}]")
_ITEM: Final = re.compile(r"\s*(?:(?:[-*]|\d+\.)\s+)?")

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
    "Nothing was done. For the task of this chat write one of these lines, alone in a message. A question about something else ends with a "
    "question mark.\n{lines}"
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
    if found := _NEW.fullmatch(said[0]):
        system, rest = (found["system"] or "").upper(), found["rest"].strip(_AROUND)
        # More on that line begins another sentence, unless a colon stands before it.
        if not rest or found["rest"].startswith(":"):
            if not systems:
                return give("new") if system else None
            if system not in systems:
                return (program_orders.NOT_THERE if system else program_orders.WHICH).format(
                    system=system, systems=", ".join(systems), example=f"new task on {systems[0]}")
            if text := f"{rest}\n{below}".strip():
                return give("new", system, text=text)
        if system in systems and "?" not in message:
            return "\n\n".join([NO_GOAL.format(system=system), _FORM])
    if found := _ANSWER.fullmatch(said[0]):
        return give("answer", code=found["code"], text=f"{found['rest'].lstrip(' :,-')}\n{below}".strip())
    orders = [one for line in said if (one := _read_line(line)) is not None]
    if orders and (len(said) == 1 or orders[0][0] == "stop" and _read_line(said[0]) and "?" not in message):
        action, named = orders[0]
        if action == "list" and named["system"] not in systems:
            return None  # a person may also ask so for the started tasks of a system
        return give(action, named.get("system") or "", named.get("code") or "", named.get("text") or "")
    if (coded := next((line for line in said if (one := _read_line(line)) and one[1].get("code")), None)) is not None:
        return NOT_ALONE.format(example=coded.strip(_AROUND))
    return None


def meant(message: str, before: Sequence[ChatMessage]) -> str | None:
    """What to say to a message that is no order and yet meant for a task of this chat: it holds a code that a page of the chat shows, it is
    a yes in words after a page that waits, or one short line that is no question right under such a page. The model that answers from the
    manuals knows of no task, so it could say anything to it."""
    said, codes = job_orders.said(message.split("\n")), set(_NAMES_ONE.findall(message.lower()))
    short = len(said) == 1 and len(said[0]) <= SHORT_CHARS and "?" not in said[0]
    answers = [one.content for one in reversed(before) if one.role == "assistant"]
    shows = next((text for text in answers if codes & {code for line in _offers(text) for code in _NAMES_ONE.findall(line)}), None)
    page = next(((at, text, found["state"]) for at, text in enumerate(answers) if (found := _HEAD.search(text))), None)
    if shows is None and page and short and page[2].startswith(_WAITS):
        under = all(text.startswith(MEANT[:40]) for text in answers[:page[0]])  # what was said here before stands between them
        shows = page[1] if under or proposal.YES.fullmatch(said[0]) else None
    return MEANT.format(lines="\n".join(_offers(shows))) if shows else None


def _offers(page: str) -> list[str]:
    """The lines with orders at the end of a page. Nothing that stands in a block or a quotation is one."""
    blocks = job_orders.code_blocks(page)
    return [line for line in (job_orders.said(blocks[1]) if blocks else ()) if _OFFER.fullmatch(line)]


def _read_line(line: str) -> tuple[Action, Mapping[str, str | None]] | None:
    if found := _AGREE.fullmatch(line):
        return "agree", found.groupdict()
    plain = job_orders.plain(line)
    return next(((action, found.groupdict()) for action, form in _ORDERS if (found := form.fullmatch(plain))), None)


async def ask(settings: Settings, order: Order) -> Mapping[str, Any] | None:
    """The worker's answer to an order, or None when there is none that can be read."""
    try:
        async with client() as http:
            reply = await http.post(f"{settings.goals_url.rstrip('/')}/orders", json=asdict(order), timeout=ANSWER_S,
                                    headers={"Authorization": f"Bearer {settings.goals_token}"})
            reply.raise_for_status()
            found = reply.json()
    except (httpx2.HTTPError, ValueError):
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
    parts = []
    for kind, lines in reply["parts"]:
        shown = [neutralize_observation_lines(_directed(line) if kind in ("say", "model") else line) for line in lines]
        parts.append("\n".join(f"> {line}".rstrip() for line in shown) if kind == "model" else program_orders.block(kind, shown))
        if kind not in ("say", "model", "data") and (other := [str(n) for n, pair in enumerate(zip(lines, shown, strict=True), 1) if pair[0] != pair[1]]):
            parts.append(SHOWN_CHANGED.format(lines=", ".join(other)))
    if reply["task"].get("live") and any(kind != "say" for kind, _ in reply["parts"]):
        parts.append(job_orders.READ_MARK.format(marker=ZOS_OBSERVATION_MARKER, system=reply["task"]["system"], what="tasks", at=at))
    return "\n\n".join(parts), list(reply["orders"])
