# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The C of one program (ADR-0034): the connector sends the masked member that it read for this request to the
decompiler's service and says in its own words what came back. Nothing of the program is kept here."""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import re
import sys
import threading
import time
import urllib.parse
from collections import Counter
from collections.abc import Callable, Mapping
from typing import Any, Final

from rosetta.mcp import bridge, complete_text
from rosetta.program_reader import bounds
from rosetta.program_reader.asked import C_WAIT_S
from rosetta.program_reader.complete import (
    C_ALL,
    C_ONE,
    CHARS_MAX,
    TIME_OVER,
    Complete,
    Place,
    Stop,
    Told,
    Unit,
    carried,
    part_of,
)
from rosetta.tool_names import PROGRAM_TOOL as TOOL

ANSWER_MAX: Final = 4 << 20  # bytes of the service's answer
WAIT_MAX_S: Final = 60  # that the service takes for its own wait
MARGIN_S: Final = 2.0  # of the call's time, for the way there and back
BESIDE_S: Final = 5.0  # of it, for the program reader's instructions of the function
COMPLETE_S: Final = 10.0  # of it, for the C of each function when all of it is asked for
BESIDE_ROOM: Final = 2000  # characters without which these are not begun
FUNCTIONS_MAX: Final = 60  # of one list
NAME_MAX: Final = 128  # a request takes no longer one
MARKS_MAX: Final = 3  # of the marks at a function, which are much alike
# Requests that wait for the service at one time. Each holds a thread of the connector, and the other reads need theirs.
WAITING: Final = threading.BoundedSemaphore(3)

HEAD: Final = ("C of {target}, made by a decompiler from the machine code of {what}. It is not the source: names, types and the order of the statements are the "
               "decompiler's. Compiler: {makers}. Offsets count from the start of the program.")
MODE: Final = "The member does not say its addressing mode, so 31 bits were assumed. In another mode both this C and its check are wrong."
VERDICTS: Final[Mapping[str, str]] = {
    "agrees": "Checked against the machine code: no difference with the inputs that were tried. That is no proof.",
    "partly": "Checked against the machine code in part only{why}. No difference was seen in that part, which is no proof.",
    "differs": "THIS C DIFFERS FROM THE MACHINE CODE{why}. Do not rely on it.",
    "not_checked": "THIS C WAS NOT CHECKED against the machine code{why}. Say so when you use it.",
}
NO_TEXT: Final = "no text: "  # so begins the service's reason where the decompiler gave none
WITHOUT: Final = "no C, the decompiler failed on it"
WORDS: Final[Mapping[str, str]] = {"agrees": "no difference seen", "partly": "checked in part", "differs": "DIFFERS", "not_checked": "not checked"}
REACHED: Final = "{inputs} inputs were tried to the end and reached {reached} of {lines} lines of the C."
ADDRESSES: Final = "Addresses in the C, also in a name such as FUN_{base:08x}, count from {base:X}: take that off for the offset in the program."
AT_LINE: Final = "The difference was seen at line {line}: {text}"
MARKED: Final = "Marked as doubtful by the decompiler, {count} in all: {marks}."
HIDDEN: Final = "{count} bytes of this function are hidden as possible secrets, so its C can be wrong there."
ASTERISKS: Final = "Asterisks can stand for bytes that are hidden as possible secrets."
PLACE: Final = "Function {name}, {length} bytes from offset {begin:X} on, which is {where}."
IN_SECTION: Final = "section {section}, offset {offset:X} in the section"
NO_SECTION: Final = "in no section that is known here"
# The instructions come first: so it was measured, and what is certain then stands before what is doubtful.
BESIDE: Final = "First its instructions as the program reader tells them, with offsets in the section. Its C stands behind them."
ALONE: Final = "Only the C stands here, because {why}. C alone led to more wrong answers in tests than C beside the instructions: say what rests on it alone."
NOT_READABLE: Final = "the program reader does not read this program"
NOT_PLACED: Final = "the program reader knows no section there"
NOT_BESIDE: Final = "there was no time or room for the instructions; show part with offset {begin:X} gives them"
CUT: Final = "This is not everything: the C is longer than can be shown."
COUNTS: Final = "Functions found in the program: {total}; {counts}{so_far}."
FIRST_OF: Final = "of the first {count}, "
SAME_NAME: Final = "{count} functions of the program have this name, and this is one of them. show c with an offset gives another, show c alone lists them."
LIST: Final = "Ask for one of them with show c and its name as function, or an offset inside it (offset, bytes, check, name):"
MORE: Final = "and {count} more"
MISSING: Final = "The decompiler left something out: {why}. So functions of the program can be missing here, and one that is not named is not proved to be absent."
# What the service names as left out, but for the marks. A word that is not known here is told as a pass that broke off.
GAPS: Final[Mapping[str, str]] = {
    "time": "its analysis reached the limit of time",
    "broken_off": "its analysis broke off in part",
    "overlay": "the program has overlays, which it does not read",
    "section": "a section of the program",
    "text": "some of the code or data of the program",
    "relocation": "an address inside the program was not set",
}
MARKS_GAP: Final = "marks"
WRONG_ADDRESS: Final = "For the same reason an address in this C can be wrong."
UNMARKED: Final = "The decompiler did not finish its marks, so a doubtful place can stand in this C without one."
RUNNING: Final = ("The C of {target} is not ready after {seconds} seconds. The decompiler goes on, or takes it up behind another program. Send the same request again "
                  "some minutes later.")
