"""The `Language` of a file (ADR-0028): what differs between languages, as far as a file can say it (`zos_jobs/language_form.py`).

A site describes a language of its own this way, and those that need no code of their own are such files too (`languages/*.yaml`). Two kinds
of messages are read here in every language alike, because they are the same in all: those of the binder on a name that it did not find, and
those of Language Environment on a program that is running.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from textwrap import indent
from typing import Any

from rosetta.agent.script_check import check_script
from rosetta.agent.script_repair import repaired
from rosetta.coding_loop.language import IN_OUT, ONCE, PATH, TIME, Language, Left
from rosetta.mcp.backend import UpstreamError
from rosetta.zos_jobs import language_form as form
from rosetta.zos_jobs.binder import binder_errors

type Held = Mapping[str, Any]
type Found = tuple[str, str]  # the line of the program that a message speaks of, or "", and the message

WRONG_MAX, TOLD_MAX = 5, 10  # findings before a job, and messages
_FURTHER = 4  # columns by which the later lines of a message are indented more than its first one
_LINE_MAX = 255  # columns that are told of a line
_CONTROL = r"[ 01+-]?"  # before a message: the sign for the printer. In the listing of a compiler it can be any character
# The last letter of a code says how bad it is. An I tells nothing that went wrong.
_RUN_TIME_RE = re.compile(r".?\s*((?:CEE|IGZ|IBM|EDC|FOR)[0-9]{4}[WESC]\s+\S.*)")
# Where an error was at run time: the name of a program or of its source, that of a function in it, and the number of the line, as far as the
# program has them, and addresses. Those and a relative location differ from one version of a program to the next, though the same is wrong.
_PLACE_RE = re.compile(r" From (?:compile unit|entry point)(?: (?!at entry)(\S+))?(?: at entry point (\S+))?(?:.* at statement ([0-9]+))?.*", re.IGNORECASE)
_LOCATION_RE = re.compile(r" at relative location X'[0-9A-F]+'", re.IGNORECASE)
_ALONE_RE = re.compile(rf"^{form.ALONE}\n(- .*\n(?: .*\n)*)", re.MULTILINE)
# How a source names the programs in it: PROGRAM-ID, whose name can stand in the next line behind a sequence number, a label before PROC, or a
# function with its parameters before a brace. A parameter can have brackets of its own.
_NAMED_RE = re.compile(r"\bPROGRAM-ID\s*\.\s*(?:[0-9]{6}\s*)?['\"]?([\w-]+)|([\w@#$]+)\s*:\s*PROC(?:EDURE)?\b|"
                       r"\b(\w+)\s*\((?:[^()]|\([^()]*\))*\)\s*\{", re.IGNORECASE)
_WORD_RE = re.compile(r"[\w@#$-]+")
_SILENT = "Language Environment wrote no message. That is usual for S322 (its time was over), and for SB37, SD37 and SE37 (a data set was full)."


def described(name: str, held: Held) -> Language:
    """`language_form.Mistake` for a description that cannot be used."""
    form.check(name, held)
    word, copies, tell = held["writes_with"], form.lines(held["copies"]), "\n".join((*form.lines(held["tell"]), ""))
    ours = {"ONCE": ONCE, "DATA": IN_OUT, "TIME": TIME, "PATH": PATH, "COPIES": indent("\n".join(copies), "    "),
            "SAID": f"- What it writes with {word} is not compared. You see its first lines when a shown test fails."}
    return Language(
        name=name, title=held.get("title", name.upper()), tag=name, steps=form.steps(held), makes=form.makes(held),
        start=functools.partial(_start, held), call=_call, fault=functools.partial(_fault, held),
        refused=functools.partial(_refused, held), refused_part=functools.partial(_refused_part, held), ended=functools.partial(_ended, held),
        how=re.sub("^@([A-Z]+)@$", lambda found: ours[found[1]], tell.replace(f"{form.ALONE}\n", "").rstrip("\n"), flags=re.MULTILINE),
        alone=tuple(_ALONE_RE.findall(tell)), beside="\n".join(form.lines(held.get("beside", ""))),
        wrote=f"What is known of its end, and what it wrote with {word}" if "run_time" in held else f"It wrote with {word}, or the system wrote for it",
        copies=copies, errs=form.lines(held["faulty"]) if "faulty" in held else (), use=held.get("use", "").strip(), listing=held.get("listing", ""),
        repair=lambda program: repaired(held.get("form", ""), program).lines)


def _start(held: Held, program: Sequence[str]) -> str:
    """The first way whose `has` the program has, as "PGM PARM", so that a stored version can be started without the file."""
    code = form.codes(held, program)
    ways = form.starts(held)
    way = next((one for one in ways[:-1] if any(form.has(one["has"], line) for line in code)), ways[-1])
    return f"{way['pgm']} {way['parm']}"


def _call(start: str, argument: str) -> tuple[str, str]:
    """A slash beside the argument is written only where the argument has one itself. It keeps the program's part of a PARM and that for
    Language Environment apart, and a PARM without any is the program's."""
    program, _, parameter = start.partition(" ")
    if "/" not in argument:
        parameter = parameter.replace(f"{form.ARGUMENT}/", form.ARGUMENT).replace(f"/{form.ARGUMENT}", form.ARGUMENT)
    return program, parameter.replace(form.ARGUMENT, argument).rstrip()


