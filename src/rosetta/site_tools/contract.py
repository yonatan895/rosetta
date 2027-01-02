# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What a site's tool consists of, and what is wrong with one: tool.yaml, tool.py and cases.yaml (ADR-0036, "The contract").

Every message names the file, the line and the correction, because the reader is mostly a model that writes the next version from it.
A value is read as what the contract says it is, never as what YAML takes it for: `text: 0012` is four characters.

Standard library and PyYAML, Python 3.9: the bastion reads tools with it too. The files are hostile bytes until they are read, so
they are read in a process of their own (child.py)."""

from __future__ import annotations

import ast
import hashlib
import json
import keyword
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Final

CONTRACT: Final = 1
FILES: Final = ("tool.yaml", "tool.py", "cases.yaml")
TOOLS_MAX: Final = 20
LIVE_BYTES: Final = 49_152  # of tool.yaml, tool.py and the receipt together: all tools fit into one ConfigMap
CASES_BYTES: Final = 1 << 20
READS_MAX: Final = 12  # of one call, and of one question
TEXT_MAX: Final = 20_000
ANSWER_MAX: Final = 1 << 19  # characters of one read's answer as JSON; the reads end at 256 KB
CPU_S: Final[Mapping[str, int]] = {"run": 5, "read": 20, "probe": 5}  # of the processor, for a process of each kind (child.py)
MEMORY_MB: Final = 192  # of such a process: four at one time, and the runner beside them, fit into the 1 GiB of the pod
PROBLEMS_MAX: Final = 20
NOW: Final = "%Y-%m-%dT%H:%M:%S"  # reads.now as it is passed on, in UTC
# How the comparison with the site's tools ends (eval/site_tool_qualification.py), by its exit: deploy --qualify takes no other last line for a result.
COMPARED: Final[Mapping[int, tuple[str, ...]]] = {
    0: ("Result: no row is lost",), 1: ("Result: a row is lost", "Result: a row is lost, and the model did not answer everything")}

NAME: Final = re.compile(r"site_[a-z0-9_]{1,27}")
_ARGUMENT: Final = re.compile(r"[a-z][a-z0-9_]{0,30}")
# No underscore: each of our own tools has one in its name, so no description can speak of one. No line end, quote or bracket
# that could close the place where it stands.
_PROSE: Final = re.compile(r"[A-Za-z0-9 .,;:()/'%+=#$@-]+")
_PROSE_TOLD: Final = "letters, digits, spaces and . , ; : ( ) / ' % + = # $ @ -"
_WHOLE: Final = re.compile(r"-?(?:0|[1-9][0-9]{0,8})")
_QUALIFIER: Final = r"[A-Z#$@][A-Z0-9#$@-]{0,7}"
_DATASET: Final = re.compile(rf"(?=[^(]{{1,44}}(?:\(|$)){_QUALIFIER}(?:\.{_QUALIFIER})+")
_MEMBER_NAME: Final = r"[A-Z#$@][A-Z0-9#$@]{0,7}"
_PROJECT_PART: Final = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}"
_NO_STEP_UP: Final = r"(?!(?:.*/)?\.\.?(?:/|\Z))"  # no part of a path is . or ..

# The kinds of an argument that are texts, with how a refusal tells each.
KINDS: Final[Mapping[str, tuple[re.Pattern[str], str]]] = {
    "identifier": (re.compile(r"[A-Za-z0-9_.:-]{1,64}"), "1 to 64 of A-Z a-z 0-9 _ . : -"),
    "mvs_name": (re.compile(_MEMBER_NAME), "a z/OS name of 1 to 8 upper-case characters"),
    "mvs_dataset": (_DATASET, "an upper-case data set name without a member, such as A.B.DATA"),
    "mvs_member": (re.compile(rf"{_DATASET.pattern}\({_MEMBER_NAME}\)"), "a member with its library, such as A.B.JCL(X1)"),
    "job_name": (re.compile(_MEMBER_NAME), "a job name of 1 to 8 upper-case characters"),
    "job_id": (re.compile(r"(?:JOB|STC|TSU)[0-9]{5,7}|[JST][0-9]{7}"), "a job number, such as JOB01234"),
    "system": (re.compile(r"[A-Za-z0-9#$@_-]{1,32}"), "the name of a system"),
    "uss_path": (re.compile(rf"/|(?=.{{1,1023}}\Z){_NO_STEP_UP}(?:/[!#$%()+,.0-9=@A-Z^_a-z{{}}-]+)+"),
                 "an absolute path of z/OS UNIX without a blank or a pattern, such as /etc/profile"),
    "gitlab_project": (re.compile(rf"{_PROJECT_PART}(?:/{_PROJECT_PART}){{1,19}}"), "the path of a GitLab project, such as group/project"),
    "gitlab_path": (re.compile(rf"(?=.{{1,255}}\Z){_NO_STEP_UP}[\w.+@#$%=,~-]+(?:/[\w.+@#$%=,~-]+)*"),
                    "a path in a GitLab project without a blank, such as jcl/PAY.jcl"),
}
ALL_KINDS: Final = (*KINDS, "text", "enum", "integer")
# The forms that an argument of a read can have beside a text of 1 to 64 characters (Read.forms).
_FORMS: Final[Mapping[str, tuple[re.Pattern[str], str]]] = {
    **KINDS,
    "step": (re.compile(rf"{_MEMBER_NAME}(?:\.{_MEMBER_NAME})?"), "a step as STEP or STEP.PROCSTEP"),
    "ref": (re.compile(r"(?!.*\.\.)[A-Za-z0-9_][A-Za-z0-9_./+-]{0,254}"), "a branch, a tag or a commit"),
    "query": (re.compile(r"\S.{0,198}\S"), "2 to 200 printable characters without a blank at either end"),
}
# A request of splunk_explore: its forms, the names in its parts, and a value. Which source and field there are is the gateway's to say.
_SEARCHES: Final = ("rows", "top", "over_time", "seen", "compare", "around")
_IN_PARTS: Final = frozenset({"field", "op", "values", "what", "earliest", "latest"})
_VALUE: Final = re.compile(r"[A-Za-z0-9_.:#$@/=+-](?:[A-Za-z0-9_.:#$@/=+ -]{0,62}[A-Za-z0-9_.:#$@/=+-])?")

MODULES: Final = ("re", "json", "datetime", "calendar", "time", "decimal", "fractions", "math", "statistics", "collections", "itertools",
                  "functools", "operator", "string", "textwrap", "unicodedata", "difflib", "bisect", "heapq", "dataclasses", "enum", "typing",
                  "copy", "struct", "binascii", "base64", "hashlib", "zlib", "csv", "io")
CODECS: Final = ("ascii", "latin-1", "utf-8", "utf-16", "cp1252", "cp1255", "cp037", "cp273", "cp424", "cp500", "cp1026", "cp1140")
# Names that would only fail later, or hide from the reader of tool.py what runs.
_NOT_HERE: Final = {"open": "ask for a read", "input": "take an argument", "exec": "write the code out", "eval": "write the code out",
                    "compile": "write the code out", "__import__": "write an import statement", "breakpoint": "run its cases"}


@dataclass(frozen=True)
class Read:
    """A read that a tool may ask for: `must` and `may` name its arguments, `one_of` those of which at least one is given, `forms`
    those with a form of their own (_FORMS). `rows`: the columns, None where a search names them; the words that one can hold
    stand between "|". `never_empty`: without a row it is the reply for "not there". `never_whole`: it brings the best, not all.
    `empty_is_cut`: that it found nothing proves nothing. `about`: what the names of its fields do not say."""

    must: tuple[str, ...]
    may: tuple[str, ...] = ()
    one_of: tuple[str, ...] = ()
    lines: bool = False
    rows: Mapping[str, str] | None = field(default_factory=dict)
    others: Mapping[str, str] = field(default_factory=dict)
    never_empty: bool = False
    never_whole: bool = False
    empty_is_cut: bool = False
    forms: Mapping[str, str] = field(default_factory=dict)
    on_system: bool = True  # it takes `system`
    most: int = READS_MAX  # of one call
    local: bool = False  # Rosetta has the answer itself and asks no source: it is none of the READS_MAX, and comes whole or not at all
    about: str = ""
    later: tuple[str, ...] = ()  # columns and fields that came after the first release: a recorded read may lack them, a live one not

    @property
    def optional(self) -> tuple[str, ...]:
        return (*self.one_of, *self.may, *(("system",) if self.on_system else ()))

    @property
    def content(self) -> str:
        return "lines" if self.lines else "rows"

    @property
    def fields(self) -> tuple[str, ...]:
        return (self.content, *self.others)


_PAGES: Final = "Not whole while next is a number, nor where the list ends at GitLab's last page that can be asked for (next: None)."
READS: Final[Mapping[str, Read]] = {
    "dataset_read": Read(("dataset",), lines=True),
    "dataset_lines": Read(("dataset",), one_of=("find", "from_line"), rows={"number": "whole", "text": "text", "hit": "flag"}, others={"last": "whole"}),
    "dataset_list": Read(("pattern",), rows={"name": "text", "kind": "text", "on_disk": "flag?"}, never_empty=True),
    "member_list": Read(("library",), ("prefix",), rows={"name": "text", "changed": "text", "lines": "whole?"}),
    "job_status": Read((), ("owner",), ("job_id", "job_name"), never_empty=True,
                       rows={"job_name": "text", "job_id": "text", "status": "text", "completion": "text"}),
    "jes_spool_read": Read(("job_id", "ddname"), lines=True, others={"gap": "whole?"}),
    "splunk_search": Read(("template", "parameters"), rows=None, on_system=False, about="A search that takes a system has it in its parameters."),
    "splunk_explore": Read(("form",), ("filters", "earliest", "latest", "rows", "show", "order", "by", "measure", "min_count", "every_minutes",
                                       "before", "after", "only", "at", "minutes"), ("source", "sources"), rows=None, empty_is_cut=True, on_system=False),
    "uss_read": Read(("path",), ("from_line",), rows={"number": "whole", "text": "text"}, others={"last": "whole", "code_page": "text"},
                     forms={"path": "uss_path"}),
    "uss_list": Read(("path",), rows={"name": "text", "kind": "file|directory|link|pipe|device|socket|other", "size": "whole?", "target": "text"},
                     forms={"path": "uss_path"}),
    # Who calls whom. `why` is "" where the program `to` was read too, so that its own calls are rows. Of a call inside the same module
    # `to` is that program itself, `name` the place in it. A program that a launcher starts is a row of the step with EXEC.
    "zos_program_map": Read((), ("step", "member", "libraries"), ("job", "library"), rows={
        "program": "text", "library": "text", "how": "EXEC|CALL|LINK|XCTL|LOAD|ATTACH|CICS LINK|CICS XCTL|CICS LOAD", "name": "text", "to": "text",
        "to_library": "text", "certain": "flag", "why": "|no_name|run_time|not_found|not_searched|other_library|exec|not_readable|refused|wrong_kind|"
                                                        "not_online|limit|not_asked|unavailable"},
                            forms={"job": "mvs_member", "step": "step", "library": "mvs_dataset", "member": "mvs_name"}, most=2),  # each opens up to 20 programs
    "read_file": Read(("project", "file_path"), ("ref",), lines=True, on_system=False,
                      forms={"project": "gitlab_project", "file_path": "gitlab_path", "ref": "ref"}),
    "list_repository_tree": Read(("project",), ("path", "ref", "start"), rows={"path": "text", "type": "blob|tree|commit"}, others={"next": "whole?"}, about=_PAGES,
                                 never_empty=True, on_system=False, forms={"project": "gitlab_project", "path": "gitlab_path", "ref": "ref"}),
    "search_code": Read(("project", "query"), ("ref", "start"), rows={"path": "text", "first_line": "whole", "text": "text"}, others={"next": "whole?"},
                        about="text: some lines around the match; first_line: the number of the first of them; which of them matches is not said. " + _PAGES,
                        on_system=False, forms={"project": "gitlab_project", "query": "query", "ref": "ref"}),
    "manuals_search": Read(("query",), rows={"document": "text", "page": "text", "heading": "text", "text": "text"}, never_empty=True, never_whole=True,
                           on_system=False, forms={"query": "query"}),
    "site_map": Read((), rows={"kind": "text", "library": "text"}, others={"system": "text", "symbols": "texts"}, local=True),
}
TOLD_MAX: Final = 2000  # characters of `told`
WHY: Final[Mapping[str, str]] = {
    "not_readable": "it does not exist, or the user may not read it",
    "refused": "Rosetta did not send it: a name or a value in it has a wrong form, is not allowed, or is not tried at the moment",
    "wrong_kind": "it is something that this read does not take, such as a library, a directory or data that is no text",
    "not_one": "the name stands for more than one thing, such as two steps of a job",
    "not_online": "it is not on disk, or its entry does not say so",
    "limit": "no read or no time was left, or it is too large",
    "too_wide": "the search would read too many events",
    "unavailable": "the source gave no answer, or none that can be used",
}


@dataclass(frozen=True)
class Problem:
    file: str
    line: int  # 0: the whole file
    text: str

    def __str__(self) -> str:
        return f"{self.file}{f' line {self.line}' if self.line else ''}: {self.text}"


def digest(tool_yaml: bytes, tool_py: bytes) -> str:
    """What stands for the two files that go live. The length keeps a byte from moving from one to the other."""
    return hashlib.sha256(b"%d\n%s%s" % (len(tool_yaml), tool_yaml, tool_py)).hexdigest()


def version(of: str) -> str:
    return of[:12]


def receipt(of: str, release: str) -> bytes:
    """What `deploy` writes beside a tool whose cases passed. It is compared as bytes and never parsed."""
    return json.dumps({"contract": CONTRACT, "digest": of, "release": release}).encode()


def listed(names: Iterable[str], word: str = "and") -> str:
    *first, last = [*names] or ["nothing"]
    return f"{', '.join(first)} {word} {last}" if first else last


def visible(text: str) -> str:
    """A tool's own words for a terminal or a page: what cannot be seen, or would move the line, is a question mark."""
    return "".join(char if char.isprintable() or char == "\n" else "?" for char in text)


