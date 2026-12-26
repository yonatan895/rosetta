"""One conversation of a model with its tools, until the model hands in and a gate outside of it agrees (ADR-0029).

What the model is sent is computed from the rows of the log, so a task that was killed goes on by calling `go` again, an answer of
the user is one more row, and every request repeats the one before it byte for byte and adds to its end. Each tool gets the id of its
call and must be right when the same call is made again after a restart.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from rosetta.goals import texts
from rosetta.goals.limits import Limits
from rosetta.goals.log import Log, Row, of, since
from rosetta.logs import json_log

log_ = logging.getLogger("goals")
CHARS_A_TOKEN = 2.5  # of listings and programs, which take more tokens than prose
Message = dict[str, Any]


class Refused(Exception):
    """A call that brought nothing. The text tells the model what was wrong and what is right."""


class Stop(Exception):
    """The task cannot go on: for good when `final`, else until its user answers. `reason` is one of a closed set, the text for the user."""

    def __init__(self, reason: str, text: str, final: bool = True) -> None:
        super().__init__(text)
        self.reason, self.text, self.final = reason, text, final


@dataclass(frozen=True, slots=True)
class Tool:
    """All that the loop knows of a tool. `run` gets the arguments and the id of the call, and gives the text for the model or raises
    `Refused`. Calls of one step to a `source` are made side by side; the task's own tools (no source) one after another, in order."""

    name: str
    about: str
    parameters: Mapping[str, Any]  # a JSON schema of the arguments
    run: Callable[[dict[str, Any], str], Awaitable[str]]
    source: str = ""

    @property
    def spec(self) -> Message:
        return {"type": "function", "function": {"name": self.name, "description": self.about, "parameters": self.parameters}}


@dataclass(frozen=True, slots=True)
class Reply:
    message: Message
    cut: bool = False  # it ended at the length limit
    prompt_tokens: int = 0
    cached_tokens: int = 0  # of the prompt, where the server says it
    answer_tokens: int = 0

    @property
    def used(self) -> tuple[str, dict[str, int]]:
        return "used", {"in": self.prompt_tokens, "cached": self.cached_tokens, "out": self.answer_tokens}


class Model(Protocol):
    async def __call__(self, messages: Sequence[Message], tools: Sequence[Message], may_call: bool) -> Reply: ...


Gate = Callable[[str, bool], Awaitable[str | None]]


def messages(rows: Sequence[Row]) -> list[Message]:
    """What the model is sent: everything since the newest start, each result behind its call, in the order of the calls."""
    rows = since(list(rows), "start")
    out: list[Message] = list(rows[0].body) if rows and rows[0].kind == "start" else []
    for message in of(rows[1:] if out else rows, "question", "message"):
        at = len(out)
        if message["role"] == "tool":
            number = int(message["tool_call_id"][1:])
            at = max(at, 1 + max((k for k, one in enumerate(out) if number in _numbers(one)), default=-1))
            while at and out[at - 1]["role"] == "tool" and int(out[at - 1]["tool_call_id"][1:]) > number:
                at -= 1
        out.insert(at, message)
    return out


def _numbers(message: Message) -> set[int]:
    return {int(call["id"][1:]) for call in message.get("tool_calls") or ()}


def calls_of(sent: Sequence[Message]) -> list[Message]:
    return [call for message in sent for call in message.get("tool_calls") or ()]


def answered(sent: Sequence[Message]) -> set[str]:
    return {message["tool_call_id"] for message in sent if message["role"] == "tool"}


def tokens_of(rows: Sequence[Row]) -> int:
    """Sent and answered, over all model calls of the goal."""
    return sum(one["in"] + one["out"] for one in of(rows, "used"))


def size(rows: Sequence[Row]) -> float:
    """Tokens of the conversation as it stands: the last request and its answer as the server counted them, and an estimate for what was
    added since."""
    found, used = 0.0, {"in": 0, "out": 0}
    for kind, body, _ in rows:
        if kind == "used":
            used = body
        elif kind == "message" and body["role"] == "assistant" and used["in"]:
            found = used["in"] + used["out"]
        elif kind in ("start", "question", "message"):
            found = (0 if kind == "start" else found) + len(json.dumps(body, ensure_ascii=False)) / CHARS_A_TOKEN
    return found


