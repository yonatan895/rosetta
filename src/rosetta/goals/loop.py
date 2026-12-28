"""One conversation of a model with its tools, until the model hands in and a gate outside of it agrees (ADR-0029).

What the model is sent is computed from the rows of the log, so a task that was killed goes on by calling `go` again, an answer of
the user is one more row, and every request repeats the one before it byte for byte and adds to its end. A word of the user may come at any
time, also while a reply is written: the model reads it before its next step. Each tool gets the id of its call and must be right when
the same call is made again after a restart.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from rosetta.goals import texts
from rosetta.goals.door import Door
from rosetta.goals.limits import CHARS_A_TOKEN, NEWEST_TOKENS, WORDS_TOKENS, Limits
from rosetta.goals.log import TURN, Log, Row, of, since
from rosetta.logs import json_log

log_ = logging.getLogger("goals")
# Until a turn is ended: replies in a row that brought nothing, and answers that the very same was asked for again.
IDLE_MOST, AGAIN_MOST = 3, 3
CUT_LINE = "[... lines "  # begins the line that stands for those which a result leaves out
_REMINDS = texts.FROM_HERE.partition("{")[0]
CUTS = {"length": texts.CUT, "repetition": texts.REPEATED}  # why a server ends a reply before its end, as it names it, and what the model is told
_IDLE = tuple(text.partition("{")[0] for text in (texts.EMPTY, texts.NOT_HANDED_IN, *CUTS.values()))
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
    cut: str = ""  # one of `CUTS`, when the server ended it before its end
    prompt_tokens: int = 0
    cached_tokens: int | None = None  # of the prompt; None where the server does not say it, which is not 0
    answer_tokens: int = 0

    @property
    def used(self) -> tuple[str, dict[str, int]]:
        named = {} if self.cached_tokens is None else {"from_cache": self.cached_tokens}
        return "used", {"in": self.prompt_tokens, "out": self.answer_tokens, **named}


# The messages, the tools, whether it may call one, and the most tokens of the answer where that is fewer than always, else 0.
Model = Callable[[Sequence[Message], Sequence[Message], bool, int], Awaitable[Reply]]
Begins = Callable[[str, int], tuple[str, str]]  # from the summary and the characters there are: what stands before the newest steps, and behind them
Gate = Callable[[bool], Awaitable[str | None]]  # what is missing, or None


def messages(rows: Sequence[Row], door: Door | None = None) -> list[Message]:
    """What the model is sent, as it passed the `door`: everything since the newest start, each result behind its call, and each word of its user
    behind the reply that was written without it."""
    rows = (door or Door()).heard(rows)
    begun = since(rows, "start")
    asked, heard = len(of(rows[:len(rows) - len(begun)], "question")), None
    placed: list[tuple[int, Message]] = []  # with the number of each word of the user, 0 for all else
    for kind, body, _ in begun:
        if kind == "used":
            heard = body.get("heard", heard)
        elif kind == "question":
            asked += 1
            placed.append((asked, body))
        elif kind == "message":
            later: list[tuple[int, Message]] = []
            while body["role"] == "assistant" and heard is not None and placed and placed[-1][0] > heard:
                later.insert(0, placed.pop())
            placed += [(0, body), *later]
    said = [body for _, body in placed]
    results = {one["tool_call_id"]: one for one in said if one["role"] == "tool"}
    sent = [*(of(begun, "start") or [[]])[0]]
    for one in said:
        if one["role"] != "tool":
            sent += [one, *(results[call["id"]] for call in one.get("tool_calls") or () if call["id"] in results)]
    return sent


def unheard(rows: Sequence[Row]) -> list[Message]:
    """What its user wrote since the last request, which the model has to read before anything else is done."""
    heard = next((one["heard"] for one in reversed(of(rows, "used")) if "heard" in one), None)
    return [] if heard is None else of(rows, "question")[heard:]


def taken_up(rows: Sequence[Row]) -> list[Row]:
    """The rows without what `unheard` gives: as the last reply knew them, and what came of it."""
    new = unheard(rows)
    return [row for row in rows if not any(row.body is one for one in new)]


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


def _user(text: str) -> Message:
    return {"role": "user", "content": text}


def question(text: str) -> tuple[str, Message]:
    """The row of what the user says next."""
    return "question", {"role": "user", "content": text}


def broken_off(rows: Sequence[Row]) -> list[tuple[str, Message]]:
    """The answers to the calls that a stop by its user left open: the model reads the user's next words before it makes them again."""
    return [_result(call, texts.NOT_MADE) for call in unanswered(messages(rows))]