def time_of(now: object) -> datetime | None:
    """reads.now from the form in which it is passed on; None when it has another one."""
    try:
        return datetime.strptime(now, NOW).replace(tzinfo=timezone.utc) if isinstance(now, str) else None  # noqa: UP017  (Python 3.9 hosts)
    except ValueError:
        return None


# ---- reads


def request_problem(name: object, given: object) -> str:
    """What is wrong with a read that a tool asks for ("": nothing). Whether its names may be read is the agent's to say."""
    if not isinstance(name, str) or name not in READS:
        return f"there is no read {str(name)[:40]}: it is one of {listed(READS, 'or')}"
    read = READS[name]
    takes = (*read.must, *read.optional)
    if not isinstance(given, dict) or not all(isinstance(key, str) for key in given):
        return f"the arguments of {name} are a dict"
    for key in given:
        if key not in takes:
            return f"{name} has no argument {key[:40]}: it takes {listed(takes)}"
    for key in read.must:
        if key not in given:
            return f"{name} needs {key}"
    if read.one_of and not any(key in given for key in read.one_of):
        return f"{name} needs {listed(read.one_of, 'or')}"
    if name == "job_status" and "job_id" in given and len({"job_name", "owner"} & set(given)):
        return "job_status takes job_id alone, or job_name with or without owner"
    if name == "zos_program_map" and set(given) - {"system"} not in ({"job", "step"}, {"library", "member"}, {"library", "member", "libraries"}):
        return "zos_program_map takes job and step, or library and member with or without libraries"
    if name == "splunk_explore":
        if given["form"] not in _SEARCHES:
            return f"form of {name} is one of {listed(_SEARCHES, 'or')}"
        return next((f"{key} of {name} holds texts of 1 to 64 of A-Z a-z 0-9 _ . : # $ @ / = + - and blank, whole numbers, and lists and dicts of them "
                     f"with {listed(sorted(_IN_PARTS), 'or')}" for key, value in given.items() if not _is_part(value)),
                    "" if len(json.dumps(given)) <= 4000 else f"the request of {name} is longer than 4,000 characters")
    for key, value in given.items():
        if key == "find":
            if not (isinstance(value, list) and 1 <= len(value) <= 3 and all(isinstance(one, str) and 1 <= len(one) <= 64 and one.isprintable() for one in value)):
                return f"find of {name} is a list of 1 to 3 texts of 1 to 64 printable characters"
        elif key == "from_line":
            if type(value) is not int or not 1 <= value < 10**9:
                return f"from_line of {name} is a whole number from 1"
        elif key == "start":
            if type(value) is not int or not 0 <= value < 10**9:
                return f"start of {name} is a whole number from 0"
        elif key == "libraries":
            if not (isinstance(value, list) and 1 <= len(value) <= 8 and all(isinstance(one, str) and _DATASET.fullmatch(one) for one in value)
                    and len(set(value)) == len(value)):
                return f"libraries of {name} is a list of 1 to 8 different load libraries"
        elif key in read.forms:
            shape, told = _FORMS[read.forms[key]]
            if not (isinstance(value, str) and value.isprintable() and shape.fullmatch(value)):
                return f"{key} of {name} is {told}"
        elif key == "parameters":
            if not (isinstance(value, dict) and len(value) <= 20 and all(
                    isinstance(one, str) and len(one) <= 64 and one.isprintable()
                    and (type(its) is int and abs(its) < 10**9 or isinstance(its, str) and len(its) <= 200 and its.isprintable())
                    for one, its in value.items())):
                return f"parameters of {name} is a dict of at most 20 printable texts and whole numbers"
        elif not (isinstance(value, str) and 1 <= len(value) <= 64 and value.isprintable()):
            return f"{key} of {name} is a text of 1 to 64 printable characters"
    if name == "jes_spool_read" and given["ddname"] not in ("JESMSGLG", "JESYSMSG"):
        return "ddname of jes_spool_read is JESMSGLG or JESYSMSG"
    return ""


