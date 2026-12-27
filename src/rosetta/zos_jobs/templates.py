"""The fixed steps of the jobs: template files with names between @ signs, behind the site's JOB statement (ADR-0027).

A value goes in only in the form of its name below, so JCL comes from a template and the JOB statement only: source text
never enters one, and a finished line never passes column 71. A placeholder that holds libraries stands on a DD line of its own,
which is written once for each library, the later ones without the DD name, and left out when there is none. One that holds tests of
COND, or the lines of an IF statement, stands on a line of its own too, and so does the one for the reports of a dump (`ipcs.LINE`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from rosetta.zos_jobs import ipcs
from rosetta.zos_jobs.form import UNIX_PATH
from rosetta.zos_jobs.jobstatement import JCL_LAST_COLUMN
from rosetta.zos_names import MVS_MEMBER, MVS_QUALIFIER, ZOS_SYSTEM

TEMPLATE_DIR = Path(__file__).with_name("templates")

_DSN = rf"(?=.{{1,44}}\Z){MVS_QUALIFIER}(?:\.{MVS_QUALIFIER})+"
_FORMS: dict[str, re.Pattern[str]] = {name: re.compile(form) for name, form in {
    "ID": r"J[0-9][0-9A-Z][A-Z][0-9A-Z]{4}",
    "WORK": _DSN,
    "PREFIX": _DSN,
    "DUMP": _DSN,
    "VOL": r"[A-Z0-9#$@]{1,6}",
    "LIBRARY": _DSN,
    # Of a run of a program under test (rosetta.coding_loop): what stands between apostrophes holds none, and no ampersand, which would
    # start a symbol.
    "PGM": MVS_MEMBER,
    "PARM": r"[ -%(-~]{0,100}",
    "ARGUMENT": r"[ -%(-~]{0,40}",
    "NONCE": r"[0-9A-F]{16}",
    "SYSNAME": ZOS_SYSTEM,
    # In a text for the z/OS UNIX shell, where none of these characters has a meaning of its own.
    "START": r"[A-Za-z][A-Za-z0-9_]{0,59}",
    "JAVA_SDK": UNIX_PATH,
    "JAVA_DIRECTORY": UNIX_PATH,
}.items()}
_LISTS: dict[str, re.Pattern[str]] = {name: re.compile(_DSN) for name in ("MACLIBS", "STEPLIBS", "MIGLIBS", "PARMLIBS")} | {
    "REPORTS": ipcs.LINE,
    "FAILED": re.compile(rf"\([0-9]{{1,4}},LT,{MVS_MEMBER}\)"),
    "MADE": re.compile(rf"(?:IF \(| {{4}}){MVS_MEMBER}\.RC <= [0-9]{{1,4}}(?: &|\) THEN)"), "ENDIF": re.compile("ENDIF")}
_PLACE_RE = re.compile(r"@([A-Z_]+)@")
FINISHED = "ROSETTA DONE @ID@"
RETURN_CODE_0 = "ROSETTA OK @ID@"  # written by a step that runs only after return code 0
_OTHER_SYSOUT_RE = re.compile(r"\bSYSOUT=(?!\*)")
_JOB_STATEMENT_RE = re.compile(r"//\S* +JOB(?: |$)")

type Values = Mapping[str, str | tuple[str, ...]]


class TemplateError(ValueError):
    """The template file, or a configured value that goes into it, cannot be used. An operator's to correct."""


class JobTemplate:
    """One template file, checked when it is read."""

    def __init__(self, name: str, text: str, needed: tuple[str, ...] = (FINISHED,)) -> None:
        self.name = name
        self.lines = text.rstrip("\n").split("\n")
        if not text.isascii() or any(not line.isprintable() for line in self.lines):
            raise TemplateError(f"{name}: a line holds a tab or a character outside ASCII")
        # The disassembler refuses a module with a copyright text unless this option is given: never ours to give.
        if "COPYRIGHTOK" in re.sub(r"[\s/]", "", text).upper():
            raise TemplateError(f"{name}: COPYRIGHTOK is never given")
        unknown = set(_PLACE_RE.findall(text)) - _FORMS.keys() - _LISTS.keys()
        if unknown or "@" in _PLACE_RE.sub("", text):
            raise TemplateError(f"{name}: a name between @ signs is not one of the known ones")
        for line in needed:
            if line not in self.lines:
                raise TemplateError(f"{name}: the line '{line}' is missing")
        if any(map(_JOB_STATEMENT_RE.match, self.lines)):
            raise TemplateError(f"{name}: the JOB statement is the site's own text and not part of a template")
        if _OTHER_SYSOUT_RE.search(text):
            raise TemplateError(f"{name}: SYSOUT must be *, so that MSGCLASS of the JOB statement is the only output class")

    @classmethod
    def read(cls, path: Path, needed: tuple[str, ...] = (FINISHED,)) -> JobTemplate:
        return cls(path.name, path.read_text(encoding="utf-8"), needed)

    def render(self, values: Values) -> list[str]:
        """The steps' lines. Raises `TemplateError` for a value not in its form and for a line past column 71."""

        def one(match: re.Match[str]) -> str:
            name = match[1]
            value = values.get(name)
            if not isinstance(value, str) or not _FORMS[name].fullmatch(value):
                raise TemplateError(f"{self.name}: the value of @{name}@ is missing or not in its form")
            return value

        lines: list[str] = []
        for line in self.lines:
            listed = next((name for name in _PLACE_RE.findall(line) if name in _LISTS), None)
            if listed is None:
                lines.append(_PLACE_RE.sub(one, line))
                continue
            libraries = values.get(listed, ())
            if isinstance(libraries, str) or not all(_LISTS[listed].fullmatch(name) for name in libraries):
                raise TemplateError(f"{self.name}: a library of @{listed}@ is not in its form")
            for index, library in enumerate(libraries):
                first = line if index == 0 else re.sub(r"^//\S+", lambda dd: "//" + " " * (len(dd[0]) - 2), line)
                lines.append(first.replace(f"@{listed}@", library))
        if any(len(line) > JCL_LAST_COLUMN for line in lines):
            raise TemplateError(f"{self.name}: a line is longer than column {JCL_LAST_COLUMN} with the values given")
        return lines
