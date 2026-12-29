# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""An order about a program that a model writes for a z/OS test system, read from the newest message (docs/agent.md#programs, ADR-0028).

Code reads it, as it reads an order for a job, and no model has a tool that starts one. A model may draft the tests of a proposal; code
checks them, the user sees all of it, and only the line "agree" with the code of what was shown starts the work. Every order can be
sent twice and does nothing twice.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any, Final, Literal

from rosetta.agent import job_orders
from rosetta.agent.live_state import ZOS_OBSERVATION_MARKER
from rosetta.agent.prompt_frames import neutralize_observation_lines
from rosetta.coding_loop import proposal
from rosetta.coding_loop.agreement import CODE_CHARS, Agreement, NotUsable, check_request
from rosetta.coding_loop.answer import Cut, NoProgram, block_of
from rosetta.coding_loop.limits import Limits
from rosetta.coding_loop.prompt import Prompt, for_tests
from rosetta.ports import ChatMessage
from rosetta.zos_jobs.form import LANGUAGES
from rosetta.zos_names import ZOS_ACCOUNT, ZOS_SYSTEM, bare

Action = Literal["program-propose", "program-agree", "program-mine", "program-list", "program-result", "program-listing", "program-stop",
                 "program-delete"]
type Systems = Mapping[str, Sequence[str]]  # on which a user may have programs written, and in which languages there

# How often a model may write the tests of one proposal, and what each time may cost besides its thinking.
DRAFTS_MAX: Final = 2
DRAFT_TOKENS: Final = 4000
NOT_USABLE: Final = (NotUsable, NoProgram)

_CODE: Final = rf"(?P<code>[0-9A-F]{{{CODE_CHARS}}})"
_ON: Final = rf"(?: ON (?P<system>{ZOS_SYSTEM}))?"
_MY: Final = r"(?:MY |THE |THIS |THAT )?"
_FORMS: Final[Mapping[Action, str]] = {
    "program-agree": rf"(?:I )?AGREE(?:D)?(?: TO)?(?: PROGRAM)? {_CODE}{_ON}",
    "program-mine": rf"(?:LIST |STATUS (?:OF|FOR) )?(?:ALL )?MY PROGRAMS{_ON}",
    "program-list": rf"(?:LIST |STATUS (?:OF|FOR) )?(?:ALL )?(?:THE )?PROGRAMS ON (?P<system>{ZOS_SYSTEM})",
    "program-result": rf"(?:RESULTS?|STATUS) (?:OF|FOR) {_MY}PROGRAM(?: {_CODE})?{_ON}",
    "program-listing": rf"LISTING (?:OF|FOR) {_MY}PROGRAM(?: {_CODE})?{_ON}(?:,? PAGE (?P<page>[1-9][0-9]{{0,4}}))?{_ON.replace('system', 'after')}",
    # Words behind the code change nothing: who stops something is in a hurry.
    "program-stop": rf"(?:STOP|CANCEL) {_MY}PROGRAM(?: {_CODE})?{_ON}(?(code)(?:\W.*)?)",
    # The code is written out, as the id of a job is.
    "program-delete": rf"(?:DELETE|REMOVE) {_MY}PROGRAM {_CODE}{_ON}",
}
_ORDERS: Final = tuple((action, re.compile(form)) for action, form in _FORMS.items())
_LOOKS: Final = ("program-mine", "program-list", "program-result")  # these change nothing, so a question may ask for them
_CODES: Final = re.compile(rf"(?<!\w)(?:[0-9A-F]{{8}}|[0-9A-F]{{{CODE_CHARS}}})(?!\w)")  # of a task or of a program
# How each is written out in an answer.
_WORDS: Final[Mapping[Action, str]] = {
    "program-agree": "agree", "program-mine": "status of my programs", "program-list": "programs",
    "program-result": "result of program", "program-listing": "listing of program", "program-stop": "stop program",
    "program-delete": "delete program"}
