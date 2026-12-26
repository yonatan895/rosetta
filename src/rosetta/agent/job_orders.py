# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""An order for a job on a z/OS test system, read from the newest message of a chat (docs/agent.md#zos-jobs, ADR-0027).

Code reads it and no model does: outside a code block the message must be the order and nothing else. So words that a manual, a
data set, an earlier message or a model wrote order nothing, and what almost is an order is answered with how to write one. The
rest of the chat only says what "that" means: the code block of the last answer, and the id of the last job.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Final, Literal

from rosetta.agent import state_of_play
from rosetta.agent.live_state import ZOS_OBSERVATION_MARKER
from rosetta.agent.prompt_frames import neutralize_observation_lines
from rosetta.ports import ChatMessage
from rosetta.zos_names import AS, MVS_MEMBER, MVS_QUALIFIER, ZOS_SYSTEM, bare

Action = Literal["assemble", "disassemble", "dump", "result", "part", "jobs", "delete"]

# Longer than an order with every macro library that a job may have.
ORDER_CHARS: Final = 1000
ID: Final = r"J[0-9][0-9A-Z][ADT][0-9A-Z]{4}"  # the digit keeps names of jobs out, such as JOBTEST1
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
    # Only for those who may have dumps read. The connector knows the sections.
    "dump": ((
        rf"(?:READ |LOOK AT |ANALY[SZ]E )?(?:THE )?DUMP (?P<dump>{_LIBRARY}){_ON}(?:,? SECTION (?P<report>[A-Z]{{1,12}})"
        rf"(?: (?P<address>[0-9A-F_]{{1,17}}) ASID (?P<asid>[0-9A-F]{{1,4}})(?: LENGTH (?P<length>[1-9][0-9]{{0,2}}))?)?)?{_ON_AFTER}"),),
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
_NEARLY: Final = re.compile(  # also behind a greeting
    r"(?:(?:HI|HELLO|HEY|DEAR|GOOD (?:MORNING|AFTERNOON|EVENING)|THANKS|OK|NOW|שלום|היי)\b(?: (?!(?:I|WE)\b)\w+){0,2}[,.!:]? )?"
    rf"{_BEFORE.pattern}(?:RE-?)?(?:DIS)?ASSEMBLE\b")
_NEARLY_DUMP: Final = re.compile(_NEARLY.pattern.replace(r"(?:RE-?)?(?:DIS)?ASSEMBLE\b", rf"(?:READ |LOOK AT |ANALY[SZ]E )(?:THE )?DUMP {_LIBRARY}"))
# What stands before a fence on its line: blanks, and the marks of the list items that hold it.
_ITEM: Final = re.compile(r" *(?:(?:[-*+]|[0-9]{1,9}[.)]) {1,4})*")
_RUN: Final = re.compile(r"`{3,}|~{3,}")
# What an answer about jobs, or about programs (`program_orders.py`), begins with.
_JOB_ANSWER: Final = re.compile(rf"{re.escape(ZOS_OBSERVATION_MARKER)} (?P<system>{ZOS_SYSTEM}):(?P<what>{ID}|jobs|programs): ")

# accepted 2026-12-25, as every text below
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
UNSURE_CODE: Final = (
    "It is not certain where the code blocks in {where} begin and end, so nothing was sent. Each needs a line of three backticks before it "
    "and one after it, with nothing else on the last one."
)
ANSWER, MESSAGE = "the last answer", "your message"
# proposed 2026-12-26
ACCOUNT: Final = "{system} is open to you with more than one z/OS account, so nothing was done. Write it again with one of: {systems}."
# proposed 2026-12-26, with the two below
NOT_A_DUMP_ORDER: Final = (
    "This looks like an order to read a dump, but not all of it could be read, so nothing was sent. The message must be the order alone, for "
    "example:\n\n"
    "- read dump PAY.DUMP.D361 on {system}\n"
    "- read dump PAY.DUMP.D361 on {system}, section trace\n"
    "- read dump PAY.DUMP.D361 on {system}, section where 1B2042DC asid 0044\n"
    "- read dump PAY.DUMP.D361 on {system}, section storage 1B2042DC asid 0044 length 64"
)
WHICH_DUMP: Final = "On which system? Nothing was sent. Write the order again and name one of: {systems}."
NO_DUMPS: Final = "No dump is read for you on {system}. Nothing was sent. Dumps are read for you on: {systems}."