def reads_max(declared: Iterable[str]) -> int:
    """The most answers that one call of a tool can have, which declares these reads."""
    return READS_MAX + sum(READS[name].most for name in declared if READS[name].local)


def too_many(names: Sequence[str]) -> str:
    """Why a call may not make these reads together, by their names ("": it may)."""
    if (asked := sum(not READS[name].local for name in names)) > READS_MAX:
        return f"a call may make {READS_MAX} reads; with these it would be {asked}"
    return next((f"a call may make {READS[name].most} reads of {name}; with these it would be {names.count(name)}"
                 for name in names if names.count(name) > READS[name].most), "")


def _is_part(value: object, depth: int = 0) -> bool:
    if isinstance(value, str):
        return _VALUE.fullmatch(value) is not None
    if isinstance(value, list) and depth < 4:
        return len(value) <= 16 and all(_is_part(one, depth + 1) for one in value)
    if isinstance(value, dict) and depth < 4:
        return set(value) <= _IN_PARTS and all(_is_part(one, depth + 1) for one in value.values())
    return type(value) is int and abs(value) < 10**15


def key_of(name: str, given: Mapping[str, Any]) -> str:
    """One read and its arguments, the same whatever their order."""
    return json.dumps([name, given], sort_keys=True)


def target_of(name: str, given: Mapping[str, Any]) -> str:
    """The read as a sentence names it."""
    its = [given[key] for key in ("project", "dataset", "pattern", "library", "member", "job", "step", "job_id", "job_name", "template", "form", "source",
                                  "sources", "path", "file_path", "query") if key in given] or [given.get("system", "the system of the question")]
    return f"{name} of {' '.join(', '.join(map(str, one)) if isinstance(one, list) else str(one) for one in its)}"


