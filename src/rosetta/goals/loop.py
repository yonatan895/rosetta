"""One conversation of a model with its tools, until the model hands in and a gate outside of it agrees (ADR-0029).

What the model is sent is computed from the rows of the log, so a task that was killed goes on by calling `go` again, an answer of
the user is one more row, and every request repeats the one before it byte for byte and adds to its end. Each tool gets the id of its
call and must be right when the same call is made again after a restart.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from rosetta.goals import texts
from rosetta.goals.door import Door
from rosetta.goals.limits import Limits
from rosetta.goals.log import TURN, Log, Row, of, since
from rosetta.logs import json_log

log_ = logging.getLogger("goals")
CHARS_A_TOKEN = 2.5  # of listings and programs, which take more tokens than prose
# Until a turn is ended: replies in a row that brought nothing, answers that the very same was asked for again, and proposals.
IDLE_MOST, AGAIN_MOST, PROPOSALS_MOST = 3, 3, 3
CUT_LINE = "[... lines "  # begins the line that stands for those which a result leaves out
_IDLE = tuple(text.partition("{")[0] for text in (texts.EMPTY, texts.NOT_HANDED_IN, texts.CUT))
Message = dict[str, Any]


class Refused(Exception):
    """A call that brought nothing. The text tells the model what was wrong and what is right."""


class Stop(Exception):
    """The task cannot go on before a person has done something. `reason` is one of a closed set, the text is for its user, whose word takes it
    up again where it was: a call that this broke off is made again."""

    def __init__(self, reason: str, text: str) -> None:
        super().__init__(text)
        self.reason, self.text = reason, text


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


def messages(rows: Sequence[Row], door: Door | None = None) -> list[Message]:
    """What the model is sent, as it passed the `door`: everything since the newest start, each result behind its call, whatever its user wrote
    before it came."""
    begun = since((door or Door()).heard(rows), "start")
    said = of(begun, "question", "message")
    results = {one["tool_call_id"]: one for one in said if one["role"] == "tool"}
    sent = [*(of(begun, "start") or [[]])[0]]
    for one in said:
        if one["role"] != "tool":
            sent += [one, *(results[call["id"]] for call in one.get("tool_calls") or () if call["id"] in results)]
    return sent


def args_of(call: Message) -> dict[str, Any] | str:
    """The arguments of a call, or why they are not one JSON object. A line end that stands in a text as it is, as models write it, is taken."""
    try:
        args = json.loads(call["function"]["arguments"] or "{}", strict=False)
    except ValueError as fault:
        return str(fault)
    return args if isinstance(args, dict) else "they are something else"


def _readable(message: Message) -> Message:
    """As every server takes it: many read the arguments of all earlier calls, and one that is no JSON object would end the conversation."""
    def strict(call: Message) -> Message:
        text, args = call["function"]["arguments"], args_of(call)
        if text and min(text) >= " " and isinstance(args, dict):
            return call
        return {**call, "function": {**call["function"], "arguments": json.dumps(args if isinstance(args, dict) else {}, ensure_ascii=False)}}
    calls = [strict(call) for call in message.get("tool_calls") or ()]
    return {**message, "tool_calls": calls} if calls else message


def calls_of(sent: Sequence[Message]) -> list[Message]:
    return [call for message in sent for call in message.get("tool_calls") or ()]


def unanswered(sent: Sequence[Message]) -> list[Message]:
    done = {message["tool_call_id"] for message in sent if message["role"] == "tool"}
    return [call for call in calls_of(sent) if call["id"] not in done]


def _result(call: Message, text: str) -> tuple[str, Message]:
    return "message", {"role": "tool", "tool_call_id": call["id"], "content": text}


def question(text: str) -> tuple[str, Message]:
    """The row of what the user says next."""
    return "question", {"role": "user", "content": text}


def broken_off(rows: Sequence[Row]) -> list[tuple[str, Message]]:
    """The answers to the calls that a stop by its user left open: the model reads the user's next words before it makes them again."""
    return [_result(call, texts.NOT_MADE) for call in unanswered(messages(rows))]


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