@dataclass(frozen=True)
class Order:
    action: Action
    named: Mapping[str, str] = field(default_factory=dict)
    blocks: tuple[str, ...] = ()  # of the message

    @property
    def system(self) -> str:
        return self.named.get("system", "")


@dataclass(frozen=True)
class Call:
    """What goes to the connector of a system, by the name that its user has for it, and what the answer says was ordered."""

    system: str
    request: Mapping[str, Any]
    ordered: str = ""

    @property
    def about_program(self) -> bool:
        """An order of `program_orders`, which does nothing twice when it is sent twice."""
        return str(self.request["action"]).startswith("program-")


def plain(line: str) -> str:
    """A line as an order is read from it: in upper case, without quotes, politeness and its full stop."""
    text = " ".join(re.sub("['\"`*]", "", line).upper().split())
    lead = _BEFORE.match(text)
    return _AFTER.sub("", text[lead.end():] if lead else text)


def said(lines: Sequence[str]) -> list[str]:
    """The lines that hold something. Marks of the writing direction are not seen, and no part of an order."""
    return [seen for line in lines if (seen := "".join(char for char in line if unicodedata.category(char) != "Cf")).strip()]


def fenced(lines: Sequence[str], language: str = "text") -> str:
    """A code block that none of its lines can end."""
    runs = [len(run) for line in lines for run in re.findall("`+", line)]
    fence = "`" * max(3, 1 + max(runs, default=0))
    return "\n".join([f"{fence}{language}", *lines, fence])


def taking(form: re.Pattern[str], systems: Collection[str]) -> re.Pattern[str]:
    """The form of an order for one who may order on `systems`: where a system stands in it, their `SYST as pay` may too. For everybody
    else it is the form itself."""
    names = tuple(name for name in systems if AS in name)
    return _taking(form, names) if names else form


@lru_cache(maxsize=256)
def _taking(form: re.Pattern[str], names: tuple[str, ...]) -> re.Pattern[str]:
    own = "|".join(" +".join(map(re.escape, name.split())) for name in names)
    return re.compile(form.pattern.replace(ZOS_SYSTEM, rf"(?:(?i:{own})(?![\w-])|{ZOS_SYSTEM})"), form.flags)


def place(system: str, systems: Collection[str], code: str = "", before: Sequence[ChatMessage] = ()) -> tuple[str, str]:
    """The system of an order as its user names it, and what to answer instead when they have it with several accounts and none is
    said: not in the order, and not where the chat spoke last of the same id or code. A system that is not theirs stays as it is."""
    said = " ".join(system.upper().split())
    there = [name for name in systems if said in (name.upper(), bare(name))]
    if len(there) > 1 and code:
        there = next((named for one in reversed(before) if (named := _accounts(one.content.upper(), code.upper(), there))), there)
    if len(there) == 1:
        return there[0], ""
    return system, ACCOUNT.format(system=system, systems=", ".join(there)) if there else ""


def _accounts(text: str, code: str, names: Sequence[str]) -> list[str]:
    """With which of these accounts a message speaks of an id or a code: those behind it, or all in the message where none is."""
    if code not in text:
        return []
    for lead in (re.escape(f"{code} ON "), r"(?<![\w#$@])"):
        if found := [name for name in names if re.search(rf"{lead}{re.escape(name.upper())}(?![\w-])", text)]:
            return found
    return []


def _read_line(line: str, systems: Collection[str], dumps: bool = False) -> tuple[Action, dict[str, str]] | None:
    if len(line) > ORDER_CHARS:
        return None
    text = plain(line)
    for action, form in _ORDERS:
        if action == "dump" and not dumps:
            continue
        if found := taking(form, systems).fullmatch(text):
            named = [(name.removesuffix("_after"), value) for name, value in found.groupdict().items() if value]
            # A system or a section that is named twice is not guessed.
            return (action, dict(named)) if len(dict(named)) == len(named) else None
    return None


