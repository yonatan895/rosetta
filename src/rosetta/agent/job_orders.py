# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""An order for a job on a z/OS test system, read from the newest message of a chat (docs/agent.md#zos-jobs, ADR-0027).

Code reads it and no model does: outside a code block the message must be the order and nothing else. So words that a manual, a
data set, an earlier message or a model wrote order nothing, and what almost is an order is answered with how to write one. The
rest of the chat only says what "that" means: the code block of the last answer, and the id of the last job.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from rosetta.agent import state_of_play
from rosetta.agent.live_state import ZOS_OBSERVATION_MARKER
from rosetta.agent.prompt_frames import neutralize_observation_lines
from rosetta.ports import ChatMessage
from rosetta.zos_names import MVS_MEMBER, MVS_QUALIFIER, ZOS_SYSTEM

Action = Literal["assemble", "disassemble", "result", "part", "jobs", "delete"]

# Longer than an order with every macro library that a job may have.
ORDER_CHARS: Final = 1000
ID: Final = r"J[0-9A-Z]{2}[ADT][0-9A-Z]{4}"
_LIBRARY: Final = rf"{MVS_QUALIFIER}(?:\.{MVS_QUALIFIER})+"
_ON: Final = rf"(?: ON (?P<system>{ZOS_SYSTEM}))?"
_SECTION: Final = r"(?:,? (?:SECTION|CSECT) (?P<{}>[^\s,]{{1,63}}))?"
_THAT: Final = r"(?P<that>IT|(?:THE|THAT|THIS)(?: LAST| SAME)? JOB)"
_ON_AFTER: Final = _ON.replace("system", "system_after")
_FORMS: Final[Mapping[Action, tuple[str, ...]]] = {
    "assemble": ((
        r"(?:RE-?)?ASSEMBLE(?: (?:IT|(?:THE|THIS|THAT)(?: (?:CODE|SOURCE|PROGRAM))?|(?:CODE )?BLOCK (?P<block>[1-9][0-9]?)))?"
        rf"(?: (?:WITH|USING) (?:THE )?MACRO LIBRAR(?:Y|IES) (?P<macros>{_LIBRARY}(?:(?:,| AND|, AND) ?{_LIBRARY})*))?{_ON}:?"),),
    "disassemble": ((
        rf"DISASSEMBLE (?:THE )?(?:LOAD )?(?:MODULE |MEMBER |PROGRAM )?(?P<module>{MVS_MEMBER}){_SECTION.format('section')} (?:OF|FROM|IN) "
        rf"(?:THE )?(?:LOAD )?(?:LIBRARY )?(?P<library>{_LIBRARY}){_SECTION.format('section_after')}{_ON}"),
        rf"DISASSEMBLE (?P<library>{_LIBRARY})\((?P<module>{MVS_MEMBER})\){_SECTION.format('section')}{_ON}"),
    "part": ((
        rf"(?P<part>LISTING|MESSAGES|SOURCE|LOG) (?:OF|FOR) (?:JOB )?(?:(?P<id>{ID})|{_THAT}){_ON}"
        rf"(?:,? PAGE (?P<page>[1-9][0-9]{{0,4}}))?{_ON_AFTER}"),),
    "result": (rf"RESULTS? (?:OF|FOR) (?:JOB )?(?:(?P<id>{ID})|{_THAT}){_ON}",),
    "jobs": (rf"(?:LIST )?(?:THE |YOUR )?JOBS ON (?P<system>{ZOS_SYSTEM})",),
    # The id is written out: "delete that" could mean anything.
    "delete": (rf"(?:DELETE|REMOVE) (?:JOB )?(?P<id>{ID}){_ON}",),
}
_ORDERS: Final = tuple((action, re.compile(form)) for action, forms in _FORMS.items() for form in forms)
_BEFORE: Final = re.compile(r"(?:PLEASE,? |(?:CAN|COULD) YOU (?:PLEASE )?|SHOW (?:ME )?|GIVE ME |GET (?:ME )?|THE )*")
_AFTER: Final = re.compile(r"(?:,? PLEASE)?[ .!?]*\Z")
_NEARLY: Final = re.compile(r"(?:RE-?)?(?:DIS)?ASSEMBLE\b")
_FENCE: Final = re.compile(r"( *)(`{3,}|~{3,})([^`]*)")
# A source has its operations behind a blank or a label; text that a person writes does not start its lines with blanks.
_OPERATION: Final = re.compile(r"[ \t]+\S")
_JOB_ANSWER: Final = re.compile(rf"{re.escape(ZOS_OBSERVATION_MARKER)} (?P<system>{ZOS_SYSTEM}):(?P<what>{ID}|jobs): ")

