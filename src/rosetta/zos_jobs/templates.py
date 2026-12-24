"""The fixed JCL of the jobs: template files with names between @ signs (ADR-0027).

A value goes in only in the form of its name below, so a template is the only place JCL comes from: source text
never enters one, and a finished line never passes column 71. A placeholder that holds libraries stands on a DD line of its own,
which is written once for each library, the later ones without the DD name, and left out when there is none.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from rosetta.zos_names import MVS_MEMBER, MVS_QUALIFIER

JCL_LAST_COLUMN = 71
TEMPLATE_DIR = Path(__file__).with_name("templates")

_DSN = rf"(?=.{{1,44}}\Z){MVS_QUALIFIER}(?:\.{MVS_QUALIFIER})+"
_FORMS: dict[str, re.Pattern[str]] = {name: re.compile(form) for name, form in {
    "ID": r"J[0-9A-Z]{7}",
    "JOB": MVS_MEMBER,
    "SYS": r"[A-Z0-9#$@]{1,8}",
    "WORK": _DSN,
    "VOL": r"[A-Z0-9#$@]{1,6}",
    "ACCT": r"[A-Z0-9#$@-]{0,20}",
    "CLASS": r"[A-Z0-9]{1,8}",
    "MSGCLASS": r"[A-Z0-9]",
    "LIBRARY": _DSN,
}.items()}
_LISTS: dict[str, re.Pattern[str]] = {name: re.compile(_DSN) for name in ("MACLIBS", "STEPLIBS")}
_PLACE_RE = re.compile(r"@([A-Z]+)@")
_FINISHED = "ROSETTA DONE @ID@"

type Values = Mapping[str, str | tuple[str, ...]]


class TemplateError(ValueError):
    """The template file, or a configured value that goes into it, cannot be used. An operator's to correct."""


class Template:
    """One template file, checked when it is read."""

    def __init__(self, name: str, text: str) -> None:
        self.name = name
        self._lines = text.rstrip("\n").split("\n")
        if not text.isascii() or any(not line.isprintable() for line in self._lines):
            raise TemplateError(f"{name}: a line holds a tab or a character outside ASCII")
        # The disassembler refuses a module with a copyright text unless this option is given: never ours to give.
        if "COPYRIGHTOK" in re.sub(r"[\s/]", "", text).upper():
            raise TemplateError(f"{name}: COPYRIGHTOK is never given")
        unknown = set(_PLACE_RE.findall(text)) - _FORMS.keys() - _LISTS.keys()
        if unknown or "@" in _PLACE_RE.sub("", text):
            raise TemplateError(f"{name}: a name between @ signs is not one of the known ones")
        if _FINISHED not in self._lines:
            raise TemplateError(f"{name}: the line '{_FINISHED}' is missing")
        if not self._lines[0].startswith("//@JOB@ JOB "):
            raise TemplateError(f"{name}: the first line must start with '//@JOB@ JOB '")

    @classmethod
    def read(cls, path: Path) -> Template:
        return cls(path.name, path.read_text(encoding="utf-8"))

    def render(self, values: Values) -> list[str]:
        """The job's lines. Raises `TemplateError` for a value not in its form and for a line past column 71."""

        def one(match: re.Match[str]) -> str:
            name = match[1]
            value = values.get(name)
            if not isinstance(value, str) or not _FORMS[name].fullmatch(value):
                raise TemplateError(f"{self.name}: the value of @{name}@ is missing or not in its form")
            return value

        lines: list[str] = []
        for line in self._lines:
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