def code_blocks(text: str) -> tuple[list[str], list[str]] | None:
    """The code blocks of a text, byte for byte, and its other lines. None where a run of backticks or tildes is not for certain
    the first or last line of a complete block: read wrongly once, the text between two blocks would pass for one. What a
    fence line is says the answers' own reader; that one may take a doubtful line either way, this one may not."""
    blocks: list[str] = []
    outside: list[str] = []
    inside: list[str] = []
    opened, base = "", 0
    columns, before = {0}, ""  # where the text of the list items that are open begins, and the line before
    for line in text.replace("\r\n", "\n").split("\n"):
        run, blanks = _RUN.search(line), len(line) - len(line.lstrip(" "))
        if opened:
            if run and run[0].startswith(opened):
                if line.strip(" ") != run[0] or blanks != base:
                    return None
                blocks.append("\n".join(inside))
                opened, before = "", ""
            elif line.strip() and blanks < base:
                return None  # a list item ends here, and the block in it
            else:
                inside.append(line[base:])
            continue
        item = _ITEM.match(line)
        assert item is not None
        mark = item[0].strip()
        # Straight under a paragraph only a bullet or the number 1 begins a list.
        listed = bool(mark) and (not before.strip() or mark.startswith(("-", "*", "+", "1.", "1)")))
        if line.strip():
            columns = {column for column in columns if column <= blanks}
        if run:
            fence = state_of_play._fence(line[item.end():])
            if (fence is None or run.start() != item.end() or fence[0] in fence[2]
                    or (mark and not listed)
                    or (not mark and not any(blanks - column <= 3 for column in columns))):
                return None
            opened, base, inside = run[0], item.end(), []
        else:
            outside.append(line)
        if listed:
            columns.add(item.end())
        before = line
    return None if opened else (blocks, outside)


def read(message: str, systems: Collection[str], dumps: Collection[str] | None = None) -> Order | str | None:
    """The order of the newest message; how to write one where it almost is one; None for every other message. `dumps` are those of
    `systems` on which dumps are read, and None where the site has none read: then a message about one is a question like any other."""
    found = code_blocks(message)
    blocks, outside = found or ([], message.split("\n"))
    lines = said(outside)
    if not lines:
        return None
    first, last = (_read_line(line, systems, dumps is not None) for line in (lines[0], lines[-1]))
    if found and len(lines) == 1 and first:
        return Order(*first, tuple(blocks))
    if dumps and (any(one and one[0] == "dump" for one in (first, last)) or _NEARLY_DUMP.match(plain(lines[0]))):
        return NOT_A_DUMP_ORDER.format(system=bare(next(iter(dumps))))
    named_here = [name for name in systems
                  if any(re.search(rf"\bON (?:THE )?(?:SYSTEM )?{re.escape(bare(name))}(?![\w#$@])", line.upper()) for line in lines)]
    orders = any(one and (one[0] in ("assemble", "disassemble") or (systems and "id" in one[1])) for one in (first, last))
    nearly = _NEARLY.match(lines[0].upper()) and named_here
    if not (orders or nearly):
        return None
    return NOT_AN_ORDER.format(system=next(iter(named_here or systems), "SYST")) if found else UNSURE_CODE.format(where=MESSAGE)


def last_job(answers: Sequence[str]) -> tuple[str, str] | None:
    """The system and the id of the last job that this chat speaks of."""
    for answer in reversed(answers):
        if (found := _JOB_ANSWER.match(answer)) and found["what"] not in ("jobs", "programs"):
            return found["system"], found["what"]
    return None


def _source(order: Order, answers: Sequence[str], on: str) -> tuple[str, str] | str:
    """The source to assemble and where it stands, or why there is none."""
    blocks, where = list(order.blocks), MESSAGE
    if not blocks:
        if not answers:
            return NO_CODE
        if _JOB_ANSWER.match(answers[-1]):
            return READ_CODE
        if (found := code_blocks(answers[-1])) is None:
            return UNSURE_CODE.format(where=ANSWER)
        blocks, where = found[0], ANSWER
    if not blocks:
        return NO_CODE
    block = int(order.named.get("block", 0))
    shown = where[0].upper() + where[1:]
    if block > len(blocks):
        return NO_BLOCK.format(where=shown, count=len(blocks), block=block)
    if not block and len(blocks) > 1:
        return SEVERAL.format(where=shown, count=len(blocks), system=on)
    return blocks[block - 1 if block else 0], where


def prepare(order: Order, before: Sequence[ChatMessage], systems: Sequence[str], dumps: Collection[str] = ()) -> Call | str | None:
    """The call that an order means for a user who may run jobs on `systems`, or what to answer in its place. None when it is no
    order in this chat or for this user, and the message is a question like any other."""
    answers = [one.content for one in before if one.role == "assistant"]
    named, job, on = order.named, order.named.get("id", ""), order.system
    if order.action == "jobs":
        on, which = place(on, systems)
        # A person may also ask so for the jobs of JES, which the reads answer.
        return which or (Call(on, {"action": "jobs"}) if on in systems else None)
    known = last_job(answers)
    if named.get("that"):
        if known is None:
            return None
        job = known[1]
    if not systems:
        return NOT_OPEN if order.action in ("assemble", "disassemble", "dump") else None
    if order.action == "dump":
        return _dump(named, on, before, systems, dumps)
    if job and not on:
        on = next((system for system, one in [known] if one == job), "") if known else ""
        on = on or (systems[0] if len(systems) == 1 else "")
    if not on:
        return (WHICH_KEEPS if job else WHICH).format(id=job, systems=", ".join(systems))
    on, which = place(on, systems, job, before)
    if which:
        return which
    if on not in systems:
        return NOT_THERE.format(system=on, systems=", ".join(systems))
    match order.action:
        case "assemble":
            found = _source(order, answers, on)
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


