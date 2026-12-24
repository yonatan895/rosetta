"""The JOB statement of a system's jobs: the site's own text, with a place for the job's name and one for its id (ADR-0027).

Account, class, message class, system, limits: the site writes them and the security product judges them. Checked here is
only that the text is one whole JOB statement, so that nothing but it and comments comes before a template's
steps. The rules are those of MVS JCL Reference, "Format of statements" and "Comment statement".
"""

from __future__ import annotations

import re

from rosetta.zos_names import MVS_MEMBER

JOB_PLACE, ID_PLACE = "@JOB@", "@ID@"
JCL_LAST_COLUMN = 71
_LONGEST = "X2345678"
_FIRST_RE = re.compile(rf"//{JOB_PLACE} +JOB +(?=\S)")
_NEXT_RE = re.compile(r"// {1,13}(?=\S)")  # a continued field starts in column 4 to 16
_MSGCLASS_RE = re.compile(r"(?:^|,)MSGCLASS=[^,\s]")


class JobStatementError(ValueError):
    """The text is not one usable JOB statement. `line` is the number of the line at fault. An operator's to correct."""

    def __init__(self, line: int, text: str) -> None:
        super().__init__(f"job statement, line {line}: {text}")
        self.line = line


def _operands(line: str, start: int, number: int) -> str:
    """The parameter field that starts at `start`: up to the first blank outside apostrophes."""
    quoted = False
    for at in range(start, len(line)):
        if line[at] == "'":
            quoted = not quoted
        elif line[at] == " " and not quoted:
            return line[start:at]
    if quoted:
        raise JobStatementError(number, "a text in apostrophes does not end on this line")
    return line[start:]


def _comment(line: str) -> bool:
    return line.startswith("//*") and not line[3:4].isalpha()


def _refuse_other(line: str, number: int) -> None:
    """Name a line that is no part of a JOB statement by what it is."""
    if line.startswith("//*"):
        text = "'//*' with a letter behind it can be a JES3 control statement; for a comment put a blank there"
    elif line.startswith("/*"):
        text = "a JES2 control statement or a delimiter does not belong here"
    elif not line.startswith("//"):
        text = "a line must start with //"
    elif re.match(r"//\S* +JOB(?: |$)", line):
        text = "there must be one JOB statement only"
    elif line[2:3] == " " and line.strip() != "//":
        text = "the line before does not end with a comma, so this one continues nothing"
    else:
        text = "only the JOB statement and comments belong here, no other statement"
    raise JobStatementError(number, text)


class JobStatement:
    """A checked JOB statement. `render` puts the job's name and id in."""

    def __init__(self, lines: tuple[str, ...]) -> None:
        self._lines = lines

    @classmethod
    def parse(cls, text: str) -> JobStatement:
        lines = tuple(line.rstrip() for line in text.rstrip().split("\n"))
        for number, line in enumerate(lines, 1):
            if not line.isascii() or not line.isprintable():
                raise JobStatementError(number, "a tab or a character outside ASCII")
            longest = line.replace(JOB_PLACE, _LONGEST).replace(ID_PLACE, _LONGEST)
            if len(longest) > JCL_LAST_COLUMN:
                raise JobStatementError(number, f"text past column {JCL_LAST_COLUMN}, with a name of 8 characters in each place")
        first = _FIRST_RE.match(lines[0])
        if first is None:
            raise JobStatementError(1, f"the first line must start with '//{JOB_PLACE} JOB ' and have a parameter")
        field = _operands(lines[0], first.end(), 1)
        for number, line in enumerate(lines[1:], 2):
            if _comment(line):
                continue
            if not field.endswith(","):
                _refuse_other(line, number)
            following = _NEXT_RE.match(line)
            if following is None:
                if line[:3] == "// " and line.strip() != "//":
                    raise JobStatementError(number, "a continued line must go on in column 4 to 16")
                raise JobStatementError(number, "the line before ends with a comma, so this one must continue it: '//', a blank, "
                                                "then the next parameter in column 4 to 16")
            field += _operands(line, following.end(), number)
        last = max(number for number, line in enumerate(lines, 1) if not _comment(line))
        if field.endswith(","):
            raise JobStatementError(last, "it ends with a comma, and no line continues it")
        for place, inside in ((JOB_PLACE, lines[0][: first.end()]), (ID_PLACE, field)):
            places = [number for number, line in enumerate(lines, 1) for _ in range(line.count(place))]
            if len(places) > 1:
                raise JobStatementError(places[1], f"{place} stands there a second time")
            if inside.count(place) != 1:
                raise JobStatementError(places[0] if places else 1, f"{place} is missing from the parameters of the JOB statement")
        if not _MSGCLASS_RE.search(re.sub(r"\([^()]*\)|'[^']*'", "", field)):
            raise JobStatementError(last, "MSGCLASS is missing; without it the system chooses the output class")
        return cls(lines)

    def render(self, job_name: str, job_id: str) -> list[str]:
        if not re.fullmatch(MVS_MEMBER, job_name) or not re.fullmatch(r"[A-Z0-9]{8}", job_id):
            raise ValueError("a job's name or id is not in its form")
        return [line.replace(JOB_PLACE, job_name).replace(ID_PLACE, job_id) for line in self._lines]
