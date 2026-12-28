# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""A command about a task, which is a goal that Rosetta works on, read from the newest message (docs/agent.md#goals, ADR-0029).

A command is a word of ours behind a slash at the very start of a message; every other text behind a slash, such as a path, is a question
like any other. Code reads it and hands it to the worker of the goals, which finds the task that is meant, checks it again and answers from
what it wrote down. No model has a tool that gives one. Every order can be sent twice and does nothing twice.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from difflib import get_close_matches
from typing import Any, Final, Literal

import httpx2

from rosetta.agent import job_orders, my_tasks, program_orders
from rosetta.agent.live_state import ZOS_OBSERVATION_MARKER
from rosetta.agent.prompt_frames import neutralize_observation_lines
from rosetta.coding_loop import proposal
from rosetta.coding_loop.agreement import CODE_CHARS as PROGRAM_CHARS
from rosetta.config import Settings
from rosetta.goals.agreement import CODE_CHARS
from rosetta.goals.texts import (
    GOES_ON,
    LISTED,
    NOTHING_SAID,
    STATES,
    TEXT_CHARS_MAX,
)
from rosetta.ports import ChatMessage
from rosetta.zos_names import AS, ZOS_ACCOUNT, ZOS_SYSTEM, bare

Action = Literal["new", "steer", "resume", "result", "context", "stop", "delete", "mine", "list"]

ANSWER_S: Final = 20.0  # the worker answers from its rows
_CODE: Final = rf"(?P<code>[0-9A-F]{{{CODE_CHARS}}})"
_TASK: Final = r"(?:MY |THE |THIS |THAT )?TASK"
_STOP: Final = "(?:STOP|CANCEL|KILL|ABORT|END|HALT|ת?עצור|ת?עצרי|הפסק|הפסיקי|תפסיקי?|ת?בטלי?)"
# What each command is for the worker. Open WebUI has commands of its own in the same menu, "/status" among them, so none of these is one of those.
COMMANDS: Final[Mapping[str, Action | None]] = {
    "goal": "new", "steer": "steer", "progress": "result", "context": "context", "stop": "stop", "resume": "resume", "tasks": "list", "delete": "delete", "help": None}
NOT_OURS: Final = ("effort", "model")  # commands of the chat itself, which pass here untouched, whatever its last page shows
# A word behind a slash at the very start. In a path another sign stands behind the word, so it is none.
_SLASH: Final = re.compile(r"(?P<quote>`*)/(?P<name>[a-z]{2,12})(?P<mark>[!.,:;?\N{ARABIC QUESTION MARK}\N{FULLWIDTH QUESTION MARK}\N{INTERROBANG}]*)(?=\s|`|\Z)(?P<rest>.*)", re.IGNORECASE | re.DOTALL)
_PATH: Final = re.compile(r"\s*/(?![/*])")  # no line of JCL and no comment, which can be an answer
_INSIDE: Final = re.compile(r"(?<![\w/.-])/stop(?![\w/.-])", re.IGNORECASE)
_OF_ONE_TASK: Final = re.compile(rf"\s*(?:task\s+)?{_CODE}(?![\w#$@])(?P<colon>\s*:)?\s*(?P<text>.*)", re.IGNORECASE | re.DOTALL)
_ON: Final = re.compile(rf"\s*on\s+(?P<system>{ZOS_SYSTEM})(?![\w#$@])\s*:?\s*(?P<text>.*)", re.IGNORECASE | re.DOTALL)
# A stop in words that names a task. Other words behind the code change nothing: who stops something is in a hurry, and /resume takes it up again.
_STOPS_ONE: Final = re.compile(rf"{_STOP} (?:(?:{_TASK}|(?:את )?ה?משימה) )?{_CODE}(?P<more>\W.*)?")
_AROUND: Final = " \t\r\n.:;,!-`*"
# The head of a page of a task and the lines with commands at its end; and a program of the older loop that waits for a yes, or is at work.
_OF_TASK, _OF_PROGRAM = (rf"[0-9a-f]{{{chars}}}" for chars in (CODE_CHARS, PROGRAM_CHARS))
# What the release before the commands called a state that has another name now.
_FIRST_STATES: Final = {"waits for your yes": STATES["paused"], "passed all agreed tests": STATES["passed"]}
_HEAD: Final = re.compile(rf"\*\*Task (?P<code>{_OF_TASK}) on \S+(?:{AS}\S+)?: (?P<state>{'|'.join(map(re.escape, (*STATES.values(), *_FIRST_STATES)))})\b.*")
_OFFER: Final = re.compile(r"- .*`/(?:steer|progress|stop|resume|delete)\b.*")
_FIRST_OFFER: Final = re.compile(rf"- .*`(?:agree|(?:answer|result of|stop) task) {_OF_TASK}\b.*")
_WITHOUT_CODE: Final = re.compile(rf"`/(steer|progress|stop|resume|delete)\b(?! {_OF_TASK}\b)")
_PROGRAM: Final = re.compile(rf"`(?P<line>(?P<order>agree|stop program) (?P<code>{_OF_PROGRAM}) on (?P<system>{ZOS_ACCOUNT}))`")
_WAITS: Final = tuple(STATES[one] for one in ("asks", "paused", "not_finished"))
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