def cached_of(rows: Sequence[Row]) -> int:
    """What the server took from its cache, over all model calls of the goal: never more than was sent, and nothing where it did not say it. A row
    of an earlier release says it nowhere, because there "not said" and 0 were the same."""
    return sum(min(one.get("from_cache", 0), one["in"]) for one in of(rows, "used"))


def tokens_of(rows: Sequence[Row]) -> int:
    """Sent and answered, over all model calls of the goal; what came from the cache counts a tenth."""
    whole: int = sum(one["in"] + one["out"] for one in of(rows, "used"))
    return whole - cached_of(rows) * 9 // 10


def estimated(said: object) -> float:
    """About how many tokens it takes."""
    return len(json.dumps(said, ensure_ascii=False)) / CHARS_A_TOKEN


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
            found = (0 if kind == "start" else found) + estimated(body)
    return found


def room(limits: Limits, step: int) -> int:
    """Characters of each result where the model made so many calls at once."""
    return min(limits.one_result, 2 * limits.one_result // step)


def fit(text: str, most: int) -> str:
    """The beginning and the end of a text that is too long, with the numbers of the lines that are left out."""
    if len(text) <= most:
        return text
    head, tail = text[: most * 2 // 3].rpartition("\n")[0], text[len(text) - most // 3:].partition("\n")[2]
    first, last = head.count("\n") + 2, text.count("\n") + 1 - tail.count("\n")
    return f"{head}\n{CUT_LINE}{first} to {last - 1} are not shown; ask for them by number or by a text they hold ...]\n{tail}"


def _answered(turn: Sequence[Message]) -> list[str]:
    """What code told the model since its last call."""
    calls = [at for at, one in enumerate(turn) if one["role"] == "tool"]
    return [str(one.get("content")) for one in turn[calls[-1] + 1 if calls else 0:] if one["role"] == "user"]


def _idle(turn: Sequence[Message]) -> int:
    """How many replies in a row, since the last call, held neither a call nor finished files, or were cut."""
    return sum(text.startswith(_IDLE) for text in _answered(turn))


def _end_of_idle(turn: Sequence[Message], newest: str) -> dict[str, Any]:
    """Why a turn ends with a reply to which `newest` is the answer, the last of `IDLE_MOST` that brought nothing. That the server cut the
    model's repetitions is named whenever it did, or the user would read that the model had nothing more to do."""
    told = [*_answered(turn), newest]
    if n := told.count(texts.REPEATED):
        return {"why": "repeated" if told[-IDLE_MOST:] == [texts.REPEATED] * IDLE_MOST else "repeated_partly", "n": n}
    return {"why": "cut" if newest == texts.CUT else "idle"}


def _circles(rows: Sequence[Row]) -> bool:
    """Whether the model asks for the very same again and again while nothing changes."""
    told = [str(one.get("content")) for one in of(since(list(rows), *TURN, "file", "proposal"), "message")]
    again = Counter(text for text in told if text.startswith(texts.SAME))
    return max(again.values(), default=0) >= AGAIN_MOST


def _reads_again(rows: Sequence[Row], reads: Collection[str]) -> bool:
    """Whether the model has only read again what it had read before, through two compactions since a word of its user: what it needs at once does not
    fit, so it would go on like that for ever."""
    turn = max((at for at, row in enumerate(rows) if row.kind in TURN), default=0)
    begun = [at for at, row in enumerate(rows) if row.kind == "start" and at > turn]
    if len(begun) < 2:
        return False
    known, again = set[tuple[str, str]](), 0
    for at, row in enumerate(rows):
        for call in calls_of([row.body]) if row.kind == "message" else ():
            asks = call["function"]["name"], json.dumps(args_of(call), sort_keys=True)
            if at > begun[-2]:
                if asks[0] not in reads or asks not in known:
                    return False
                again += 1
            known.add(asks)
    return again > 0


def newest_steps(sent: Sequence[Message], most: float) -> list[Message]:
    """The end of a conversation word for word, in at most so many tokens: from a reply on, and each reply with the results of all its calls. Where
    the newest step alone is larger, its results are cut as every long result is."""
    said = [one for one in sent if one["role"] != "user" or not str(one["content"]).startswith(_REMINDS)]
    begins = [at for at, one in enumerate(said) if one["role"] == "assistant"]
    fitting = [at for at in begins if estimated(said[at:]) <= most]
    if fitting or not begins:
        return said[fitting[0]:] if fitting else []
    step = said[begins[-1]:]
    results = sum(one["role"] == "tool" for one in step)
    for share in (1, 2, 4, 8):
        each = int(max(most, 0) * CHARS_A_TOKEN) // (share * max(1, results))
        cut = [{**one, "content": fit(one["content"], each)} if one["role"] == "tool" else one for one in step]
        if estimated(cut) <= most:
            return cut
    return []


async def go(log: Log, task: str, model: Model, tools: Mapping[str, Tool], limits: Limits, gate: Gate, begins: Begins) -> None:
    """Work until the model writes to the user and `gate(may it still call)` finds nothing missing, or it does nothing more; then the turn ends
    with the row `end`, but never over a word of its user that it has not read. A conversation that is full is compacted: `begins` says what code
    knows, and the newest steps stay as they were. A call that `Stop` breaks off stays open, and is made again when the task goes on."""
    specs, door, reads = [tool.spec for tool in tools.values()], Door(), {tool.name for tool in tools.values() if tool.source}
    most = limits.window - limits.summary - WORDS_TOKENS  # of a conversation that can still be summed up

    def used(reply: Reply, rows: Sequence[Row]) -> tuple[str, dict[str, int]]:
        return "used", {**reply.used[1], "heard": len(of(rows, "question")), "tools": int(estimated(specs))}

    async def asked(rows: Sequence[Row], may_call: bool) -> Reply:
        """The only way to the model. It takes rows, so that no text goes around the door."""
        left = max(limits.summary, int(limits.window - size(rows) - estimated(specs)) - WORDS_TOKENS)
        return await model([_readable(one) for one in messages(rows, door)], specs, may_call, left if left < limits.answer else 0)

    async def compacted(rows: Sequence[Row], sent: Sequence[Message]) -> list[tuple[str, Any]]:
        """The rows that begin a shorter conversation. One that does not fit any more, because the task went on with a smaller window, is summed up
        from how it began and its newest steps. What its user wrote since the last reply, also while it is summed up, no reply has taken up: it
        does not stand among the steps, and `begins` puts it at the end."""
        asks, summary = [*rows, Row("message", _user(texts.SUM_UP), 0.0)], None
        if unheard(rows):
            sent = messages(taken_up(rows))
        if parts := size(rows) > most:
            head = sent[: next((at for at, one in enumerate(sent) if one["role"] == "assistant"), len(sent))]
            each = int((most / 2 - estimated([one for one in head if one["role"] == "system"]) - estimated(specs)) * CHARS_A_TOKEN) // len(head)
            head = [one if one["role"] == "system" else {**one, "content": fit(one["content"], max(0, each))} for one in head]
            left = most - estimated([head, specs])
            asks = [*rows, Row("start", [*head, *newest_steps(sent, left), _user(texts.SUM_UP)], 0.0)] if left > 0 else []
        if asks:
            summary = await asked(asks, False)
        system = [one for one in sent if one["role"] == "system"]
        left = limits.compacted - estimated([system, specs])
        before, behind = begins((summary.message.get("content") if summary else "") or "", int(left * CHARS_A_TOKEN))
        stay = newest_steps(sent, min(NEWEST_TOKENS, left - estimated([before, behind])))
        said = [_user(before), *stay, _user(behind)] if stay else [_user(f"{before}\n\n{behind}")]
        return [*([summary.used] if summary else []), ("start", [*system, *said]), *([("in_parts", None)] if parts else [])]

    async def made(call: Message, before: int) -> str:
        """What a call brought. `before` it the goal made so many."""
        name, args = call["function"]["name"], args_of(call)
        if before >= limits.calls:
            raise Refused("Not made: the calls of this goal are used up.")
        if unheard(log.rows(task)):
            raise Refused(texts.HEAR_FIRST)
        if name not in tools:
            raise Refused(f'There is no tool "{name}". The tools are: {", ".join(tools)}.')
        if isinstance(args, str):
            raise Refused(f"The arguments were not one JSON object: {args}. {name} takes {json.dumps(tools[name].parameters.get('properties', {}))}")
        return await tools[name].run(args, call["id"])

    def ended(rows: Sequence[Row], end: Mapping[str, Any], *before: tuple[str, Any]) -> bool:
        """The only way to the end of a turn, with the rows that stand before it. False, and no end, where a word of its user came that `rows` do not
        hold: while the last reply was written or checked."""
        new = len(of(log.rows(task), "question")) > len(of(rows, "question"))
        log.add(task, *before, *([] if new else [("end", end)]))
        return not new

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
        held = size(rows)
        full = held > limits.conversation
        why = ("its calls are used up" if len(every) >= limits.calls
               else "its tokens are used up" if tokens_of(rows) >= limits.tokens
               else "you ask for the same again and again" if _circles(rows)
               else texts.TOO_MUCH_AT_ONCE if full and _reads_again(rows, reads)
               else "")
        last, turn = sent[-1] if sent else {"role": "none"}, of(since(rows, "question"), "message")
        if last["role"] == "assistant":
            missing = await gate(not why) if last.get("content") else texts.EMPTY
            if missing is None or missing.startswith(_IDLE) and _idle(turn) + 1 >= IDLE_MOST:
                if ended(rows, _end_of_idle(turn, missing) if missing else {
                        "why": "circles" if _circles(rows) else "together" if why == texts.TOO_MUCH_AT_ONCE else ""}):
                    return
                continue
            log.add(task, ("message", {"role": "user", "content": missing}))
            continue
        if why and texts.LAST.format(why=why) not in [one.get("content") for one in turn]:
            log.add(task, ("message", {"role": "user", "content": texts.LAST.format(why=why)}))
            continue
        if held > most and rows[-1].kind not in ("start", "in_parts") or full and not why and any(one["role"] == "assistant" for one in of(since(rows, "start"), "message")):
            log.add(task, *await compacted(rows, sent))
            continue
        reply = await asked(rows, not why)
        message = {"role": "assistant", **reply.message}
        if why or reply.cut:
            message.pop("tool_calls", None)
        if reply.cut and not why:
            message["content"] = message.get("content") or "(cut)"
            said = used(reply, rows), ("message", message), ("message", _user(CUTS[reply.cut]))
            if _idle(turn) + 1 < IDLE_MOST:
                log.add(task, *said)
            elif ended(rows, _end_of_idle(turn, CUTS[reply.cut]), *said):
                return
            continue
        if message.get("tool_calls"):
            message["tool_calls"] = [{**call, "id": f"c{len(every) + k}"} for k, call in enumerate(message["tool_calls"])]
        log.add(task, used(reply, rows), ("message", message))