NONE: Final = "There is no C of {target}: {why}."
NAMED: Final = "{function} in {target}"
PLACED: Final = "the function at offset {at:X} in {target}"
INSTEAD: Final = " show place and part give its instructions."
INSTEAD_AT: Final = " show place and part with offset {at:X} give the instructions there."
INSTEAD_OF: Final = " show c alone lists the functions with their offsets, and show part with that offset gives the instructions."
WHY: Final[Mapping[str, str]] = {
    "not_c": "the decompiler found no function in it",
    "damaged": "the decompiler could not work with the program, or with a part of it that can hold what was asked for: that part is damaged, or the decompiler failed on it",
    "too_large": "it is too large for the decompiler, or needs more storage there than one program may take",
    "timeout": "the decompiler did not finish it in the time that one program and one function have",
    "busy": "the decompiler is at work for others; the same request some minutes later may bring it",
    "not_found": "the decompiler knows no function of this name or at this place; show c without either lists them",
}
NO_ANSWER: Final = "the decompiler gave no answer; its operator can see why"
# The complete C, for the reader of the answer. In front of each function stands what is known of it, as a comment.
TITLE: Final = "{target}{one}, C made by a decompiler"
FUNCTIONS_ONLY: Final = "Only functions stand here: data of the program is not listed, and the C can name it without its value."
FUNCTION: Final = "/* {name}, {length} bytes from offset {begin:X} on, {where}. {known} */"
FAILED: Final = "/* {name}, {length} bytes from offset {begin:X} on: the decompiler failed on it, so there is no C. Ask for its instructions by its offset. */"
NO_FUNCTIONS: Final = "The decompiler lists no function of this program."
UNLISTED: Final = "{count} functions that the decompiler counts and does not list"
NOT_MADE: Final = "the C of functions on which the decompiler failed"
LEFT_OUT: Final = "functions that the decompiler may have left out ({why})"
ONE_ANSWER: Final = 400_000  # characters of a function in one answer of the service
OLDER: Final = "the C behind the first 400,000 characters, which the decompiler's older release does not give"
TOO_LONG: Final = "the C behind the first 8,000,000 characters"
FUNCTION_MAX: Final = 8_000_000  # characters of one, which the connector holds for this answer
SHORT: Final = "the rest of names and reasons that the decompiler cuts at 200 characters"
CUT_AT: Final = 200
MORE_MARKS: Final = "some of the doubtful places that the decompiler marks"
NO_MORE: Final = "the decompiler gave no answer for the next function"
STILL: Final = "The decompiler is still checking this program, so some functions stand here unchecked. The same request some minutes later shows the rest of its check."
# What the agent is told beside an answer that holds no C. Without it the list of reads would call this C complete.
NO_C: Final[Mapping[str, Any]] = {"truncated": True, "truncation": "no_c"}