# The lines that the pages and the contract of that release told a user to write, as `job_orders.plain` leaves them: what each was, and what is written
# now. In a question a line with a code counts only whole, because "agree" and the others also begin a sentence; one with a system never has more
# behind it. Decided 2026-12-28 by the coordinator under the maintainer's delegation, as `FIRST` and `FIRST_TASK`.
_LABEL: Final = r"(?:- )?(?:(?:TO|IF) [^:]{1,60}: )?"  # before them on a page
_MORE: Final = rf"(?: ON {ZOS_SYSTEM})?(?P<more>\W.*)?"
_FIRST_LINES: Final = tuple((re.compile(form), was, now) for form, was, now in (
    (rf"{_LABEL}(?:I )?AGREED?(?: TO)?(?: TASK)? {_CODE} WITHOUT .+", "agree {code} without …",
     "A task starts without a yes now. To take out tests that are wrong, write `/steer without <names of tests>`."),
    (rf"{_LABEL}(?:I )?AGREED?(?: TO)?(?: TASK)? {_CODE}{_MORE}", "agree {code}", "Nobody agrees to a task any more: it starts at once."),
    (rf"{_LABEL}ANSWER (?:TO )?{_TASK} {_CODE}(?:\W.*)?", "answer task {code}: …", "To say something to a task, write `/steer {code}: <your words>`."),
    (rf"{_LABEL}(?:RESULTS?|STATUS) (?:OF|FOR) {_TASK} {_CODE}{_MORE}", "result of task {code}", "To see how a task stands, write `/progress {code}`."),
    (rf"{_LABEL}(?:DELETE|REMOVE) {_TASK} {_CODE}{_MORE}", "delete task {code}", "To delete a task, write `/delete {code}`."),
    (rf"{_LABEL}STOP TASK {_CODE}{_MORE}", "stop task {code}", "To stop a task, write `/stop {code}`."),
    (rf"(?:(?:START|CREATE) )?(?:A )?(?:NEW TASK|משימה חדשה) (?:(?:ON|IN|FOR|על) |(?:על ה|[בל])(?:מערכת ?|[-־] ?)?)(?P<system>{ZOS_SYSTEM})(?: ?:.*)?",
     "new task on {system}", "To start one, write `/goal on {system} <what you want to have>`."),
    (rf"(?:LIST |STATUS (?:OF|FOR) )?(?:ALL )?(?:THE )?TASKS ON (?P<system>{ZOS_SYSTEM})", "tasks on {system}", "To see them, write `/tasks on {system}`.")))
FIRST: Final = (
    "**Nothing was done:** `{was}` is a line of an earlier release of Rosetta. {now} A task that was started under that release can't go on in this one: "
    "give its goal again with `/goal`."
)
FIRST_TASK: Final = (
    "**Nothing was done:** task {code} was started under an earlier release of Rosetta and can't go on in this one. Give its goal again with `/goal`."
)