def not_read(name: str, given: Mapping[str, Any], its: Mapping[str, Any]) -> str:
    """The sentence that ends a call which takes this read for an answer ("": it is one). It repeats nothing of `told`: that comes
    back from the tool's side, or out of a file of cases, and only the agent, which made the read, can say whose words it is."""
    if not its["ok"]:
        return f"{target_of(name, given)} was not read: {WHY[its['why']]}"
    if its["whole"] or its[READS[name].content]:
        return ""
    return target_of(name, given) + (" found nothing, which proves nothing" if READS[name].empty_is_cut else " was cut before anything of it came")


def _is(kind: str, value: object) -> bool:
    if "|" in kind:
        return isinstance(value, str) and value in kind.split("|")
    if kind.endswith("?") and value is None:
        return True
    if kind == "texts":
        return isinstance(value, dict) and all(isinstance(one, str) for pair in value.items() for one in pair)
    return {"text": isinstance(value, str), "whole": type(value) is int, "flag": type(value) is bool}[kind.rstrip("?")]


def _has(names: Iterable[str], wanted: Iterable[str], may_lack: Iterable[str]) -> bool:
    return set(wanted) - set(may_lack) <= set(names) <= set(wanted)


def answer_problem(name: str, answer: object, recorded: bool = False) -> str:
    """What is wrong with the answer of a read, by the contract's table ("": nothing). A read that is not ok has no fields. One that is
    `recorded` in a case may be older than some of its fields."""
    read = READS[name]
    may_lack = read.later if recorded else ()
    if not isinstance(answer, dict) or type(answer.get("ok")) is not bool or type(answer.get("whole")) is not bool:
        return f"{name}: ok and whole are true or false"
    told = answer.get("told", "")
    if not isinstance(told, str) or len(told) > TOLD_MAX or not told.isprintable():
        return f"{name}: told is one line of at most {TOLD_MAX:,} printable characters"
    its = {"ok", "why", "whole", *({"told"} & set(answer))}
    if not answer["ok"]:
        if answer["whole"]:
            return f"{name}: a read that is not ok is not whole"
        if answer.get("why") not in WHY or set(answer) != its:
            return f"{name}: a read that is not ok has why, one of {listed(WHY, 'or')}, and no fields"
        return ""
    if answer.get("why") != "" or not _has(set(answer) - its, read.fields, may_lack):
        return f"{name}: a read that is ok has the fields {listed(read.fields)}"
    for key, kind in read.others.items():
        if key in answer and not _is(kind, answer[key]):
            return f"{name}: {key} is not as the contract has it"
    content = answer[read.content]
    if not isinstance(content, list):
        return f"{name}: {read.content} is a list"
    if read.never_empty and not content:
        return f"{name} without a row is ok: false with why: not_readable, for there is one reply for not found and not permitted"
    if answer["whole"] and (read.never_whole or read.empty_is_cut and not content):
        return f"{name} {'brings the best and never all' if read.never_whole else 'without a row proves nothing'}: write whole: false"
    if read.local and not answer["whole"]:
        return f"{name} comes whole or not at all: take whole out"
    if answer["whole"] and answer.get("next") is not None:
        return f"{name} goes on at next: write whole: false"
    for row in content:
        if read.lines:
            good = isinstance(row, str)
        elif read.rows is None:
            good = isinstance(row, dict) and all(isinstance(one, str) for pair in row.items() for one in pair)
        else:
            good = isinstance(row, dict) and _has(row, read.rows, may_lack) and all(_is(read.rows[key], value) for key, value in row.items())
        if not good:
            return (f"{name}: each of lines is a text" if read.lines else f"{name}: each of rows holds texts by column" if read.rows is None
                    else f"{name}: each of rows holds {listed(read.rows)}")
    return ""


