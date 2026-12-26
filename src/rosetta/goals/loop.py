"""One conversation of a model with its tools, until the model hands in and a gate outside of it agrees (ADR-0029).

What the model is sent is computed from the rows of the log, so a task that was killed goes on by calling `go` again, an answer of
the user is one more row, and every request repeats the one before it byte for byte and adds to its end. Each tool gets the id of its
call and must be right when the same call is made again after a restart.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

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
    `Refused`."""

    name: str
    about: str
    parameters: Mapping[str, Any]  # a JSON schema of the arguments
    run: Callable[[dict[str, Any], str], Awaitable[str]]
    source: str = ""  # of a read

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


Model = Callable[[Sequence[Message], Sequence[Message], bool], Awaitable[Reply]]  # the messages, the tools, and whether it may call one
Gate = Callable[[bool], Awaitable[str | None]]  # what is missing, or None


def messages(rows: Sequence[Row]) -> list[Message]:
    """What the model is sent: everything since the newest start."""
    begun = since(list(rows), "start")
    return [*(of(begun, "start") or [[]])[0], *of(begun, "question", "message")]


def calls_of(sent: Sequence[Message]) -> list[Message]:
    return [call for message in sent for call in message.get("tool_calls") or ()]


def unanswered(sent: Sequence[Message]) -> list[Message]:
    done = {message["tool_call_id"] for message in sent if message["role"] == "tool"}
    return [call for call in calls_of(sent) if call["id"] not in done]


def _result(call: Message, text: str) -> tuple[str, Message]:
    return "message", {"role": "tool", "tool_call_id": call["id"], "content": text}


def question(rows: Sequence[Row], text: str) -> list[tuple[str, Message]]:
    """The rows of what the user says next. A call that the end of the task left open gets its answer before it, so that the conversation
    stays whole."""
    return [*(_result(call, texts.NOT_MADE) for call in unanswered(messages(rows))), ("question", {"role": "user", "content": text})]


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
    """Work until the model writes to the user and `gate(may it still call)` finds nothing missing; then the turn ends with
    the row `end`. `state()` is what a new conversation begins with. `Stop` ends the task."""
    specs = [tool.spec for tool in tools.values()]

    async def made(call: Message, before: int) -> str:
        """What a call brought. `before` it the goal made so many."""
        name, given = call["function"]["name"], call["function"]["arguments"]
        if before >= limits.calls:
            raise Refused("Not made: the calls of this goal are used up.")
        if name not in tools:
            raise Refused(f'There is no tool "{name}". The tools are: {", ".join(tools)}.')
        try:
            args = json.loads(given or "{}")
        except ValueError:
            args = None
        if not isinstance(args, dict):
            raise Refused(f"The arguments were not one JSON object. {name} takes {json.dumps(tools[name].parameters.get('properties', {}))}")
        return await tools[name].run(args, call["id"])

    while True:
        rows = log.rows(task)
        sent, every = messages(rows), calls_of(of(rows, "message"))
        if todo := unanswered(sent):  # one after another, each written down before the next
            call, stop = todo[0], None
            try:
                step = next(len(one["tool_calls"]) for one in sent if call in (one.get("tool_calls") or ()))
                text = fit(await made(call, every.index(call)), min(limits.one_result, 2 * limits.one_result // step))
            except Refused as no:
                text = str(no)
            except Stop as no:
                stop, text = no, texts.ENDS_HERE if no.final else texts.WAITS_HERE
            except Exception as fault:
                log_.error(json_log("goals", "call_failed", task=task, tool=call["function"]["name"]), exc_info=fault)
                text = texts.OUR_FAULT
            log.add(task, _result(call, text))
            if stop:
                raise stop
            continue
        why = ("its calls are used up" if len(every) >= limits.calls
               else "its tokens are used up" if tokens_of(rows) >= limits.tokens
               else "")
        last, told = sent[-1] if sent else {"role": "none"}, [one.get("content") for one in of(since(rows, "question"), "message")]
        if last["role"] == "assistant":
            if last.get("content"):
                missing = await gate(not why)
            else:
                missing = texts.EMPTY if told.count(texts.EMPTY) < 2 else None
            log.add(task, ("message", {"role": "user", "content": missing}) if missing is not None else ("end", None))
            if missing is None:
                return
            continue
        if why and texts.LAST.format(why=why) not in told:
            log.add(task, ("message", {"role": "user", "content": texts.LAST.format(why=why)}))
            continue
        if not why and size(rows) > limits.conversation and any(one["role"] == "assistant" for one in sent):
            note = await model([*sent, {"role": "user", "content": texts.HANDOVER}], specs, False)
            log.add(task, note.used, ("start", [*(one for one in sent if one["role"] == "system"), {
                "role": "user", "content": texts.GO_ON.format(state=state(), note=note.message.get("content") or "(nothing)")}]))
            continue
        reply = await model(sent, specs, not why)
        message = {"role": "assistant", **reply.message}
        if why or reply.cut:
            message.pop("tool_calls", None)
        if reply.cut and not why:
            message["content"] = message.get("content") or "(cut)"
            log.add(task, reply.used, ("message", message), ("message", {"role": "user", "content": texts.CUT}))
            continue
        if message.get("tool_calls"):
            message["tool_calls"] = [{**call, "id": f"c{len(every) + k}"} for k, call in enumerate(message["tool_calls"])]
        log.add(task, reply.used, ("message", message))