# accepted 2026-12-28, as every text below
HELP: Final = (
    "**Rosetta works on a task by itself until it is done.** It reads the manuals and the systems, writes programs and runs them on {systems}, and ends "
    "in a report or in tested programs. Nobody has to agree to anything first, and you can write to it at any time:\n\n"
    "- `/goal <what you want to have>`: starts a task at once{several}\n"
    "- `/steer <your words>`: says or answers something, or changes the task; the model reads it before its next step\n"
    "- `/steer without <names of tests>`: takes out tests that are wrong\n"
    "- `/progress`: how far it is, or its result\n"
    "- `/context`: how full the model's context is, what fills it, and how many tokens the task took\n"
    "- `/stop`: stops it; no further test run starts\n"
    "- `/resume`: goes on after a stop or a wait\n"
    "- `/tasks`: lists your tasks; `/tasks on {system}` those of everybody there\n"
    "- `/delete`: deletes a task that is not at work, with all that is kept of it\n\n"
    "In the chat of a task they mean that task. For another one write its code behind the command, as in `/stop 1a2b3c4d` or "
    "`/steer 1a2b3c4d: <your words>`."
)
SEVERAL_SYSTEMS: Final = "; name the system first, as in `/goal on {system} <what you want to have>`"
NO_GOAL: Final = (
    "Nothing was started. Write behind `/goal` what you want to have in the end. For a failed job, name the job and when it ran. For programs, say what "
    "they get, what they give, and what they do with input that is empty or wrong. If you know tests already, add them in this form:"
)
GOAL_WHERE: Final = "On which system? Nothing was started. Write it again and name one, for example `/goal on {system} ...`. You may use: {systems}."
GOAL_NOT_THERE: Final = (
    "Nothing was started: {named} is no system on which you may give goals. You may on: {systems}. If this word is a part of your goal, begin with another "
    "one than \"on\"."
)
NO_WORDS: Final = "Nothing was done: `/{name}` takes no other words than the code of a task. {instead}"
INSTEAD: Final = {"delete": "To delete the task of this chat, send `/delete` alone.",
                  "resume": "To say something to the task, write `/steer <your words>`: it goes on with them."}
TASKS_HOW: Final = "Nothing was done. `/tasks` alone lists your tasks, and `/tasks on {system}` those of everybody there. You may use: {systems}."
NO_COMMAND: Final = "Nothing was done: there is no command `/{word}` here. Did you mean `/{name}`? `/help` lists them all."
NO_PICTURE: Final = "Nothing was done: a command takes no picture. Send it again as text alone."
STREAM_ONLY: Final = ("invalid_request", "a command about a task needs a streamed answer")
NOT_ALONE: Final = (
    "This looks like an order to stop a task, but the message holds more than that, so nothing was done. Write the order alone: `{example}`"
)
MEANT: Final = (
    "Nothing was done. Write one of these lines, alone in a message. A question about something else ends with a question mark.\n\n{shown}"
)
A_PROGRAM: Final = {"agree": "**The program that was proposed for {system}:**", "stop program": "**The program at work on {system}:**"}
LEFT: Final = "**Not done, because one message gives one order:** `{order}`. Send this alone."
TESTS_LEFT: Final = (
    "**The tests in your message were not taken.** To give them to the task, write `{steer}`, under it a line `tests:`, and under that the tests."
)
NO_ANSWER: Final = "The service that works on tasks gave no answer, so this may have been done or not. Look first: `{look}`"
TOO_LONG: Final = "Nothing was done: this has {n:,} characters. A goal with its tests, or words to a task, may have {most:,}."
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
    """What the worker gets. `code` names a task, and without one the worker finds it `among` those that the chat shows; `text` is a goal, or words
    to a task."""

    action: Action
    owner: str
    groups: tuple[str, ...]
    system: str = ""
    code: str = ""
    text: str = ""
    among: tuple[str, ...] = ()
    left: str = field(default="", compare=False)  # what the answer says of the rest of the message, which is not done


@dataclass
class _Shown:
    """A task as the newest answer that shows it tells its user; or a program of the older loop."""

    state: str
    lines: list[str]  # its head, the first line of its goal, and the lines with commands
    code: str
    task: str = ""
    first: bool = False  # of the release before the commands


def slash(message: str) -> re.Match[str] | None:
    """The word behind a slash with which a message begins, whoever it belongs to, and what follows it. Signs that cannot be seen do not count."""
    return _SLASH.match("".join(char for char in message.replace("\r\n", "\n") if unicodedata.category(char) != "Cf").strip())


def is_command(message: str) -> bool:
    """Of `/context` only what is for a task comes here: in an ordinary chat the docs Pipe answers it. A line of the release before the commands that
    names a task is one too."""
    return found["name"].lower() in COMMANDS if (found := slash(message)) else first_line(message, (), program_orders.asks(message, _is_order)) != ""


def first_line(message: str, systems: Sequence[str], question: bool) -> str:
    """What to answer to a message with a line that was an order in the release before the commands, "" to every other one. Such a line reaches no
    model: it would answer from the manuals as if it knew the task."""
    for number, line in enumerate(job_orders.said(message.split("\n"))):
        plain = job_orders.plain(program_orders.one_mark(line))
        for form, was, now in _FIRST_LINES:
            if (found := job_orders.taking(form, systems).fullmatch(plain)) is None:
                continue
            named = found.groupdict()
            system, which = job_orders.place(named.get("system") or "", systems)
            if "code" in named and not (question and (named.get("more") or "").strip(_AROUND + "?")) or number == 0 and (system in systems or which):
                about = {"code": (named.get("code") or "").lower(), "system": system}
                return FIRST.format(was=was.format(**about), now=now.format(**about))
    return ""