def argument_problem(spec: Mapping[str, Any], value: object) -> str:
    """What is wrong with the value of an argument ("": nothing); `spec` is its entry of the tool's form."""
    kind = spec["kind"]
    if kind == "integer":
        fits = type(value) is int and spec["minimum"] <= value <= spec["maximum"]
        return "" if fits else f"a whole number from {spec['minimum']} to {spec['maximum']}"
    if kind == "enum":
        return "" if value in spec["values"] else f"one of {listed(spec['values'], 'or')}"
    if kind == "text":
        return "" if isinstance(value, str) and 1 <= len(value) <= 64 and value.isprintable() else "1 to 64 printable characters"
    shape, told = KINDS[kind]
    return "" if isinstance(value, str) and shape.fullmatch(value) else told


def arguments_problem(tool: Mapping[str, Any], given: object) -> str:
    wanted = tool["arguments"]
    if not isinstance(given, dict) or given.keys() != wanted.keys():
        return f"the arguments are {listed(wanted)}" if wanted else "the tool takes no arguments"
    return next((f"{name} is {told}" for name, spec in wanted.items() for told in [argument_problem(spec, given[name])] if told), "")


# ---- files


class Unreadable(Exception):
    """A file that nothing more can be said of."""

    def __init__(self, line: int, text: str) -> None:
        super().__init__(text)
        self.line, self.text = line, text


