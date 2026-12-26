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
from rosetta.config import Settings
from rosetta.goals.texts import LISTED
from rosetta.ports import ChatMessage
from rosetta.zos_names import ZOS_SYSTEM

Action = Literal["new", "agree", "answer", "result", "stop", "delete", "mine", "list"]

ANSWER_S: Final = 20.0  # the worker answers from its rows
_CODE: Final = r"(?P<code>[0-9A-F]{8})"
_ON: Final = rf"(?: ON {ZOS_SYSTEM})?"
_TASK: Final = r"(?:MY |THE |THIS |THAT )?TASK"
_FORMS: Final[Mapping[Action, str]] = {
    "result": rf"(?:RESULTS?|STATUS) (?:OF|FOR) {_TASK} {_CODE}{_ON}",
    "stop": rf"(?:STOP|CANCEL) {_TASK} {_CODE}{_ON}",
    "delete": rf"(?:DELETE|REMOVE) {_TASK} {_CODE}{_ON}",
    "list": rf"(?:LIST |STATUS (?:OF|FOR) )?(?:ALL )?(?:THE )?TASKS ON (?P<system>{ZOS_SYSTEM})",
}
_ORDERS: Final = tuple((action, re.compile(form)) for action, form in _FORMS.items())
# These hold words of the user, so they are read as they were typed.
_LEAD: Final = r"[\s#*_`\"']*(?:please )?"
_AGREE: Final = re.compile(rf"{_LEAD}(?:i )?agreed?(?: to)?(?: task)? {_CODE}(?: without (?P<text>.+?))?[\s.!`*]*", re.IGNORECASE)
_NEW: Final = re.compile(rf"{_LEAD}new task(?: on (?P<system>{ZOS_SYSTEM}))?(?![\w#$@])(?P<rest>.*)", re.IGNORECASE)
_ANSWER: Final = re.compile(rf"{_LEAD}answer (?:to )?{_TASK} {_CODE}(?![\w#$@])(?P<rest>.*)", re.IGNORECASE)
_AROUND: Final = " .:,-`*\"'"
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
EITHER: Final = (
    "Nothing was done: that question has two answers, and a yes does not say which. Write one of the two lines under it: the test is wrong, or "
    "the programs are."
)
NO_ANSWER: Final = "The service that works on tasks gave no answer. This may have been done or not. Send it again: nothing is done twice."
TASKS_ON: Final = f"**The tasks on {{system}}**, of everybody, the newest first, at most {LISTED}:"
NONE_ON: Final = "No task on {system} is kept that you may see."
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
        return Order(action, owner, tuple(sorted(groups)), system, code.lower(), text)

    lines = message.replace("\r\n", "\n").split("\n")
    said = job_orders.said(lines)
    if not said:
        return None
    first = lines.index(next(line for line in lines if job_orders.said([line])))
    below = "\n".join(lines[first + 1:]).strip("\n")
    if found := _NEW.fullmatch(said[0]):
        system, rest = (found["system"] or "").upper(), found["rest"].strip(_AROUND)
        # More on that line begins another sentence, unless a system stands before it.
        if not rest or system in systems or system and found["rest"].startswith(":"):
            if not systems:
                return give("new") if system else None
            if problem := _which(system, systems):
                return problem
            text = f"{rest}\n{below}".strip()
            return give("new", system or systems[0], text=text) if text else "\n\n".join([NO_GOAL.format(system=system or systems[0]), _FORM])
    if found := _ANSWER.fullmatch(said[0]):
        return give("answer", code=found["code"], text=f"{found['rest'].lstrip(' :,-')}\n{below}".strip())
    orders = [one for line in said if (one := _read_line(line)) is not None]
    if len(said) == 1 and orders:
        action, named = orders[0]
        if action == "list" and named["system"] not in systems:
            return None  # a person may also ask so for the started tasks of a system
        return give(action, named.get("system") or "", named.get("code") or "", named.get("text") or "")
    if len(said) == 1 and program_orders.YES.fullmatch(job_orders.plain(said[0])):
        last = next((one.content for one in reversed(before) if one.role == "assistant"), "")
        offered = [one for one in job_orders.offered(last) if one.startswith("agree ") and " on " not in one]
        if offered:
            return program_orders.SAY_THE_CODE.format(line=offered[-1])
        return EITHER if re.search(rf"`agree {_CODE} without ", last, re.IGNORECASE) else None
    if (coded := next((line for line in said if (one := _read_line(line)) and one[1].get("code")), None)) is not None:
        return NOT_ALONE.format(example=coded.strip(_AROUND))
    return None


def _which(system: str, systems: Sequence[str]) -> str:
    """What to ask or say where the system of a new task is not certain, or ""."""
    if system:
        return "" if system in systems else program_orders.NOT_THERE.format(system=system, systems=", ".join(systems))
    return "" if len(systems) == 1 else program_orders.WHICH.format(example=f"new task on {systems[0]}", systems=", ".join(systems))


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
    block, and the mark of a read of z/OS at the end."""
    if reply is None or not ("parts" in reply or "tasks" in reply):
        return NO_ANSWER, []
    if "tasks" in reply:
        rows = _rows(reply)
        return ("\n\n".join([TASKS_ON.format(system=order.system), my_tasks.table(rows, _HEADS)]) if rows
                else NONE_ON.format(system=order.system)), []
    parts = []
    for kind, lines in reply["parts"]:
        shown = [neutralize_observation_lines(_directed(line) if kind in ("say", "model") else line) for line in lines]
        parts.append("\n".join(f"> {line}".rstrip() for line in shown) if kind == "model" else program_orders.block(kind, shown))
    if any(kind != "say" for kind, _ in reply["parts"]):
        parts.append(job_orders.READ_MARK.format(marker=ZOS_OBSERVATION_MARKER, system=reply["task"]["system"], what="tasks", at=at))
    return "\n\n".join(parts), list(reply["orders"])