_NEW: Final = re.compile(rf"[\s#*_`\"']*new (?:(?P<language>\w+) )?program(?: on (?P<system>{ZOS_SYSTEM}))?(?![\w#$@])(?P<rest>.*)", re.IGNORECASE)
_AROUND: Final = " .:,-`*\"'"
# What a user quotes or copies. The sign within a Hebrew abbreviation begins no quotation, and an apostrophe is none.
_QUOTED: Final = re.compile(r"(?<!`)(`+)(?!`)[^`]+\1(?!`)|(?<!\w)([\"\N{HEBREW PUNCTUATION GERSHAYIM}])(?:(?!\2).)+\2(?!\w)|“[^“”]*”")
_OFFERED: Final = re.compile(rf"(?:write|says to what): `(agree [0-9a-f]{{{CODE_CHARS}}} on {ZOS_ACCOUNT})`")

# proposed 2026-12-24, as every text below
WHICH: Final = "On which system? Nothing was done. Write it again and name one, for example: `{example}`. You may use: {systems}."
NOT_THERE: Final = "{system} is not a system on which you may have programs written. You may on: {systems}. Nothing was done."
WHICH_LANGUAGE: Final = (
    "In which language? Nothing was done. On {system} programs can be written in: {languages}. Write it again and name one, for example: "
    "`{example}`."
)
NOT_OPEN: Final = (
    "Having programs written for a z/OS test system is not open to you. Nothing was done. The operators of this service give the "
    "permission to groups of users."
)
NOT_ALONE: Final = (
    "This looks like an order about a program, but the message holds more than that, so nothing was done. Write the order alone, for "
    "example: `{example}`"
)
TESTS_LEFT: Final = (  # proposed 2026-12-26
    "**The tests in your message were not taken.** A proposal changes only as a whole: send its text again, with these tests under its line "
    "`tests:`."
)
SAY_THE_CODE: Final = "Nothing was started. To agree, write the whole line, because its code says to what: `{line}`"
NO_REQUEST: Final = (
    "Nothing was proposed. Write under the line `{line}` what the program is to do: what its input is, what output it "
    "writes, and what it does with input that is empty or wrong. If you know the tests already, add them in this form. "
    "Otherwise a model proposes some."
)
NOT_PROPOSED: Final = "Nothing was proposed: {fault}."
NO_TESTS: Final = (
    "Nothing was proposed. The model wrote no tests that can be used: {fault}. Send your message again, or add tests of your own under "
    "it, in this form:"
)
NO_BLOCK: Final = "its answer did not hold all of them in one code block"
NO_ROOM: Final = ("its answer was cut at the length limit, which counts what it thinks too. The operators of this service can give it more room with "
                  "`LLM_THINKING_RESERVE_TOKENS_COMPLEX`")
DRAFTED: Final = (
    "A model wrote these tests from your request. Check each output line by line: the program is corrected until it gives exactly that, "
    "right or wrong."
)
NOT_REACHED: Final = "The connector of {system} could not be reached or did not take this, so nothing was done. Send it again."
NO_ANSWER: Final = "The connector of {system} was lost after it had this. It may have been done. Send it again: nothing is done twice."
FORM: Final = job_orders.fenced(("tests:", *proposal.EXAMPLE))


@dataclass(frozen=True)
class Order:
    action: Action
    system: str = ""
    code: str = ""
    language: str = ""  # of a proposal, as is the text
    text: str = ""
    page: int = 1  # of a listing

    def written(self, system: str) -> str:
        """The whole line, as its user has to write it."""
        if self.action == "program-propose":
            return proposal.order(self.language, system)
        return " ".join(filter(None, (_WORDS[self.action], self.code, f"page {self.page}" if self.page > 1 else "", f"on {system}" if system else "")))


@dataclass(frozen=True)
class Draft:
    """A proposal whose tests a model is to write first."""

    system: str
    owner: str
    language: str
    request: str

    def prompt(self, last: str = "", fault: Exception | None = None) -> Prompt:
        return for_tests(self.language.upper(), self.request, last, str(fault or ""))

    def with_tests(self, answer: str, ended: str = "") -> job_orders.Call:
        """The proposal with the tests of the model's answer, which `ended` as the server says. One of `NOT_USABLE` says what is wrong with them."""
        agreement = Agreement.propose(bare(self.system), self.language, self.request, proposal.read_tests(block_of(answer, "all tests", ended=ended)), Limits())
        return job_orders.Call(self.system, {
            "action": "program-propose", "owner": self.owner, "language": self.language, "text": "\n".join(proposal.write(agreement)[1:])}, DRAFTED)