def text_of(data: bytes) -> str:
    """The file's characters. One that a reader cannot see, or that turns the direction of a line, may only stand as an escape:
    what is approved is what is seen."""
    try:
        text = data.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError as error:
        raise Unreadable(data[: error.start].count(b"\n") + 1, "not UTF-8. Save the file as UTF-8") from None
    for place, char in enumerate(text):
        if char not in "\n\t" and (char < " " or char > "~" and unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp")):
            raise Unreadable(text.count("\n", 0, place) + 1, f"the character U+{ord(char):04X} cannot be seen. Write it as an escape, or take it out")
    return text


@dataclass
class Node:
    kind: str  # "mapping", "list" or "scalar"
    line: int
    text: str = ""
    plain: bool = False
    items: list[Node] = field(default_factory=list)

    @property
    def pairs(self) -> list[tuple[Node, Node]]:
        return list(zip(self.items[::2], self.items[1::2]))  # noqa: B905  (Python 3.9 hosts)


def tree(text: str) -> Node:
    """The one document of a file, from the parser's events: nothing in it is expanded or constructed."""
    import yaml

    root: Node | None = None
    open_nodes: list[Node] = []
    try:
        for event in yaml.parse(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
            line = event.start_mark.line + 1
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) or getattr(event, "tag", None):
                raise Unreadable(line, "an anchor, an alias or a tag. Write the value out")
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                if len(open_nodes) == 8:
                    raise Unreadable(line, "nested too deeply. Follow the form in the contract")
                open_nodes.append(Node("mapping" if isinstance(event, yaml.MappingStartEvent) else "list", line))
                continue
            if isinstance(event, yaml.ScalarEvent):
                node = Node("scalar", line, event.value, bool(event.implicit[0]))
            elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                node = open_nodes.pop()
            else:
                continue
            if open_nodes:
                open_nodes[-1].items.append(node)
            elif root is None:
                root = node
            else:
                raise Unreadable(line, "a second document. A file holds one")
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        raise Unreadable(mark.line + 1 if mark else 0, f"not YAML: {str(getattr(error, 'problem', '') or 'it cannot be read')[:120]}. A text with : or # in it needs quotes") from None
    if root is None:
        raise Unreadable(0, "the file is empty")
    return root


class Form:
    """Reads the nodes of one file as what they have to be and collects what is wrong; a wrong value reads as an empty one."""

    def __init__(self, file: str) -> None:
        self.file = file
        self.problems: list[Problem] = []

    def say(self, line: int, text: str) -> None:
        if len(self.problems) < PROBLEMS_MAX:
            self.problems.append(Problem(self.file, line, text))

    def fields(self, node: Node, what: str, must: Sequence[str], may: Sequence[str] = (), free: bool = False) -> dict[str, Node]:
        if node.kind != "mapping":
            self.say(node.line, f"{what} is a mapping with {listed([*must, *may]) if must or may else 'one entry for each name'}")
            return {}
        found: dict[str, Node] = {}
        for key, value in node.pairs:
            if key.kind != "scalar" or not free and key.text not in (*must, *may):
                self.say(key.line, f"{what} has no field {key.text[:40]!r}: it takes {listed([*must, *may])}"
                         + (". A text with a comma in it needs double quotes" if value.kind == "scalar" and not value.text else ""))
            elif key.text in found:
                self.say(key.line, f"{key.text[:40]} stands here twice. Keep one")
            else:
                found[key.text] = value
        for name in must:
            if name not in found:
                self.say(node.line, f"{what} needs {name}")
        return found

    def many(self, node: Node | None, what: str, least: int, most: int) -> list[Node]:
        if node is None:
            return []
        if node.kind != "list" or not least <= len(node.items) <= most:
            self.say(node.line, f"{what} is a list of {least} to {most} entries")
            return []
        return node.items

    def text(self, node: Node | None, what: str, most: int = 10**6) -> str:
        if node is None:
            return ""
        if node.kind != "scalar" or len(node.text) > most:
            self.say(node.line, f"{what} is a text of at most {most:,} characters" + (f"; it has {len(node.text):,}" if node.text else ""))
            return ""
        return node.text

    def whole(self, node: Node | None, what: str, other: str = "") -> int:
        if node is not None and (node.kind != "scalar" or not node.plain or not _WHOLE.fullmatch(node.text)):
            self.say(node.line, f"{what} is a whole number without quotes{other}")
            return 0
        return int(node.text) if node else 0

    def flag(self, node: Node | None, what: str, other: str = "") -> bool:
        if node is not None and (node.kind != "scalar" or not node.plain or node.text not in ("true", "false")):
            self.say(node.line, f"{what} is true or false{other}")
        return node is not None and node.text == "true"

    def value(self, node: Node, what: str, kind: str) -> Any:
        if kind == "texts":
            return {key: self.text(one, key) for key, one in self.fields(node, what, (), free=True).items()}
        other = ", or null" if kind.endswith("?") else ""
        if other and node.kind == "scalar" and node.plain and node.text in ("null", "~", ""):
            return None
        if "|" in kind:
            said = self.text(node, what)
            if not _is(kind, said):
                self.say(node.line, f"{what} is one of {listed([one or repr(one) for one in kind.split('|')], 'or')}")
            return said
        kind = kind.rstrip("?")
        return self.whole(node, what, other) if kind == "whole" else self.flag(node, what, other) if kind == "flag" else self.text(node, what)


def tool_form(text: str, folder: str = "") -> tuple[dict[str, Any], list[Problem]]:
    """tool.yaml as the agent and the runner use it, and what is wrong with it."""
    form = Form(FILES[0])
    try:
        root = tree(text)
    except Unreadable as error:
        form.say(error.line, error.text)
        return {}, form.problems
    top = form.fields(root, "tool.yaml", ("contract", "name", "description", "reads"), ("arguments",))
    if "contract" in top and form.whole(top["contract"], "contract") != CONTRACT:
        form.say(top["contract"].line, f"this release has contract {CONTRACT}. Write contract: {CONTRACT} and follow it")
    name = form.text(top.get("name"), "name")
    if "name" in top and not NAME.fullmatch(name):
        form.say(top["name"].line, "name is site_ and 1 to 27 of a-z, 0-9 and _")
    elif folder and "name" in top and name != folder:
        form.say(top["name"].line, f"name is {name}, but its folder is {folder}. Give both one name")

    def prose(node: Node | None, what: str, most: int) -> str:
        said = form.text(node, what, most)
        if node is not None and node.kind == "scalar" and len(node.text) <= most and not (_PROSE.fullmatch(said) and said.strip() == said):
            form.say(node.line, f"{what} is one line of {_PROSE_TOLD}")
        return said

    told = prose(top.get("description"), "description", 300)
    reads: list[str] = []
    for node in form.many(top.get("reads"), "reads", 1, len(READS)):
        one = form.text(node, "an entry of reads")
        if one not in READS or one in reads:
            form.say(node.line, f"reads names each read once, of {listed(READS)}")
        reads.append(one)
    arguments: dict[str, dict[str, Any]] = {}
    given = form.fields(top["arguments"], "arguments", (), free=True) if "arguments" in top else {}
    if len(given) > 6:
        form.say(top["arguments"].line, f"a tool takes at most 6 arguments; these are {len(given)}")
    for name_, node in given.items():
        if not _ARGUMENT.fullmatch(name_) or keyword.iskeyword(name_) or name_ == "reads":
            form.say(node.line, f"the argument {name_[:40]!r} needs another name: a-z, then a-z, 0-9 and _, no word of Python and not reads")
        kind_node = next((value for key, value in node.pairs if key.text == "kind"), None) if node.kind == "mapping" else None
        kind = kind_node.text if kind_node else ""
        more = {"integer": ("minimum", "maximum"), "enum": ("values",)}.get(kind, ())
        entry = form.fields(node, name_[:40], ("kind", "description", *more))
        if kind_node and kind not in ALL_KINDS:
            form.say(kind_node.line, f"kind is one of {listed(ALL_KINDS, 'or')}")
        spec: dict[str, Any] = {"kind": kind, "description": prose(entry.get("description"), "description", 120)}
        if kind == "integer":
            spec.update({key: form.whole(entry.get(key), key) for key in more})
            if spec["minimum"] > spec["maximum"]:
                form.say(node.line, "minimum is above maximum")
        elif kind == "enum":
            nodes = form.many(entry.get("values"), "values", 1, 20)
            spec["values"] = [form.text(one, "an entry of values") for one in nodes]
            if nodes and (len(set(spec["values"])) < len(nodes) or not all(KINDS["identifier"][0].fullmatch(one) for one in spec["values"])):
                form.say(nodes[0].line, f"values are different names, each {KINDS['identifier'][1]}")
        arguments[name_] = spec
    return {"name": name, "description": told, "reads": reads, "arguments": arguments}, form.problems


def code_problems(text: str, tool: Mapping[str, Any]) -> list[Problem]:
    """What is wrong with tool.py as far as it can be read off. It is no wall: those stand around the process."""
    file, found = FILES[1], []
    try:
        module = ast.parse(text)
    except SyntaxError as error:
        return [Problem(file, error.lineno or 0, f"{error.msg}. This does not parse as Python")]
    except (MemoryError, RecursionError):
        return [Problem(file, 0, "nested too deeply. Write it as shorter statements")]
    for node in ast.walk(module):
        names: list[str] = []
        if not isinstance(node, (ast.stmt, ast.expr)):
            continue
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or "."]
        for name in names:
            if name.split(".")[0] not in MODULES:
                found.append(Problem(file, node.lineno, f"{name} is not in the contract. A tool may import {', '.join(MODULES)}"))
        if isinstance(node, ast.Name) and node.id in _NOT_HERE:
            found.append(Problem(file, node.lineno, f"{node.id} is not in the contract: {_NOT_HERE[node.id]}"))
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "reads" and node.attr in READS and node.attr not in tool["reads"]:
            found.append(Problem(file, node.lineno, f"{node.attr} does not stand under reads in tool.yaml. Add it there"))
    runs = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == "run"]
    wanted = ["reads", *tool["arguments"]]
    if len(runs) != 1:
        found.append(Problem(file, 0, f"it needs one function: def run({', '.join(wanted)})"))
    else:
        its = runs[0].args
        has = [one.arg for one in (*its.posonlyargs, *its.args, *its.kwonlyargs)]
        if its.posonlyargs or its.vararg or its.kwarg or has[:1] != ["reads"] or sorted(has) != sorted(wanted):
            found.append(Problem(file, runs[0].lineno, f"run takes the arguments of tool.yaml by name: def run({', '.join(wanted)})"))
    return sorted(found, key=lambda one: one.line)[:PROBLEMS_MAX]