def _dump(named: Mapping[str, str], on: str, before: Sequence[ChatMessage], systems: Sequence[str], dumps: Collection[str]) -> Call | str:
    if not on:
        return WHICH_DUMP.format(systems=", ".join(dumps)) if dumps else NOT_OPEN
    on, which = place(on, systems, named["dump"], before)
    if which:
        return which
    if on not in dumps:
        return NO_DUMPS.format(system=on, systems=", ".join(dumps)) if dumps else NOT_OPEN
    request: dict[str, Any] = {"action": "dump", "dump": named["dump"]}
    if section := named.get("report", "").lower():
        request |= {"section": section, **{key: named[key] for key in ("address", "asid") if key in named}}
        request |= {"length": int(named["length"])} if "length" in named else {}
    return Call(on, request, f"a look at the dump {named['dump']}" + (f", section {section}" if section else ""))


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
READ_MARK: Final = "{marker} {system}:{what}: read from z/OS, acquired_at {at}, outcome: complete."
# An order for a yes, a result or a stop, as a sentence names it: with the code of its task, and whole. One that goes on says something else,
# and one that stands as an example is no offer.
_OFFERED: Final = re.compile(
    rf"(?<!example: `)\b(agree [0-9a-f]{{8,12}}|(?:result of|stop) (?:task|program) [0-9a-f]{{8,12}}|result of {ID})( on {ZOS_SYSTEM})?(?=[`.])")


def offered(sentences: str, system: str = "") -> list[str]:
    """The orders for a yes, a result or a stop that these sentences tell a user to write, each once and with its system. The docs Pipe
    shows them as buttons too, so only a service's own sentences are read here, and nothing that a person, a model or a system wrote."""
    on = f" on {system}" if system else ""
    return list(dict.fromkeys(f"{order}{named or on}" for order, named in _OFFERED.findall(sentences)))


def told(text: str, system: str) -> str:
    """A connector's own sentences, which name its system alone, for the user of `system`: with its account, where they have several.
    Each order in them then says it too, so that the next one can be found by its id or code (`place`)."""
    name = bare(system)
    if name == system:
        return text
    whole = _OFFERED.sub(lambda order: order[0] if order[2] else f"{order[1]} on {name}", text)
    # Not inside a name of something on the system, such as a data set.
    return re.sub(rf"(?<![\w#$@.]){re.escape(name)}(?![\w#$@(]|[.:][\w#$@])", lambda _: system, whole)


def final_fields(orders: Sequence[str] = (), goal: bool = False) -> dict[str, Any]:
    """The final frame's fields: an answer without evidence that is never recorded or rated. `job` lets the docs Pipe say so, `goal` that
    the worker of the goals gave it, and `orders` are the whole lines that fit next (`offered`)."""
    return {**state_of_play.final_fields(), "job": True} | ({"goal": True} if goal else {}) | ({"orders": list(orders)} if orders else {})


def answer(call: Call, reply: Mapping[str, Any], at: str) -> str:
    """The whole answer: that it is a read of z/OS, what was ordered, the service's own sentences, and what the system holds as data."""
    job, lines = reply.get("id") or "", [neutralize_observation_lines(line) for line in reply["lines"]]
    read_there = lines or reply.get("submitted", "no") != "no"
    parts = [READ_MARK.format(marker=ZOS_OBSERVATION_MARKER, system=bare(call.system), what=job or "jobs", at=at)] if read_there else []
    if call.ordered:
        sent = SENT_AS.format(id=job) if job and reply.get("submitted") != "no" else NOT_SENT
        parts.append(ORDERED.format(ordered=call.ordered, system=call.system, sent=sent))
    parts.append(told(reply["text"], call.system))
    if lines:
        parts += [DATA.format(system=call.system), fenced(lines)]
    return "\n\n".join(parts)