def order(message: str, before: Sequence[ChatMessage], systems: Sequence[str], owner: str, groups: Collection[str]) -> Order | str | None:
    """What the newest message orders for the user with the tag `owner` ("" where no pipe stated one), who may have programs written on
    `systems`; what to answer where it lacks something; None when it is a question like any other."""
    if found := slash(message):
        name = found["name"].lower()
        if name in COMMANDS:
            return _commanded(name, found["mark"], found["rest"].rstrip("`") if found["quote"] else found["rest"], before, systems, owner, groups)
        close = "progress" if name == "status" else next(iter(get_close_matches(name, COMMANDS, 1, 0.75)), "")
        return NO_COMMAND.format(word=name, name=close) if close and systems else None
    # A stop in words does what it did before there were commands: who wants something to end may know none.
    said = [program_orders.one_mark(line) for line in job_orders.said(message.split("\n"))]
    if not said:
        return None
    question = program_orders.asks(message, _is_order)
    if (stops := _STOPS_ONE.fullmatch(job_orders.plain(said[0]))) and not question:
        if not owner:
            return program_orders.NOT_OPEN
        return Order("stop", owner, tuple(sorted(groups)), code=stops["code"].lower(), left=_left(message, stops["code"].lower()))
    for line in said:
        plain = job_orders.plain(line)
        if one := _STOPS_ONE.match(plain) if question else _STOPS_ONE.fullmatch(plain):
            code = one["code"].lower()
            return "\n\n".join([NOT_ALONE.format(example=f"/stop {code}"), *_tests_left(message, code)])
    return first_line(message, systems, question) or None


def _commanded(name: str, mark: str, rest: str, before: Sequence[ChatMessage], systems: Sequence[str], owner: str, groups: Collection[str]) -> Order | str:
    """What a command orders, or what to answer in its place. Never None: a command reaches no model that answers from the manuals."""
    shown = _shown(before)

    def give(action: Action, system: str = "", code: str = "", text: str = "", left: str = "") -> Order | str:
        # The owner of a task may stop and delete it whatever groups they have now, so the worker judges an order about a task.
        if not owner:
            return program_orders.NOT_OPEN
        if len(text) > TEXT_CHARS_MAX:
            return TOO_LONG.format(n=len(text), most=TEXT_CHARS_MAX)
        return Order(action, owner, tuple(sorted(groups)), system, code.lower(), text, tuple(one.task for one in shown if one.task), left)

    if name in ("help", "goal", "tasks") and not (systems and owner):
        return program_orders.NOT_OPEN
    if name == "help" or "?" in program_orders.one_mark(mark) or program_orders.one_mark(rest).strip(_AROUND) == "?":  # "/stop?" asks what it does
        several = SEVERAL_SYSTEMS.format(system=systems[0]) if len(systems) > 1 else ""
        return HELP.format(systems=" and ".join(systems), system=systems[0], several=several) if systems else program_orders.NOT_OPEN
    if name in ("goal", "tasks"):
        on = job_orders.taking(_ON, systems).fullmatch(rest)
        system, which = job_orders.place(on["system"].upper(), systems) if on else (systems[0] if len(systems) == 1 and name == "goal" else "", "")
        text = (on["text"] if on else rest).strip()
        if which:
            return which
        if name == "tasks":
            return give("list", system) if system in systems and not text.strip(_AROUND) else TASKS_HOW.format(system=systems[0], systems=", ".join(systems))
        if on and system not in systems:
            return GOAL_NOT_THERE.format(named=on["system"], systems=", ".join(systems))
        if not system:
            return GOAL_WHERE.format(system=systems[0], systems=", ".join(systems))
        return give("new", system, text=text) if text else f"{NO_GOAL}\n\n{_FORM}"
    one = _OF_ONE_TASK.fullmatch(rest)
    if name == "steer":
        code, text = (one["code"], one["text"]) if one and one["colon"] else ("", rest)
        return give("steer", code=code, text=text.strip()) if text.strip() else NOTHING_SAID
    if name == "stop":
        return _stopped(rest, shown, give)
    code, text = (one["code"], one["text"]) if one else ("", rest)
    if name in INSTEAD and program_orders.one_mark(text).strip(_AROUND):
        return NO_WORDS.format(name=name, instead=INSTEAD[name])
    return give(COMMANDS[name] or "result", code=code)