def cases_form(text: str, tool: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[Problem]]:
    """The cases with their recorded reads: each {line, arguments, reads: {key: answer}, now, question ("": none), must_hold, must_not_hold,
    recorded}, the last one the day of a case that `try` wrote from live data, else empty."""
    form = Form(FILES[2])
    try:
        root = tree(text)
    except Unreadable as error:
        form.say(error.line, error.text)
        return [], form.problems
    cases: list[dict[str, Any]] = []
    for node in form.many(root, "cases.yaml", 1, 20):
        case = form.fields(node, "a case", ("arguments", "reads", "must_hold"), ("must_not_hold", "now", "question", "recorded"))
        given: dict[str, Any] = {}
        for name, value in (form.fields(case["arguments"], "arguments", tuple(tool["arguments"])) if "arguments" in case else {}).items():
            spec = tool["arguments"][name]
            given[name] = form.whole(value, name) if spec["kind"] == "integer" else form.text(value, name)
            told = argument_problem(spec, given[name])
            if told:
                form.say(value.line, f"{name} is {told}")
        reads: dict[str, Any] = {}
        for one in form.many(case.get("reads"), "reads", 0, reads_max(tool["reads"])):
            _recorded(form, one, tool, reads)
        now = form.text(case.get("now"), "now") or "2026-01-01T00:00:00"
        if time_of(now) is None:
            form.say(case["now"].line, "now is a time in UTC, such as 2026-01-28T09:30:00")
        question = form.text(case.get("question"), "question", 300)
        if "question" in case and not (question.strip() and question.isprintable()):
            form.say(case["question"].line, "question is one line: the words in which a user would ask it")
        recorded = form.text(case.get("recorded"), "recorded")
        if recorded and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", recorded):
            form.say(case["recorded"].line, "recorded is the day on which try wrote the case, such as 2026-01-28")
        cases.append({"line": node.line, "arguments": given, "reads": reads, "now": now, "question": question, "recorded": recorded, **{key: [
            form.text(one, f"an entry of {key}", 1000) for one in form.many(case.get(key), key, 1, 20)] for key in ("must_hold", "must_not_hold")}})
        if any(not one.strip() for key in ("must_hold", "must_not_hold") for one in cases[-1][key]):
            form.say(node.line, "an entry of must_hold or must_not_hold is empty: write the words that decide")
    return cases, form.problems