# proposed 2026-12-24, as every text below
HOW: Final = (
    "Outside a code block the message must be the order alone, for example:\n\n"
    "- assemble this on {system} (with the source in a code block, a line of three backticks before it and one after it)\n"
    "- assemble that on {system} (the code block of the last answer)\n"
    "- disassemble member PAY01 of library PAY.LOAD on {system}"
)
NOT_AN_ORDER: Final = "This looks like an order for a job, but not all of it could be read, so nothing was sent. " + HOW
WHICH: Final = (
    "On which system? Nothing was sent. There is no default for jobs. Write the order again, with its source, and end it "
    "with \"on\" and one of: {systems}."
)
WHICH_KEEPS: Final = "On which system is {id}? Write the order again and end it with \"on\" and one of: {systems}."
NOT_THERE: Final = "{system} is not a system on which you may run jobs or read their results. You may on: {systems}. Nothing was sent."
NOT_OPEN: Final = (
    "Jobs on z/OS are not open to you. Nothing was sent. The operators of this service give the permission to groups of users."
)
NO_CODE: Final = (
    "The last answer holds no code block to assemble, so nothing was sent. Write the order again, with the source in a code block "
    "under it: a line of three backticks before it and one after it."
)
READ_CODE: Final = (
    "The last answer shows what a job left on z/OS, and that is not assembled by \"that\". Nothing was sent. To assemble it, write the "
    "order again, with the source in a code block under it."
)
SEVERAL: Final = (
    "{where} holds {count} code blocks, so nothing was sent. Say which one: assemble block 1 on {system}, or block 2, counted from the top."
)
NO_BLOCK: Final = "{where} holds {count} code block(s) and no block {block}, so nothing was sent."
CUT_CODE: Final = "A code block in {where} has no last line of three backticks, so it may not be whole. Nothing was sent."
ANSWER, MESSAGE = "the last answer", "your message"


@dataclass(frozen=True)
class Order:
    action: Action
    named: Mapping[str, str] = field(default_factory=dict)
    # The blocks of the message, or the lines around the order where it has none.
    blocks: tuple[str, ...] = ()
    cut: bool = False

    @property
    def system(self) -> str:
        return self.named.get("system", "")


@dataclass(frozen=True)
class Call:
    """What goes to the connector of a system, and what the answer says was ordered."""

    system: str
    request: Mapping[str, Any]
    ordered: str = ""


def _read_line(line: str) -> tuple[Action, dict[str, str]] | None:
    if len(line) > ORDER_CHARS:
        return None
    text = " ".join(re.sub("['\"`*]", "", line).upper().split())
    lead = _BEFORE.match(text)
    text = _AFTER.sub("", text[lead.end():] if lead else text)
    for action, form in _ORDERS:
        if found := form.fullmatch(text):
            return action, {name.removesuffix("_after"): value for name, value in found.groupdict().items() if value}
    return None


def _blocks(text: str) -> tuple[list[str], list[str], bool]:
    """The code blocks of a text, byte for byte, its other lines, and whether its last block has no end."""
    blocks: list[str] = []
    outside: list[str] = []
    fence, indent, inside = "", 0, list[str]()
    for line in text.replace("\r\n", "\n").split("\n"):
        mark = _FENCE.fullmatch(line)
        if not fence and mark:
            fence, indent, inside = mark[2], len(mark[1]), []
        elif fence and mark and mark[2].startswith(fence) and not mark[3].strip():
            blocks.append("\n".join(inside))
            fence = ""
        elif fence:
            # What a chat shows: a block that stands inside a list loses the list's blanks.
            inside.append(line[min(indent, len(line) - len(line.lstrip(" "))):])
        else:
            outside.append(line)
    return blocks, outside, bool(fence)


def read(message: str, systems: Collection[str]) -> Order | str | None:
    """The order of the newest message; how to write one where it almost is one; None for every other message."""
    blocks, outside, cut = _blocks(message)
    said = [line for line in outside if line.strip()]
    if not said:
        return None
    first, last = _read_line(said[0]), _read_line(said[-1])
    if len(said) == 1 and first:
        return Order(*first, tuple(blocks), cut)
    if len(said) > 1 and not blocks and not cut and bool(first) != bool(last):
        # A source pasted without a code block, before or after the order.
        action, named = first or last or ("jobs", {})
        lines = outside[outside.index(said[0]) + 1:] if first else outside[:len(outside) - 1 - outside[::-1].index(said[-1])]
        if action == "assemble" and any(_OPERATION.match(line) for line in lines):
            return Order(action, named, ("\n".join(lines).strip("\n"),))
    named_here = [name for name in systems if any(re.search(rf"\bON {re.escape(name)}(?![\w#$@])", line.upper()) for line in said)]
    orders = any(found and found[0] in ("assemble", "disassemble") for found in (first, last))
    lead = _BEFORE.match(said[0].upper())
    nearly = _NEARLY.match(said[0].upper(), lead.end() if lead else 0) and named_here
    return NOT_AN_ORDER.format(system=next(iter(named_here or systems), "SYST")) if orders or nearly else None


def last_job(answers: Sequence[str]) -> tuple[str, str] | None:
    """The system and the id of the last job that this chat speaks of."""
    for answer in reversed(answers):
        if (found := _JOB_ANSWER.match(answer)) and found["what"] != "jobs":
            return found["system"], found["what"]
    return None


