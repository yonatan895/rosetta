"""The statements that a finding refuses, each with the name under which the manuals describe it (ADR-0029)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from rosetta.regexes import MSG_RE

# In these a statement stands in certain columns and begins with what it does. In all others a value can be assigned first.
_COLUMNS = {"hlasm": (0, 71), "jcl": (0, 71), "cobol": (6, 72), "clist": (0, 72)}
_LINE_RE = re.compile(r"(?:\brunning (\w+), )?\bline (\d+)\b", re.IGNORECASE)
_WORD_RE = re.compile(r"[A-Z@#$][\w@#$-]*", re.IGNORECASE)
_ASSIGNED_RE = re.compile(r"[\w.@#$]+ *=(?!=)(.*)")
_CALLED_RE = re.compile(r"([A-Z@#$][\w@#$]*)\(", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Statement:
    text: str
    name: str  # of the operation, macro, command or function, in capital letters; "" where none is seen


def statement(language: str, line: str) -> Statement | None:
    """What a line of a program asks for. None for a comment, and for Java, whose classes stand in no manual here."""
    code = line[slice(*_COLUMNS.get(language, (0, None)))]
    words = code.removeprefix("//").replace("'", " ").replace('"', " ").split()
    if language == "java" or not words or code.lstrip().startswith("/*") or code.startswith(("*", ".*", "//*")):
        return None
    labelled = (language == "hlasm" or code.startswith("//")) and not code.removeprefix("//").startswith(" ")
    if labelled and len(words) > 1 and _WORD_RE.fullmatch(words[1]):
        del words[0]
    if language not in _COLUMNS and (assigned := _ASSIGNED_RE.match(code.strip())):
        found = _CALLED_RE.search(assigned[1])
        name = found[1] if found else ""
    else:
        found = _WORD_RE.match(words[0])
        name = found[0] if found else ""
    return Statement(" ".join(code.split()), name.upper())


def refused(said: Iterable[str], files: Mapping[str, tuple[str, str]], at: str, ours: bool = False) -> list[Statement]:
    """Those that the lines of a finding name by their number, once each, from `files` with the language and the text of each. A line is of the
    file whose name stands above it, or else of `at`. A program can write such words itself, so of what a run left only a line counts that
    also holds the number of a message or the name of the statement; of our own check (`ours`) all do."""
    found: dict[Statement, None] = {}
    for one in said:
        if one.endswith(":") and files.keys() >= set(above := one[:-1].split(", ")):
            at = above[0] if len(above) == 1 else ""
        for ran, number in _LINE_RE.findall(one):
            language, text = files.get(ran) or files.get(at, ("", ""))
            lines = text.split("\n")
            line = statement(language, lines[int(number) - 1]) if 0 < int(number) <= len(lines) else None
            if line and (ours or MSG_RE.search(one) or line.name and line.name in one.upper()):
                found[line] = None
    return list(found)