def _recorded(form: Form, node: Node, tool: Mapping[str, Any], reads: dict[str, Any]) -> None:
    """One recorded read, put into `reads` under its key."""
    before = len(form.problems)
    entry = form.fields(node, "a recorded read", ("read", "arguments"), ("gives", "ok", "why", "whole", "told"))
    name = form.text(entry.get("read"), "read")
    if "read" in entry and name not in tool["reads"]:
        form.say(entry["read"].line, f"{name[:40]} does not stand under reads in tool.yaml")
    if len(form.problems) > before:
        return
    read = READS[name]
    given: dict[str, Any] = {}
    for key, value in form.fields(entry["arguments"], "arguments", (), free=True).items():
        if key == "find":
            given[key] = [form.text(one, "an entry of find") for one in form.many(value, "find", 1, 3)]
        elif key == "libraries":
            given[key] = [form.text(one, "an entry of libraries") for one in form.many(value, "libraries", 1, 8)]
        elif key in ("from_line", "start"):
            given[key] = form.whole(value, key)
        elif key == "parameters" or name == "splunk_explore":
            given[key] = _part(form, value, key)
        else:
            given[key] = form.text(value, key)
    told = "" if len(form.problems) > before else request_problem(name, given)
    ok = form.flag(entry["ok"], "ok") if "ok" in entry else True
    answer: dict[str, Any] = {"ok": ok, "why": form.text(entry.get("why"), "why"), "whole": form.flag(entry["whole"], "whole") if "whole" in entry else ok and not read.never_whole,
                              **({"told": form.text(entry["told"], "told")} if "told" in entry else {})}
    if ok and "gives" not in entry:
        told = told or f"a read that is ok needs gives, with {listed(read.fields)}"
    elif not ok and "gives" in entry:
        told = told or "a read that is not ok gives nothing. Take gives out"
    elif ok and entry["gives"].kind == "mapping" and any(key.text in ("ok", "why", "whole", "told") for key, _ in entry["gives"].pairs):
        told = told or "ok, why, whole and told stand beside gives, not in it"
    elif ok:
        gives = form.fields(entry["gives"], "gives", _not_later(read, read.fields), [name for name in read.later if name in read.fields])
        answer.update({key: form.value(gives[key], key, kind) for key, kind in read.others.items() if key in gives})
        if "whole" not in entry and answer.get("next") is not None:
            answer["whole"] = False
        if read.content in gives:
            rows = form.many(gives[read.content], read.content, 0, 10**6)
            answer[read.content] = [form.text(row, "a line") if read.lines else _row(form, row, read) for row in rows]
    if told:
        form.say(node.line, told)
    elif len(form.problems) == before:
        told = answer_problem(name, answer, recorded=True)
        key = key_of(name, given)
        if told or key in reads:
            form.say(node.line, told or "this read stands in the case twice. Keep one")
        reads[key] = answer


def _part(form: Form, node: Node, what: str) -> Any:
    """An argument with parts: a number without quotes is one, every other value is a text."""
    if node.kind == "mapping":
        return {name: _part(form, value, name) for name, value in form.fields(node, what, (), free=True).items()}
    if node.kind == "list":
        return [_part(form, one, what) for one in node.items]
    return int(node.text) if node.plain and _WHOLE.fullmatch(node.text) else form.text(node, what)


def _not_later(read: Read, names: Iterable[str]) -> tuple[str, ...]:
    return tuple(name for name in names if name not in read.later)


def _row(form: Form, node: Node, read: Read) -> dict[str, Any]:
    kinds = read.rows
    if kinds is None:
        return {key: form.text(value, key) for key, value in form.fields(node, "a row", (), free=True).items()}
    return {key: form.value(value, key, kinds[key]) for key, value in form.fields(node, "a row", _not_later(read, kinds), [name for name in read.later if name in kinds]).items()}


def read_files(files: Sequence[bytes], folder: str = "") -> dict[str, Any]:
    """The three files, or the two that go live, as {tool, cases, problems}. Only a set without a problem is to be used."""
    texts, problems = [], []
    live = len(files[0]) + len(files[1]) + len(receipt("0" * 64, "0" * 40))
    if live > LIVE_BYTES:
        problems.append(Problem(FILES[1], 0, f"{FILES[0]} and {FILES[1]} take {live:,} bytes of {LIVE_BYTES:,}. Shorten tool.py or make two tools"))
    if len(files) > 2 and len(files[2]) > CASES_BYTES:
        problems.append(Problem(FILES[2], 0, f"{len(files[2]):,} bytes of {CASES_BYTES:,}. Record smaller reads, or fewer cases"))
    if problems:
        return {"tool": {}, "cases": [], "problems": [[one.file, one.line, one.text] for one in problems]}
    for file, data in zip(FILES, files):  # noqa: B905  (Python 3.9 hosts)
        try:
            texts.append(text_of(data))
        except Unreadable as error:
            problems.append(Problem(file, error.line, error.text))
    tool: dict[str, Any] = {}
    cases: list[dict[str, Any]] = []
    if not problems:
        tool, problems = tool_form(texts[0], folder)
    if not problems:
        problems = code_problems(texts[1], tool)
        if len(files) > 2:
            cases, wrong = cases_form(texts[2], tool)
            problems = [*problems, *wrong]
    return {"tool": tool, "cases": cases, "problems": [[one.file, one.line, one.text] for one in problems]}