def fit(text: str, most: int) -> str:
    """The beginning and the end of a text that is too long, with the numbers of the lines that are left out."""
    if len(text) <= most:
        return text
    head, tail = text[: most * 2 // 3].rpartition("\n")[0], text[-(most // 3):].partition("\n")[2]
    first, last = head.count("\n") + 2, text.count("\n") + 1 - tail.count("\n")
    return f"{head}\n[... lines {first} to {last - 1} are not shown; ask for them by number or by a text they hold ...]\n{tail}"


async def go(log: Log, task: str, model: Model, tools: Mapping[str, Tool], limits: Limits, gate: Gate, state: Callable[[], str]) -> None:
    """Work until the model writes to the user and `gate(its words, may it still call)` finds nothing missing; then the turn ends with
    the row `end`. `state()` is what a new conversation begins with. `Stop` ends the task."""
    specs = [tool.spec for tool in tools.values()]

    def source(call: Message) -> str:
        tool = tools.get(call["function"]["name"])
        return tool.source if tool else ""

    async def make(call: Message, earlier: Sequence[Message], most: int) -> None:
        """One call: made, or answered with what was wrong. Every call gets a result, so the conversation stays whole. `earlier` are all calls
        of the goal before this one, those of the same reply among them, which may still be on their way."""
        name, given = call["function"]["name"], call["function"]["arguments"]
        stop: Stop | None = None
        try:
            if len(earlier) >= limits.calls:
                raise Refused("Not made: the calls of this goal are used up.")
            if name not in tools:
                raise Refused(f'There is no tool "{name}". The tools are: {", ".join(tools)}.')
            tool = tools[name]
            try:
                args = json.loads(given or "{}")
            except ValueError:
                args = None
            if not isinstance(args, dict):
                raise Refused(f"The arguments were not one JSON object. {name} takes {json.dumps(tool.parameters.get('properties', {}))}")
            if tool.source and sum(source(one) == tool.source for one in earlier) >= limits.source_calls:
                raise Refused(f"Not made: one goal may ask {tool.source} {limits.source_calls} times. The other tools still work.")
            text = fit(await tool.run(args, call["id"]), most)
        except Refused as no:
            text = str(no)
        except Stop as no:
            stop, text = no, "The task ends here." if no.final else "The task waits here for its user."
        except Exception as fault:
            log_.error(json_log("goals", "call_failed", task=task, tool=name), exc_info=fault)
            text = (f"The call failed inside the program ({type(fault).__name__}), not through your arguments. Try it once more or take "
                    "another way.")
        same = sum(one["function"] == call["function"] for one in earlier)
        if same >= 2 and source(call):
            text += f"\n(You have now made this same call {same + 1} times.)"
        log.add(task, ("message", {"role": "tool", "tool_call_id": call["id"], "content": text}))
        if stop:
            raise stop

    async def make_all(todo: Sequence[Message], every: Sequence[Message]) -> None:
        most = min(limits.one_result, 2 * limits.one_result // len(todo))
        stops: list[Stop] = []

        async def in_turn(calls: Sequence[Message]) -> None:
            for call in calls:
                try:
                    await make(call, every[: every.index(call)], most)
                except Stop as stop:
                    stops.append(stop)
                    return

        await asyncio.gather(in_turn([call for call in todo if not source(call)]),
                             *(in_turn([call]) for call in todo if source(call)))
        if stops:
            raise stops[0]

    while True:
        rows = log.rows(task)
        sent, every = messages(rows), calls_of(of(rows, "message"))
        said = of(since(rows, "question"), "message")
        if todo := [call for call in calls_of(sent) if call["id"] not in answered(sent)]:
            await make_all(todo, every)
            continue
        asked_at = next((row.at for row in reversed(rows) if row.kind == "question"), log.clock())
        why = ("its calls are used up" if len(every) >= limits.calls
               else "its tokens are used up" if tokens_of(rows) >= limits.tokens
               else f"it has worked for {limits.hours:g} hours since the user's last order" if log.clock() - asked_at > limits.hours * 3600
               else "")
        last = sent[-1] if sent else {"role": "none"}
        if last["role"] == "assistant":
            if last.get("content"):
                missing = await gate(last["content"], not why)
            else:
                missing = texts.EMPTY if sum(one.get("content") == texts.EMPTY for one in said) < 2 else None
            if missing is None:
                log.add(task, ("end", None))
                return
            log.add(task, ("message", {"role": "user", "content": missing}))
            continue
        if why and not any(one.get("content") == texts.LAST.format(why=why) for one in said):
            log.add(task, ("message", {"role": "user", "content": texts.LAST.format(why=why)}))
            continue
        if not why and size(rows) > limits.conversation and any(one["role"] == "assistant" for one in sent):
            note = await model([*sent, {"role": "user", "content": texts.HANDOVER}], specs, False)
            log.add(task, note.used, ("start", [*(one for one in sent if one["role"] == "system"), {
                "role": "user", "content": texts.GO_ON.format(state=state(), note=note.message.get("content") or "(nothing)")}]))
            continue
        reply = await model(sent, specs, not why)
        message = {"role": "assistant", **reply.message}
        if why:
            message.pop("tool_calls", None)
        if reply.cut and not why:
            message.pop("tool_calls", None)
            message["content"] = message.get("content") or "(cut)"
            log.add(task, reply.used, ("message", message), ("message", {"role": "user", "content": texts.CUT}))
            continue
        if message.get("tool_calls"):
            message["tool_calls"] = [{**call, "id": f"c{len(every) + k}"} for k, call in enumerate(message["tool_calls"])]
        log.add(task, reply.used, ("message", message))