@lru_cache(maxsize=4096)
def _one_mark(char: str) -> str:
    return "?" if char > "\x7f" and re.search("QUESTION|INTERROBANG", unicodedata.name(char, "")) else char


def one_mark(text: str) -> str:
    """With "?" in the place of the question marks of other scripts, so that an order is read alike before each."""
    return "".join(map(_one_mark, text))


def opening(line: str, question: bool = False) -> str:
    """The words before the first sign of a line, and in a question before its "or": an order without a code is read from them alone."""
    return re.split(r"\s*[^\w\s]| (?:OR|או)\b" if question else r"\s*[^\w\s]", job_orders.plain(one_mark(line)), maxsplit=1)[0]


def asks(message: str, reads: Callable[[str], object]) -> bool:
    """Whether a question mark of any script stands in the own words of a message, wherever that is. An order to agree, to stop, to delete or
    to go on, for a task or for a program, is then none. A test under `tests:`, code and a quotation are not its user's own words. But where
    `reads` finds an order in a line only with what is quoted there, all of that line counts."""
    blocks = job_orders.code_blocks(message)
    own = [line for line in proposal.beside_tests(one_mark("\n".join(blocks[1]) if blocks else message)) if not line.lstrip().startswith(">")]
    return any("?" in (bare := _QUOTED.sub(" ", line)) or bool(reads(line) and not reads(bare)) for line in own if "?" in line)


def order(message: str, before: Sequence[ChatMessage], systems: Systems, owner: str) -> job_orders.Call | Draft | str | None:
    """What the newest message orders for the user with the tag `owner`, who may have programs written on `systems`; what to answer
    where it lacks something; None when it is a question like any other."""
    found = read(message, before, systems)
    return prepare(found, systems, owner, before) if isinstance(found, Order) else found


def read(message: str, before: Sequence[ChatMessage], systems: Systems) -> Order | str | None:
    """The order of the newest message; what to write in its place where it almost is one; None for every other message."""
    lines = message.replace("\r\n", "\n").split("\n")
    first = next((at for at, line in enumerate(lines) if job_orders.said([line]) and not line.lstrip().startswith(("```", "~~~"))), 0)
    if found := job_orders.taking(_NEW, systems).fullmatch("".join(job_orders.said([lines[first]]))):
        named, rest = (found["language"] or "").lower(), found["rest"].strip(_AROUND)
        system, which = job_orders.place((found["system"] or "").upper(), systems)
        here = system in systems or bool(which)
        alone = not rest or here or system and found["rest"].startswith(":")  # more than that begins another sentence
        # A question orders nothing. What stands behind a colon or below is its user's own text, whatever signs it holds.
        question = one_mark(found["rest"]).rstrip().endswith("?") and not found["rest"].startswith(":") and not job_orders.said(lines[first + 1:])
        # A word that is no language can belong to one too, as in "new batch program".
        if alone and not question and (named in ("", *LANGUAGES, *(one for spoken in systems.values() for one in spoken)) or here and not rest):
            return Order("program-propose", system, language=named, text="\n".join([rest, *lines[first + 1:]]))
    blocks, tests = job_orders.code_blocks(message), proposal.holds_tests(message)
    if (blocks is None or blocks[0]) and not tests:
        return None
    question = asks(message, lambda line: _read_line(job_orders.plain(line), systems))
    said = [job_orders.plain(one_mark(line)) for line in job_orders.said(blocks[1] if blocks else message.split("\n"))]
    orders = [one for line in said if (one := _read_line(line, systems, question)) is not None]
    only = len(said) == 1 and not tests
    # A question changes nothing, and of two orders none is left out unsaid.
    if only and orders and _read_line(said[0], systems) and (orders[0].action in _LOOKS or not question and len(_CODES.findall(said[0])) < 2):
        return orders[0]
    if only and proposal.YES.fullmatch(said[0]):
        last = next((one.content for one in reversed(before) if one.role == "assistant"), "")
        offered = _OFFERED.search(last)
        return SAY_THE_CODE.format(line=offered[1]) if offered else None
    # The code is what no other message has. A stop needs none, so a message that asks and begins with one gets the line too.
    begun = _read_line(opening(said[0], question), systems) if said and question and systems else None
    stops = (orders or [begun])[:1] if begun and begun.action == "program-stop" else []  # as the whole line names it: an account may hold a hyphen
    named = next(iter([*(one for one in orders if one.code), *stops]), None)
    return "\n\n".join([NOT_ALONE.format(example=named.written(named.system)), *([TESTS_LEFT] if tests else [])]) if named else None