def _stopped(rest: str, shown: Sequence[_Shown], give: Callable[..., Order | str]) -> Order | str:
    """"/stop" with whatever stands behind it: it stops, also where a question follows. A program of the older loop has an order of its own."""
    codes = _NAMES_ONE.findall(rest.lower())
    code = next((one for one in codes if len(one) == CODE_CHARS), "")
    program = next((one for one in shown if not one.task and one.state in _AT_WORK), None)
    if codes and not code:
        return MEANT.format(shown=f"- `stop program {codes[0]}`")
    if program and not code and not any(one.task and one.state in (*_AT_WORK, *_WAITS) for one in shown):
        return _lines_of([program], shown)
    also = LEFT.format(order=program.lines[-1].strip("- `")) if program and not code else ""
    return give("stop", code=code, left="\n\n".join(filter(None, (_left(rest, code), also))))


def _left(message: str, code: str) -> str:
    """What is said of the rest of a message that stops the task with this code: another stop in it, and tests."""
    others = [one for one in _NAMES_ONE.findall(message.lower()) if one != code]
    named = f"/stop {others[0]}" if others and len(others[0]) == CODE_CHARS else f"stop program {others[0]}" if others else ""
    return "\n\n".join([*([LEFT.format(order=named)] if named else []), *_tests_left(message, code)])


def meant(message: str, before: Sequence[ChatMessage], owner: str, groups: Collection[str]) -> Order | str | None:
    """What a message that is no order means under the pages of this chat; the model that answers from the manuals knows of no task, so it could
    say anything to it. Right under a question of a task all but a question is the answer, and a stop in words alone stops a task whose page
    says that it works. Nothing else is an order without its command: a message that names a task of this chat, a short line that is no question
    under a page that works or waits, tests, and "go on" after a stop get the lines that are."""
    said, codes = job_orders.said(message.split("\n")), set(_NAMES_ONE.findall(message.lower()))
    shown = _shown(before)
    if not said or not shown or (other := slash(message)) and other["name"].lower() in NOT_OURS:
        return None
    # A held-back test may stand in a message that brings tests, whatever signs it holds, so no model reads it.
    brings, asked = proposal.holds_tests(message), program_orders.asks(message, _is_order)
    word = _ASKS_OF_IT.fullmatch(job_orders.plain(program_orders.one_mark(said[0]))) if asked and len(said) == 1 else None
    of_the_word = word is not None and not _OF_THE_TASK.search(word["rest"])
    first = "" if of_the_word else program_orders.opening(said[0], asked)
    asked = asked or _PATH.match(message) is not None
    alone = len(said) == 1 and not asked and len(said[0]) <= SHORT_CHARS
    stops = _BARE_STOP.fullmatch(first) is not None or _INSIDE.search(message) is not None
    newest, above = shown[0], _shown(before[-1:])  # of the whole chat, and of the answer right above
    among = tuple(one.task for one in shown if one.task)
    if len(above) == 1 and above[0].task and above[0].state == STATES["asks"] and not asked and not stops:
        text = message.strip()
        return TOO_LONG.format(n=len(text), most=TEXT_CHARS_MAX) if len(text) > TEXT_CHARS_MAX else Order(
            "steer", owner, tuple(sorted(groups)), code=above[0].task, text=text, among=among)
    if stops and not asked and newest.task and newest.state in _AT_WORK:
        return Order("stop", owner, tuple(sorted(groups)), code=newest.task, among=among, left="".join(_tests_left(message, newest.task)))
    if not among:
        return None
    waits, at_work = ([one for one in shown if one.state in states] for states in (_WAITS, _AT_WORK))
    found = [one for one in shown if one.code in codes]
    if not found and (stops or alone and newest.state in _AT_WORK and _BEGINS_STOP.match(first)):
        found = at_work + waits
    if not found and alone:
        found = [one for one in above if one.task and one.state in (*_WAITS, *_AT_WORK)]
    if not found and _GOES_ON.fullmatch(first):
        found = above or [one for one in shown[:1] if len(said) == 1 and one.state == STATES["stopped"]]
    if not found and brings:
        found = waits or at_work or [one for one in shown if one.task][:1]
    if found and all(one.first for one in found):
        return FIRST_TASK.format(code=found[0].task)
    found = [one for one in found if not one.first]
    return "\n\n".join([_lines_of(found, shown), *_tests_left(message, found[0].task if len(among) > 1 else "")]) if found else None