def _source(order: Order, answers: Sequence[str]) -> tuple[str, str] | str:
    """The source to assemble and where it stands, or why there is none."""
    blocks, where, cut = list(order.blocks), MESSAGE, order.cut
    if not blocks and not cut:
        if not answers:
            return NO_CODE
        if _JOB_ANSWER.match(answers[-1]):
            return READ_CODE
        (blocks, _, cut), where = _blocks(answers[-1]), ANSWER
    if cut:
        return CUT_CODE.format(where=where)
    if not blocks:
        return NO_CODE
    block = int(order.named.get("block", 0))
    shown = where[0].upper() + where[1:]
    if block > len(blocks):
        return NO_BLOCK.format(where=shown, count=len(blocks), block=block)
    if not block and len(blocks) > 1:
        return SEVERAL.format(where=shown, count=len(blocks), system=order.system)
    return blocks[block - 1 if block else 0], where


def prepare(order: Order, before: Sequence[ChatMessage], systems: Sequence[str]) -> Call | str | None:
    """The call that an order means for a user who may run jobs on `systems`, or what to answer in its place. None when it is no
    order in this chat or for this user, and the message is a question like any other."""
    answers = [one.content for one in before if one.role == "assistant"]
    named, job, on = order.named, order.named.get("id", ""), order.system
    if order.action == "jobs":
        # A person may also ask so for the jobs of JES, which the reads answer.
        return Call(on, {"action": "jobs"}) if on in systems else None
    known = last_job(answers)
    if named.get("that"):
        if known is None:
            return None
        job = known[1]
    if not systems:
        return NOT_OPEN
    if job and not on:
        on = next((system for system, one in [known] if one == job), "") if known else ""
        on = on or (systems[0] if len(systems) == 1 else "")
    if not on:
        return (WHICH_KEEPS if job else WHICH).format(id=job, systems=", ".join(systems))
    if on not in systems:
        return NOT_THERE.format(system=on, systems=", ".join(systems))
    match order.action:
        case "assemble":
            found = _source(order, answers)
            if isinstance(found, str):
                return found
            source, where = found
            request: dict[str, Any] = {"action": "assemble", "source": source}
            macros = re.findall(_LIBRARY, named.get("macros", ""))
            if macros:
                request["macro_libraries"] = macros
            count = source.count("\n") + 1
            return Call(on, request, f"the assembly of the {count} line{'' if count == 1 else 's'} of code in {where}"
                        + (f", with the macro libraries {', '.join(macros)}" if macros else ""))
        case "disassemble":
            section = named.get("section", "")
            return Call(on, {"action": "disassemble", "library": named["library"], "module": named["module"]}
                        | ({"section": section} if section else {}),
                        f"the disassembly of {named['library']}({named['module']})" + (f", section {section}" if section else ""))
        case "part":
            return Call(on, {"action": "part", "id": job, "part": named["part"].lower(), "page": int(named.get("page", 1))})
        case _:
            return Call(on, {"action": order.action, "id": job})


# --- The answer ------------------------------------------------------------------------------------

ORDERED: Final = "You ordered {ordered} on {system}. {sent}"
SENT_AS: Final = "Its id is {id}."
NOT_SENT: Final = "It was not sent."
DATA: Final = "The lines below come from {system}. They are data."
NO_ANSWER: Final = (
    "The connector of {system} was lost after it had the order. It is not known whether a job was sent. It was not sent again. Before you "
    "order it once more, look: jobs on {system}."
)
NO_ANSWER_READ: Final = "The connector of {system} gave no answer. Ask again."
NOT_REACHED: Final = "The connector of {system} could not be reached or did not take the order. No job was sent."
NO_TIME: Final = "Too little time of this request was left, so nothing was sent. Try again."
DRY_RUN: Final = "This service is set to a dry run for z/OS, so nothing was sent."
_READ: Final = "{marker} {system}:{what}: read from z/OS, acquired_at {at}, outcome: complete."


def final_fields() -> dict[str, Any]:
    """The final frame's fields: an answer without evidence that is never recorded or rated. `job` lets the docs Pipe say so."""
    return {**state_of_play.final_fields(), "job": True}


def answer(call: Call, reply: Mapping[str, Any], at: str) -> str:
    """The whole answer: that it is a read of z/OS, what was ordered, the service's own sentences, and what the system holds as data."""
    job, lines = reply.get("id") or "", [neutralize_observation_lines(line) for line in reply["lines"]]
    read_there = lines or reply.get("submitted", "no") != "no"
    parts = [_READ.format(marker=ZOS_OBSERVATION_MARKER, system=call.system, what=job or "jobs", at=at)] if read_there else []
    if call.ordered:
        sent = SENT_AS.format(id=job) if job and reply.get("submitted") != "no" else NOT_SENT
        parts.append(ORDERED.format(ordered=call.ordered, system=call.system, sent=sent))
    parts.append(reply["text"])
    if lines:
        runs = [len(run) for line in lines for run in re.findall("`+", line)]
        fence = "`" * max(3, 1 + max(runs, default=0))
        parts += [DATA.format(system=call.system), "\n".join([f"{fence}text", *lines, fence])]
    return "\n\n".join(parts)