class Masked(dict[str, Any]):
    """What a request for C has once z/OS has answered: the masked member and where in it the C is asked for. The call
    goes on when its session has ended, so no session is held while the decompiler works."""

    def __init__(self, target: str, order: Mapping[str, Any], beside: Callable[[int, int, int, float], dict[str, Any] | None] | None = None,
                 complete: Place | None = None) -> None:
        """`beside`: the program reader's text for a begin, a length, a room and a time, where it reads the program. `complete`: from
        where on the reader of the answer gets all the C that was asked for."""
        super().__init__(content=[], isError=False)
        self.target, self.order, self.beside, self.complete = target, order, beside, complete


class _NoAnswer(Exception):
    """In place of an answer; it holds a word for the log, nothing of the service's."""


def told(config: bridge.FTPConfig, asked: Masked, until: float, *, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """The answer of the call. `until`: when its caller stops waiting. A decompiler that is down or slow costs this
    request its C and no other read anything."""
    began, text = clock(), ""
    shown: Mapping[str, Any] = NO_C
    complete = None
    if not WAITING.acquire(blocking=False):
        none = WHY["busy"]
    else:
        none = ""
        try:
            one = asked.order["function"] or asked.order["at"] is not None
            status, said = _ask(config, asked.order, until, BESIDE_S if asked.beside and one else COMPLETE_S if asked.complete and not one else 0.0, clock)
            if status == 202:
                text = RUNNING.format(target=asked.target, seconds=max(1, int(clock() - began)))
            elif status == 200:
                text, cut = _in_words(asked, said, bridge._spool_budget(config.max_bytes)[0] // 2, until - MARGIN_S, clock)
                # The one wanted did not come, or the decompiler failed on each that the list names.
                if said["function"] is not None or not one and not all(str(f["why"]).startswith(NO_TEXT) for f in said["functions"]):
                    shown = {"truncated": cut}
                    if asked.complete:
                        complete = _complete(config, asked, asked.complete, said, until, clock)
            elif (why := WHY.get(str(said.get("error")))) is not None:
                none = why
            else:
                raise _NoAnswer(f"status {status}")
        except (_NoAnswer, OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError) as exc:
            print(f"mcp bridge: the decompiler gave no answer: {exc if isinstance(exc, _NoAnswer) else type(exc).__name__}", file=sys.stderr, flush=True)
            none = NO_ANSWER
        finally:
            WAITING.release()
    text = text or _none(asked, none)
    return carried({**bridge._tool_result(text, frame_tool=TOOL, frame_target=asked.target), "structuredContent": dict(shown)}, complete)


def _none(asked: Masked, why: str) -> str:
    """Why there is no C of the program, or of the one function wanted, and the way on: its instructions, where the program reader reads it."""
    function, at, target = asked.order["function"], asked.order["at"], asked.target
    what = NAMED.format(function=function, target=target) if function else target if at is None else PLACED.format(at=at, target=target)
    way = "" if not asked.order["read"] else INSTEAD_OF if function else INSTEAD if at is None else INSTEAD_AT.format(at=at)
    return NONE.format(target=what, why=why) + way


def _ask(config: bridge.FTPConfig, order: Mapping[str, Any], until: float, after_s: float, clock: Callable[[], float], wait: bool = True,
         begin: int = 0) -> tuple[int, dict[str, Any]]:
    """`after_s`: of the time, for what follows the answer. `wait`: until the decompiler has it, else what it has now.
    `begin`: the character of a function's C from which on it is given."""
    member, left = base64.b64decode(order["member"]), until - clock()
    query = {"wait": str(min(WAIT_MAX_S, max(0, int(left - MARGIN_S - after_s)))) if wait else "0", **({} if order["at"] is None else {"offset": f"{order['at']:X}"}),
             **({"function": order["function"]} if order["function"] else {}), **({"from": f"{begin:X}"} if begin else {})}
    where = urllib.parse.urlsplit(config.decompiler_url)
    connection = http.client.HTTPConnection(where.hostname or "", where.port or 80, timeout=max(1.0, min(5.0, left)))
    with contextlib.closing(connection):
        connection.connect()
        assert connection.sock is not None
        connection.sock.settimeout(max(1.0, left))
        connection.request("POST", f"/v1/c?{urllib.parse.urlencode(query)}", body=member, headers={
            "Authorization": f"Bearer {config.decompiler_token}", "Content-Type": "application/octet-stream"})
        reply = connection.getresponse()
        body = bytearray()
        while piece := reply.read1(1 << 16):
            body += piece
            if len(body) > ANSWER_MAX or clock() > until:
                raise _NoAnswer("too long")
        said = json.loads(body)
        if not isinstance(said, dict):
            raise _NoAnswer("no object")
        return reply.status, said


def _word(said: object, most: int = 80) -> str:
    """A name or a reason that the service gives, on one line and no longer than this; in the complete text as long as it came."""
    word = re.sub(r"[^ -~]+", " ", str(said)).strip()
    if len(str(said)) == CUT_AT and most <= CUT_AT:
        bounds.lack(SHORT)
    return word[:bounds.most(most)]


def _gaps(said: Mapping[str, Any], text: str, room: int) -> list[str]:
    """What the decompiler did not get through, in our words; [] where the answer is of the whole program."""
    left = list(dict.fromkeys(GAPS.get(gap, GAPS["broken_off"]) for gap in map(str, said["gaps"]) if gap != MARKS_GAP))
    if said["truncated"] is True and not left and int(said["functions_total"]) <= len(said["functions"]) and len(text) <= room:
        left = [GAPS["broken_off"]]  # something is missing, and the answer does not say what
    return left


def _left_out(said: Mapping[str, Any], text: str, room: int) -> list[str]:
    left = _gaps(said, text, room)
    return [*([MISSING.format(why="; ".join(left))] if left else []), *_doubts(said, text)]


def _doubts(said: Mapping[str, Any], text: str) -> list[str]:
    gaps = [str(gap) for gap in said["gaps"]]
    return [*([WRONG_ADDRESS] if text and "relocation" in gaps else []),
            *([UNMARKED] if text and MARKS_GAP in gaps else [])]


def _counts(said: Mapping[str, Any]) -> str:
    counted, functions, in_all = Counter(str(f["verdict"]) for f in said["functions"]), said["functions"], int(said["functions_total"])
    return COUNTS.format(total=in_all, counts=(FIRST_OF.format(count=len(functions)) if len(functions) < in_all else "") + ", ".join(f"{counted[verdict]} {words}" for verdict, words in WORDS.items()),
                         so_far="" if said["state"] == "done" else " so far, and not all have been looked at yet")


def _where(asked: Masked, begin: int) -> tuple[str, int] | None:
    """The section in which a function begins, and its offset there."""
    return next(((str(name) or "without a name", begin - at) for name, at, size in asked.order["sections"] if at <= begin < at + size), None)


def _known(asked: Masked, one: Mapping[str, Any]) -> list[str]:
    """What the check says of the C of one function, and what of it is doubtful."""
    begin, length, line, lines, out = int(one["offset"], 16), int(one["length"]), int(one["line"]), str(one["text"]).split("\n"), []
    out.append(VERDICTS[one["verdict"]].format(why=f": {why}" if (why := _word(one["why"], 200)) else ""))
    if (inputs := int(one["inputs"])) > 0:
        out.append(REACHED.format(inputs=inputs, reached=int(one["lines"][0]), lines=int(one["lines"][1])))
    if 0 < line <= len(lines) and one["verdict"] == "differs":
        out.append(AT_LINE.format(line=line, text=_word(lines[line - 1], 160)))
    if one["marks"]:
        out.append(MARKED.format(count=len(one["marks"]), marks="; ".join(_word(mark, 120) for mark in one["marks"][:bounds.most(MARKS_MAX)])))
        if int(one.get("marks_total", len(one["marks"]))) > len(one["marks"]) or "marks_total" not in one and len(one["marks"]) >= CUT_AT:
            bounds.lack(MORE_MARKS)
    if count := sum(max(0, min(end, begin + length) - max(start, begin)) for start, end in asked.order["hidden"]):
        out.append(HIDDEN.format(count=count))
    elif asked.order["masked"]:
        out.append(ASTERISKS)
    return out


def _complete(config: bridge.FTPConfig, asked: Masked, begin: Place, said: Mapping[str, Any], until: float, clock: Callable[[], float]) -> Complete:
    """The C of the one function that came, or of all that the service lists, from `begin` on, each asked for by its offset: it has their texts by
    now and works on none of them again. What does not come is said, and the next part begins there."""
    alone = said["function"]
    listed = [alone] if alone is not None else sorted(said["functions"], key=lambda f: int(f["offset"], 16))
    title = TITLE.format(target=asked.target, one="" if alone is None else f" function {_word(alone['name'], NAME_MAX)}")
    if not listed:
        return complete_text.screened(title, [NO_FUNCTIONS])
    made_from = complete_text.mark(asked.order["member"].encode("ascii"), str((said["engine"], said["profile"])).encode())
    by_offset = {int(f["offset"], 16): f for f in listed}
    with bounds.all_of_it(until) as making:
        def told(unit: Unit) -> Told:
            f = by_offset[unit.number]
            name, length = _word(f["name"], NAME_MAX).replace("*/", "* /"), int(f["length"])
            if str(f["why"]).startswith(NO_TEXT):
                return Told(FAILED.format(name=name, length=length, begin=unit.number), lacks=(NOT_MADE, *making.lacks()))
            try:
                one = f if alone is not None else _again(config, asked, f, 0, until, clock)
                text = _all_of(config, asked, one, until, clock)
                where = IN_SECTION.format(section=place[0], offset=place[1]) if (place := _where(asked, unit.number)) else NO_SECTION
                heading = FUNCTION.format(name=name, length=length, begin=unit.number, where=where, known=" ".join(_known(asked, one)).replace("*/", "* /"))
                return Told(bridge.screen_zos_text(text).strip("\n"), bridge.screen_zos_text(heading), making.lacks())
            except TimeoutError:
                raise Stop(TIME_OVER) from None
            except (_NoAnswer, OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError) as exc:
                print(f"mcp bridge: the decompiler gave no answer: {exc if isinstance(exc, _NoAnswer) else type(exc).__name__}", file=sys.stderr, flush=True)
                raise Stop(NO_MORE) from None

        units = [Unit(at, f"{_word(f['name'], NAME_MAX)} ({at:X})", int(f["length"])) for at, f in by_offset.items()]
        unlisted, gaps = (int(said["functions_total"]) - len(said["functions"]), _gaps(said, "", CHARS_MAX)) if alone is None else (0, [])
        lacks = [*([UNLISTED.format(count=unlisted)] if unlisted > 0 else []), *([LEFT_OUT.format(why="; ".join(gaps))] if gaps else [])]
        part = part_of(units, C_ONE if alone is not None else C_ALL, "functions", begin, CHARS_MAX, told, made_from, lacks)
    if part is None:
        return complete_text.changed(title)
    head = [part.said, HEAD.format(target=asked.target, what=asked.order["what"], makers=asked.order["makers"]), FUNCTIONS_ONLY, *([MODE] if said["mode_assumed"] is True else []),
            *(_doubts(said, "C") if alone is None else _left_out(said, str(alone["text"]), ONE_ANSWER - 1)), *([] if said["state"] == "done" else [STILL]),
            _counts(said), ADDRESSES.format(base=int(said["base"], 16))]
    return complete_text.screened(title, head, part.text, "c", part.part, str(part.next) if part.next else "", part.lacks)


def _again(config: bridge.FTPConfig, asked: Masked, wanted: Mapping[str, Any], begin: int, until: float, clock: Callable[[], float]) -> Mapping[str, Any]:
    """One function of the program with its C from this character on."""
    if clock() > until - MARGIN_S:
        raise TimeoutError
    status, said = _ask(config, {**asked.order, "at": int(wanted["offset"], 16), "function": ""}, until, 0.0, clock, wait=False, begin=begin)
    one = said.get("function")
    if status != 200 or not isinstance(one, dict) or one["offset"] != wanted["offset"] or begin and one.get("from") != begin:
        raise _NoAnswer(f"status {status}")
    return one


def _all_of(config: bridge.FTPConfig, asked: Masked, one: Mapping[str, Any], until: float, clock: Callable[[], float]) -> str:
    """The C of a function that came, with what one answer does not hold of it. The service says how long it is; one of an older release does not, and cuts it."""
    text = str(one["text"])
    if "chars" not in one:
        if len(text) >= ONE_ANSWER:
            bounds.lack(OLDER)
        return text
    chars = int(one["chars"])
    if chars > FUNCTION_MAX:
        bounds.lack(TOO_LONG)
    while len(text) < min(chars, FUNCTION_MAX):
        more = _again(config, asked, one, len(text), until, clock)
        if int(more["chars"]) != chars or not more["text"]:
            raise _NoAnswer("another text")
        text += str(more["text"])
    return text


def _in_words(asked: Masked, said: Mapping[str, Any], room: int, until: float, clock: Callable[[], float]) -> tuple[str, bool]:
    """The text, and whether it was cut."""
    order, one, functions = asked.order, said["function"], said["functions"]
    head = HEAD.format(target=asked.target, what=order["what"], makers=order["makers"])
    total, in_all = _counts(said), int(said["functions_total"])
    notes = [MODE] if said["mode_assumed"] is True else []
    if one is None:
        lines = [f"{int(f['offset'], 16):>6X} {int(f['length']):>6} {WITHOUT if str(f['why']).startswith(NO_TEXT) else WORDS[f['verdict']]}, {_word(f['name'], NAME_MAX)}" for f in functions[:FUNCTIONS_MAX]]
        more = [MORE.format(count=in_all - len(lines))] if in_all > len(lines) else []
        missing = _left_out(said, "", room)
        return "\n".join([head, *notes, *missing, total, LIST, *lines, *more]), bool(more or missing)
    begin, length, text = int(one["offset"], 16), int(one["length"]), str(one["text"])
    place = _where(asked, begin)
    top = [head, PLACE.format(name=_word(one["name"], NAME_MAX), length=length, begin=begin,
                              where=IN_SECTION.format(section=place[0], offset=place[1]) if place else NO_SECTION)]
    out = []
    if (count := int(one["same_name"])) > 1:
        out.append(SAME_NAME.format(count=count))
    out += _known(asked, one)
    gaps = _left_out(said, text, room)
    out += [*notes, *gaps, total, ADDRESSES.format(base=int(said["base"], 16)), ""]
    left = room - len("\n".join([*top, *out])) - len(ALONE) - len(NOT_BESIDE) - len(CUT) - 4
    out += [text[:left].strip("\n"), *([CUT] if len(text) > left else [])]
    cut = len(text) > left or said["truncated"] is True
    beside, left = None, left - min(len(text), left)
    if asked.beside and place and left >= BESIDE_ROOM:
        beside = asked.beside(begin, length, left, until - clock())
    if beside:
        return "\n".join([*top, BESIDE, "", beside["text"], "", *out]), cut or beside["whole"] is not True
    why = NOT_READABLE if asked.beside is None else NOT_BESIDE.format(begin=begin) if place else NOT_PLACED
    return "\n".join([*top, ALONE.format(why=why), *out]), cut or (asked.beside is not None and place is not None)


def within_s(config: bridge.FTPConfig, given: object) -> float:
    """How long the caller of a request for C waits for its answer: what it says, up to what the agent may wait."""
    most = (config.call_timeout_s or bridge.AGENT_CALL_TIMEOUT_DEFAULT_S) + C_WAIT_S
    return min(most, float(given)) if isinstance(given, int) and not isinstance(given, bool) and given > 0 else most