def _fault(held: Held, program: Sequence[str]) -> str | None:
    check = check_script(held["form"], "\n".join(program)) if "form" in held else None
    wrong = [(one.line, one.text) for one in check.findings] if check else []
    wrong = sorted([*wrong, *form.findings(held, program)], key=lambda one: one[0])[:WRONG_MAX]
    return "The program was not run. " + " ".join(f"Line {number}: {text}" for number, text in wrong) if wrong else None


def _refused(held: Held, left: Left) -> list[str]:
    """What the system said against a program that did not run: the messages that the file names, and those of the binder."""
    found = [*_named(held, left)]
    if "binder" in held:
        uses: dict[str, int] = {}
        for number, line in enumerate(form.codes(held, left.program), 1):
            for word in _WORD_RE.findall(line):
                uses.setdefault(word, number)
                uses.setdefault(_short(word), number)
        for error in binder_errors(left.data_set(held["binder"])):
            found.append((_shown(left.program, uses.get(error.unresolved or "")), f"{error.code} {error.text}"))
    return _told(found)


def _refused_part(held: Held, left: Left) -> list[str]:
    return _told(_named(held, left))


def _named(held: Held, left: Left) -> Iterator[Found]:
    """The messages of every step. One that makes a program ready can end well in spite of them."""
    counted = form.counted(held, left.program)
    for one in held.get("refused", ()):
        line, shared = one.get("line", ""), one["in"] == form.SAID  # the program writes there too
        front = (_CONTROL if shared else ".?") + r"\s*" + (r"(?:[0-9]+\s+)?" if line.startswith(form.LINE) else "")
        starts = functools.partial(form.find, one["messages"], front=front, first=True)
        # What the program writes next is no part of a message.
        for above, begun, text in _messages(left.whole(one["in"]), starts, goes_on=not shared):
            at = form.find(f"{line}*", begun) if line else None
            shown = _shown(left.program, _numbered(counted, at[1])) if at else ""
            # The program's data set has another name in each run, and the same fault must be the same finding.
            yield shown or (above if "above" in one and form.begins(one["above"], text) else ""), text.replace(f"{left.path}.SRC", "SRC")


def _messages(lines: Iterable[str], starts: Callable[[str], tuple[int, str] | None], *, goes_on: bool) -> Iterator[tuple[str, str, str]]:
    """Of each message the line above it, its first line as it stands, and its text from the identifier on, whose column `starts` tells."""
    found: list[tuple[str, int, list[str]]] = []
    before, more = "", False
    for line in map(str.rstrip, lines):
        if line and (at := starts(line)):
            found.append((before.strip(), at[0], [line]))
            more = goes_on
        elif line and (more := more and len(line) - len(line.lstrip()) >= found[-1][1] + _FURTHER):
            found[-1][2].append(line[:_LINE_MAX])
        before = line[:_LINE_MAX]
    for above, column, (first, *others) in found:
        yield above, first[:_LINE_MAX], " ".join(" ".join([first[column:column + _LINE_MAX], *others]).split())


def _numbered(counted: Sequence[int], number: str) -> int | None:
    """The line with a number of the compiler, which may not count every line."""
    return counted[int(number) - 1] if number and 0 < int(number) <= len(counted) else None


def _shown(program: Sequence[str], number: int | None) -> str:
    return f"Line {number}: {program[number - 1].strip()}" if number else ""


def _ended(held: Held, left: Left, code: int | None) -> Sequence[str]:
    """What Language Environment said while the program ran. A program that takes an error for its own to handle can end with any code."""
    if "run_time" not in held:
        return ()
    try:
        said = left.data_set(held["run_time"])
    except UpstreamError:  # then the end is told without it
        return ()
    names = {_short("".join(found)) for found in _NAMED_RE.findall("\n".join(form.codes(held, left.program)))}
    counted, found = form.counted(held, left.program), list[Found]()
    for _, _, whole in _messages(said, _at_run_time, goes_on=True):
        text, shown = _LOCATION_RE.sub("", whole), ""
        if place := _PLACE_RE.search(text):
            text, (unit, entry, number) = text[:place.start()], place.groups("")
            if names & {_short(unit), _short(entry)} or f"{left.path}.SRC'" in unit:
                shown = _shown(left.program, _numbered(counted, number))
            else:
                text += f" That was in {unit or entry}, which is not in this source."
        found.append((shown, text))
    return _told(found) or ([_SILENT] if code is None else ())


def _at_run_time(line: str) -> tuple[int, str] | None:
    found = _RUN_TIME_RE.match(line)
    return (found.start(1), "") if found else None


def _short(name: str) -> str:
    """A name as compilers give it to the outside, unless the site has it otherwise: eight capitals."""
    return name.upper().replace("-", "0").replace("_", "@")[:8]


def _told(found: Iterable[Found]) -> list[str]:
    """Each message once, under its line of the program."""
    messages, told, above = list(dict.fromkeys(found)), [], ""
    for line, text in messages[:TOLD_MAX]:
        told += [line] if line and line != above else []
        told.append(f"  {text}" if line else text)
        above = line
    return told if len(messages) <= TOLD_MAX else [*told, f"Not shown: {len(messages) - TOLD_MAX} more."]