def _tests_left(message: str, code: str) -> list[str]:
    """What is said where a message brings tests that are not taken, for the task with this code, "" where the chat shows no other."""
    return [TESTS_LEFT.format(steer=f"/steer {code}:" if code else "/steer")] if proposal.holds_tests(message) else []


def _is_order(line: str) -> bool:
    return bool(_STOPS_ONE.fullmatch(job_orders.plain(line)) or _BARE_STOP.fullmatch(program_orders.opening(line)))


def with_code(line: str, code: str) -> str:
    """The commands in a line with the code of a task, for a chat that shows more than one."""
    return _WITHOUT_CODE.sub(lambda found: f"{found[0]} {code}{':' if found[1] == 'steer' else ''}", line)


def _lines_of(found: Sequence[_Shown], shown: Sequence[_Shown]) -> str:
    parts: list[str] = []
    several = len([one for one in shown if one.task]) > 1
    for one in found:
        offers = [with_code(line, one.task) if several and one.task else line for line in one.lines if line.startswith("- ")]
        parts += [*(line for line in one.lines if not line.startswith("- ")), "\n".join(offers)]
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
                at = found.setdefault(head["code"], _Shown(_FIRST_STATES.get(head["state"], head["state"]), [line], head["code"], head["code"], head["state"] in _FIRST_STATES))
            elif program := _PROGRAM.search(line):
                # What its user wrote with the code since then agreed to it, stopped it, or asked and saw no longer that it works.
                state = "" if program["code"] in since else "waits for your yes" if program["order"] == "agree" else STATES["works"]
                found.setdefault("program", _Shown(state, [
                    A_PROGRAM[program["order"]].format(system=program["system"]), f"- `{program['line']}`"], program["code"]))
            elif at and new and _OFFER.fullmatch(line):
                at.lines.append(line)
            elif at and new and _FIRST_OFFER.fullmatch(line):
                at.first = True
            elif at and new and len(at.lines) == 1 and line.startswith(">"):
                at.lines.append(line)  # the first line of its goal
    return list(found.values())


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
    return [my_tasks.Mine(one["at"], "task", one["system"], one["said"], f"/progress {one['code']}", one["about"]) for one in reply["tasks"]]


def _directed(text: str) -> str:
    """Hebrew lines are laid out from the right: a browser goes by the first letter, which is often one of a name."""
    return "\n".join(_ITEM.sub(r"\g<0>" + "\N{RIGHT-TO-LEFT MARK}", line, count=1) if _HEBREW.search(line) else line for line in text.split("\n"))


def answer(order: Order, reply: Mapping[str, Any] | None, at: str) -> tuple[str, list[str]]:
    """The whole answer and the orders that it offers. What a model wrote stands as a quotation and what a program or a system wrote in a
    block, and at the end the mark of a read of z/OS where the task holds something from there."""
    if reply is None or not ("parts" in reply or "tasks" in reply):
        return NO_ANSWER.format(look=f"/progress {order.code}" if order.code else "/progress" if order.among else "/tasks"), []
    if "tasks" in reply:
        rows = _rows(reply)
        return ("\n\n".join([TASKS_ON.format(system=order.system), my_tasks.table(rows, _HEADS)]) if rows
                else NONE_ON.format(system=order.system)), []
    parts, code = [order.left] if order.left else [], reply["task"].get("code", "")
    several = bool(code and set(order.among) - {code})
    for kind, lines in reply["parts"]:
        lines = [with_code(line, code) if several and kind == "say" and not line.startswith(">") else line for line in lines]
        shown = [neutralize_observation_lines(_directed(line) if kind in ("say", "model") else line) for line in lines]
        parts.append("\n".join(f"> {line}".rstrip() for line in shown) if kind == "model" else program_orders.block(kind, shown))
        if kind not in ("say", "model", "data") and (other := [str(n) for n, pair in enumerate(zip(lines, shown, strict=True), 1) if pair[0] != pair[1]]):
            parts.append(SHOWN_CHANGED.format(lines=", ".join(other)))
    if reply["task"].get("live") and any(kind != "say" for kind, _ in reply["parts"]):
        parts.append(job_orders.READ_MARK.format(marker=ZOS_OBSERVATION_MARKER, system=bare(reply["task"]["system"]), what="tasks", at=at))
    return "\n\n".join(parts), [with_code(f"`{one}", code)[1:] if several else one for one in reply["orders"]]