def _read_line(line: str, systems: Systems, begins: bool = False) -> Order | None:
    """The order that a line is, or with `begins` also the one that it begins with."""
    for action, form in _ORDERS:
        form = job_orders.taking(form, systems)
        if (found := form.match(line) if begins else form.fullmatch(line)) and not re.match(r"\w", line[found.end():]):
            named = {name: value for name, value in found.groupdict().items() if value}
            if named.keys() >= {"system", "after"}:
                return None  # which of the two is not guessed
            system, _ = job_orders.place(named.get("system") or named.get("after", ""), systems)
            return Order(action, system, named.get("code", "").lower(), page=int(named.get("page", 1)))
    return None


def prepare(found: Order, systems: Systems, owner: str, before: Sequence[ChatMessage] = ()) -> job_orders.Call | Draft | str | None:
    """None for the short words of an order from one who may give none: they can mean something else."""
    named, which = job_orders.place(found.system, systems, found.code, before)
    if which:
        return which
    if found.action == "program-list" and named not in systems:
        return None  # a person may also ask so for the programs of a library
    if not systems:
        return NOT_OPEN if found.system or found.code else None
    first = next(iter(systems))
    system = named or (first if len(systems) == 1 else "")
    if not system:
        return WHICH.format(example=replace(found, language=found.language or systems[first][0]).written(first), systems=", ".join(systems))
    if system not in systems:
        return NOT_THERE.format(system=system, systems=", ".join(systems))
    if found.action != "program-propose":
        return job_orders.Call(system, {"action": found.action, "owner": owner} | ({"id": found.code} if found.code else {})
                               | ({"page": found.page} if found.page > 1 else {}))
    if found.language not in (spoken := systems[system]):
        return WHICH_LANGUAGE.format(system=system, languages=", ".join(spoken), example=replace(found, language=spoken[0]).written(system))
    try:
        request, tests = proposal.read(found.text)
        if not request:
            return "\n\n".join([NO_REQUEST.format(line=found.written(system)), FORM])
        check_request(request)
    except NotUsable as fault:
        return NOT_PROPOSED.format(fault=fault)
    if tests is None:
        return Draft(system, owner, found.language, request)
    return job_orders.Call(system, {"action": "program-propose", "owner": owner, "language": found.language, "text": found.text})


def no_tests(fault: Exception | None) -> str:
    """The answer where the model wrote none that can be used. The text of `NoProgram` speaks to the model."""
    told = NO_ROOM if isinstance(fault, Cut) and fault.how == "length" else NO_BLOCK if isinstance(fault, NoProgram) else fault
    return "\n\n".join([NO_TESTS.format(fault=told), FORM])


def sentences(reply: Mapping[str, Any]) -> str:
    """What the service itself says in a reply."""
    return "\n".join(line for kind, lines in reply.get("parts") or () if kind == "say" for line in lines)


def answer(call: job_orders.Call, reply: Mapping[str, Any]) -> str:
    """The whole answer. What a program or the system wrote stands in a block, under the mark of a read of z/OS at the time `at`."""
    given = reply.get("parts")
    if not given:  # of a connector that is older or newer than this
        return NO_ANSWER.format(system=call.system)
    parts = []
    if at := reply.get("at"):
        parts.append(job_orders.READ_MARK.format(marker=ZOS_OBSERVATION_MARKER, system=bare(call.system), what="programs", at=at))
    if call.ordered and any(kind == "form" for kind, _ in given):
        parts.append(call.ordered)
    for kind, lines in given:
        # Ours are all sentences, and of a form the first line, with which its user sends it again.
        ours = len(lines) if kind == "say" else int(kind == "form")
        parts.append(block(kind, [neutralize_observation_lines(job_orders.told(line, call.system) if n < ours else line) for n, line in enumerate(lines)]))
    return "\n\n".join(parts)


def block(kind: str, lines: Sequence[str]) -> str:
    """Our sentences ("say") as they are; everything else in a code block: a form, data, or a text in the language that `kind` names."""
    return "\n\n".join(lines) if kind == "say" else job_orders.fenced(lines, "text" if kind in ("form", "data") else kind)