def room(limits: Limits, step: int) -> int:
    """Characters of each result where the model made so many calls at once."""
    return min(limits.one_result, 2 * limits.one_result // step)


def fit(text: str, most: int) -> str:
    """The beginning and the end of a text that is too long, with the numbers of the lines that are left out."""
    if len(text) <= most:
        return text
    head, tail = text[: most * 2 // 3].rpartition("\n")[0], text[-(most // 3):].partition("\n")[2]
    first, last = head.count("\n") + 2, text.count("\n") + 1 - tail.count("\n")
    return f"{head}\n{CUT_LINE}{first} to {last - 1} are not shown; ask for them by number or by a text they hold ...]\n{tail}"


def _idle(turn: Sequence[Message]) -> int:
    """How many replies in a row, since the last call, held neither a call nor finished files, or were cut."""
    calls = [at for at, one in enumerate(turn) if one["role"] == "tool"]
    return sum(str(one.get("content")).startswith(_IDLE) for one in turn[calls[-1] + 1 if calls else 0:])


def _circles(rows: Sequence[Row]) -> bool:
    """Whether the model asks for the very same again and again while nothing changes, or proposes again and again before its user can read it."""
    told = [str(one.get("content")) for one in of(since(list(rows), *TURN, "file", "proposal"), "message")]
    again = Counter(text for text in told if text.startswith(texts.SAME))
    return max(again.values(), default=0) >= AGAIN_MOST or sum(bool(one["call"]) for one in of(since(list(rows), "question"), "proposal")) >= PROPOSALS_MOST


async def go(log: Log, task: str, model: Model, tools: Mapping[str, Tool], limits: Limits, gate: Gate, state: Callable[[], str]) -> None:
    """Work until the model writes to the user and `gate(may it still call)` finds nothing missing, or it does nothing more; then the turn ends
    with the row `end`. `state()` is what a new conversation begins with. A call that `Stop` breaks off stays open, and is made again when the
    task goes on."""
    specs, door = [tool.spec for tool in tools.values()], Door()

    async def asked(rows: Sequence[Row], may_call: bool) -> Reply:
        """The only way to the model. It takes rows, so that no text goes around the door."""
        return await model([_readable(one) for one in messages(rows, door)], specs, may_call)

    async def made(call: Message, before: int) -> str:
        """What a call brought. `before` it the goal made so many."""
        name, args = call["function"]["name"], args_of(call)
        if before >= limits.calls:
            raise Refused("Not made: the calls of this goal are used up.")
        if name not in tools:
            raise Refused(f'There is no tool "{name}". The tools are: {", ".join(tools)}.')
        if isinstance(args, str):
            raise Refused(f"The arguments were not one JSON object: {args}. {name} takes {json.dumps(tools[name].parameters.get('properties', {}))}")
        return await tools[name].run(args, call["id"])

    while True:
        rows = log.rows(task)
        sent, every = messages(rows, door), calls_of(of(rows, "message"))
        if todo := unanswered(sent):  # one after another, each written down before the next
            call = todo[0]
            try:
                step = next(len(one["tool_calls"]) for one in sent if call in (one.get("tool_calls") or ()))
                text = fit(await made(call, every.index(call)), room(limits, step))
            except Refused as no:
                text = str(no)
            except Stop, sqlite3.Error:  # the task waits, or the process ends because the log cannot be written: nothing is said of this call
                raise
            except Exception as fault:
                log_.error(json_log("goals", "call_failed", task=task, tool=call["function"]["name"]), exc_info=fault)
                text = texts.OUR_FAULT
            log.add(task, _result(call, text))
            continue
        why = ("its calls are used up" if len(every) >= limits.calls
               else "its tokens are used up" if tokens_of(rows) >= limits.tokens
               else "you ask for the same again and again" if _circles(rows)
               else "")
        last, turn = sent[-1] if sent else {"role": "none"}, of(since(rows, "question"), "message")
        if last["role"] == "assistant":
            missing = await gate(not why) if last.get("content") else texts.EMPTY
            if missing is None or missing.startswith(_IDLE) and _idle(turn) + 1 >= IDLE_MOST:
                log.add(task, ("end", {"why": "idle" if missing else "circles" if _circles(rows) else ""}))
                return
            log.add(task, ("message", {"role": "user", "content": missing}))
            continue
        if why and texts.LAST.format(why=why) not in [one.get("content") for one in turn]:
            log.add(task, ("message", {"role": "user", "content": texts.LAST.format(why=why)}))
            continue
        if not why and size(rows) > limits.conversation and any(one["role"] == "assistant" for one in sent):
            note = await asked([*rows, Row("message", {"role": "user", "content": texts.HANDOVER}, 0.0)], False)
            log.add(task, note.used, ("start", [*(one for one in sent if one["role"] == "system"), {
                "role": "user", "content": texts.GO_ON.format(state=state(), note=note.message.get("content") or "(nothing)")}]))
            continue
        reply = await asked(rows, not why)
        message = {"role": "assistant", **reply.message}
        if why or reply.cut:
            message.pop("tool_calls", None)
        if reply.cut and not why:
            message["content"] = message.get("content") or "(cut)"
            ends = [("end", {"why": "cut"})] if _idle(turn) + 1 >= IDLE_MOST else []
            log.add(task, reply.used, ("message", message), ("message", {"role": "user", "content": texts.CUT}), *ends)
            if ends:
                return
            continue
        if message.get("tool_calls"):
            message["tool_calls"] = [{**call, "id": f"c{len(every) + k}"} for k, call in enumerate(message["tool_calls"])]
        log.add(task, reply.used, ("message", message))
