"""The JOB statement of a system's jobs: the site's own text, with a place for the job's name and one for its id (ADR-0027).

Behind it may stand the JES3 control statements that say something of the job as a whole. Account, class, message class,
system, limits: the site writes them and the security product judges them. Checked here is only the form, so that
nothing comes before a template's steps that is a step, data, a second job or a command. The rules are those of MVS JCL
Reference, "Format of statements", "Comment statement" and "JES3 control statements".
"""

from __future__ import annotations

import re
from collections.abc import Iterator

# As rosetta/zos_names.py has it, written again because the deploy loads this file alone; a test pins it.
MVS_MEMBER = r"[A-Z#$@][A-Z0-9#$@]{0,7}"
JOB_PLACE, ID_PLACE = "@JOB@", "@ID@"
JCL_LAST_COLUMN = 71
_LONGEST = "X2345678"
_FIRST_RE = re.compile(rf"//{JOB_PLACE} +JOB +(?=\S)")
_NEXT_RE = re.compile(r"// {1,13}(?=\S)")  # a continued field starts in column 4 to 16
# Only the JOB statement names the class of the job's own log: no JES3 statement has a parameter for it.
_MSGCLASS_RE = re.compile(r"(?:^|,)MSGCLASS=[^,\s]")
_COND_RE = re.compile(r"(?:^|,)COND=")
_ALL_MESSAGES_RE = re.compile(r"(?:^|,)MSGLEVEL=\(1,1\)")
# Not ANY, and not those that are left out: -NAME on the JOB statement, /NAME on //*MAIN.
_SYSTEM_RE = re.compile(r"(?:^|,)(?:SYSTEM|SYSAFF|SCHENV)=(?!ANY\b|[-/])")
# On both statements the names are the systems' own: JES3 does not start on a system that it knows by another one.
_SYSTEM_NAMES_RE = re.compile(rf"(?:^|,)SYSTEM=(?!\(?(?:ANY|JGLOBAL|JLOCAL)\b)\(?({MVS_MEMBER}(?:,{MVS_MEMBER})*)(?:\)|,|$)")

_JES3_RE = re.compile(r"//\*([A-Z]+)(?: +|$)")
_JES3_NEXT_RE = re.compile(r"//\*(?=[^\s*])")
_COMMAND_RE = re.compile(r"//\*\*(?!\*|$)")
# The statements that JES3 takes between the JOB statement and the first step, and their last column.
_JES3_COLUMNS = {"MAIN": 72, "FORMAT": 72, "NET": 72, "NETACCT": 72, "OPERATOR": 80}
_DATA = "it brings data of its own, and no step here reads any"
_PROCESS = "it replaces the standard processing of the job, which then may not run or may leave no output"
_JES3_REFUSED = {"DATASET": _DATA, "ENDDATASET": _DATA, "PROCESS": _PROCESS, "ENDPROCESS": _PROCESS,
                 "ROUTE": "it needs a second JOB statement behind it"}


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
    return line.startswith("//*") and not line[3:4].isalpha() and not _COMMAND_RE.match(line)


def _last_column(line: str) -> int:
    statement = _JES3_RE.match(line)
    if statement:
        return _JES3_COLUMNS.get(statement[1], JCL_LAST_COLUMN)
    return 72 if _JES3_NEXT_RE.match(line) else JCL_LAST_COLUMN


def _refuse_other(line: str, number: int) -> None:
    """Name a line that cannot stand here by what it is, and say why."""
    statement = _JES3_RE.match(line)
    if _COMMAND_RE.match(line):
        text = "'//**' starts an operator command, which JES3 takes only before a JOB statement"
    elif statement and statement[1] in _JES3_REFUSED:
        text = f"//*{statement[1]} does not belong here: {_JES3_REFUSED[statement[1]]}"
    elif line.startswith("//*"):
        text = "'//*' with a letter behind it is none of the JES3 statements known here; for a comment put a blank there"
    elif line.startswith("/*"):
        text = "a JES2 control statement or a delimiter does not belong here; JES3 statements start with //*"
    elif not line.startswith("//"):
        text = "a line must start with //"
    elif re.match(r"//\S* +JOB(?: |$)", line):
        text = "there must be one JOB statement only"
    elif line[2:3] == " " and line.strip() != "//":
        text = "the line before does not end with a comma, so this one continues nothing"
    else:
        text = "the steps come from the template, so no other JCL statement belongs here"
    raise JobStatementError(number, text)


class _Jes3Statement:
    """One JES3 statement, which `add` reads line by line while it is `open`."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._text = ""
        self.open = False

    def add(self, line: str, start: int, number: int) -> None:
        part = line[start:] if self._name == "OPERATOR" else _operands(line, start, number)
        if not part:
            raise JobStatementError(number, f"//*{self._name} has no parameter")
        commented = start + len(part) < len(line)
        if commented and len(line) > JCL_LAST_COLUMN:
            raise JobStatementError(number, f"a comment goes past column {JCL_LAST_COLUMN}")
        self._text += part
        self.open = part.endswith(",")
        if not self.open:
            return
        if self._name == "NETACCT":
            raise JobStatementError(number, "//*NETACCT cannot be continued; write a second //*NETACCT")
        if commented:
            raise JobStatementError(number, "a JES3 statement that goes on must end with its comma, without a comment")
        inside = self._inside()
        if (self._name == "NET" and inside not in (None, "RELEASE", "RL")) or (
                self._name == "MAIN" and inside in ("FETCH", "SETUP")):
            raise JobStatementError(number, f"the list of {inside} cannot go on in the next line")

    def _inside(self) -> str | None:
        """The parameter whose parenthesis is open at the end of the text so far."""
        text = re.sub(r"'[^']*'", "", self._text)
        if text.count("(") <= text.count(")"):
            return None
        return re.findall(r"([A-Z]+)=/?\(", text)[-1] if "=" in text else ""


class JobStatement:
    """A checked JOB statement. `render` puts the job's name and id in. `has_cond`: a return code can end its jobs early.
    `names_system`: it says which system its jobs run on, itself or with //*MAIN. `systems`: the names in SYSTEM=, if that is how.
    `all_messages`: their log has the return code of each step."""

    def __init__(self, lines: tuple[str, ...], operands: str, field: str) -> None:
        """`field`: the parameters of the JOB statement. `operands`: the same without what stands in lists and in apostrophes."""
        self._lines = lines
        self._all_messages = _ALL_MESSAGES_RE.search(field) is not None
        self.has_cond = _COND_RE.search(operands) is not None
        on_main = ",".join(text.rstrip(",") for _, text in self._main())
        self.names_system = any(_SYSTEM_RE.search(text) for text in (operands, on_main))
        # With one of the two on the JOB statement JES3 passes over the one on //*MAIN (JCL Reference, //*MAIN statement, SYSTEM).
        on_job = re.search(r"(?:^|,)(?:SYSTEM|SYSAFF)=", operands) is not None
        found = _SYSTEM_NAMES_RE.search(re.sub(r"'[^']*'", "", field) if on_job else on_main)
        self.systems = tuple(found[1].split(",")) if found else ()

    @classmethod
    def parse(cls, text: str) -> JobStatement:
        lines = tuple(line.rstrip() for line in text.rstrip().split("\n"))
        for number, line in enumerate(lines, 1):
            if not line.isascii() or not line.isprintable():
                raise JobStatementError(number, "a tab or a character outside ASCII")
            longest = line.replace(JOB_PLACE, _LONGEST).replace(ID_PLACE, _LONGEST)
            if len(longest) > (column := _last_column(line)):
                raise JobStatementError(number, f"text past column {column}, with a name of 8 characters in each place")
        first = _FIRST_RE.match(lines[0])
        if first is None:
            raise JobStatementError(1, f"the first line must start with '//{JOB_PLACE} JOB ' and have a parameter")
        field = _operands(lines[0], first.end(), 1)
        last = 1  # the last line of the JOB statement
        jes3: _Jes3Statement | None = None
        for number, line in enumerate(lines[1:], 2):
            if jes3 is not None and jes3.open:
                following = _JES3_NEXT_RE.match(line)
                begun = _JES3_RE.match(line)
                if following is None or (begun and begun[1] in {*_JES3_COLUMNS, *_JES3_REFUSED}):
                    raise JobStatementError(number, "the line before ends with a comma, so this one must continue it: '//*', then "
                                                    "the next parameter in column 4")
                jes3.add(line, following.end(), number)
            elif _comment(line):
                continue
            elif field.endswith(","):
                if line.startswith("//*"):
                    raise JobStatementError(number, "JES3 ignores its statements between the lines of the JOB statement; put them "
                                                    "behind it")
                field += cls._continued(line, number)
                last = number
            else:
                statement = _JES3_RE.match(line)
                if statement is None or statement[1] not in _JES3_COLUMNS:
                    _refuse_other(line, number)
                else:
                    jes3 = _Jes3Statement(statement[1])
                    jes3.add(line, statement.end(), number)
        if field.endswith(","):
            raise JobStatementError(last, "it ends with a comma, and no line continues it")
        if jes3 is not None and jes3.open:
            raise JobStatementError(len(lines), "it ends with a comma, and no line continues it")
        for place, inside in ((JOB_PLACE, lines[0][: first.end()]), (ID_PLACE, field)):
            places = [number for number, line in enumerate(lines, 1) for _ in range(line.count(place))]
            if len(places) > 1:
                raise JobStatementError(places[1], f"{place} stands there a second time")
            if inside.count(place) != 1:
                raise JobStatementError(places[0] if places else 1, f"{place} is missing from the parameters of the JOB statement")
        names = re.sub(r"\((-?)[^()]*\)|'[^']*'", r"\1", field)  # of a list only the sign that leaves out what is in it
        if not _MSGCLASS_RE.search(names):
            raise JobStatementError(last, "MSGCLASS is missing; without it the system chooses the output class")
        return cls(lines, names, field)

    @staticmethod
    def _continued(line: str, number: int) -> str:
        following = _NEXT_RE.match(line)
        if following is not None:
            return _operands(line, following.end(), number)
        if line[:3] == "// " and line.strip() != "//":
            raise JobStatementError(number, "a continued line must go on in column 4 to 16")
        raise JobStatementError(number, "the line before ends with a comma, so this one must continue it: '//', a blank, "
                                        "then the next parameter in column 4 to 16")

    def _main(self) -> Iterator[tuple[int, str]]:
        """The parameters on each line of the //*MAIN statements, with the line's number."""
        in_main = False
        for number, line in enumerate(self._lines, 1):
            if in_main:  # the line before ended with a comma, and the checked statement goes on here
                operands = line[3:].split(" ")[0]
            elif line.startswith("//*MAIN "):
                operands = line.removeprefix("//*MAIN").split()[0]
            else:
                continue
            in_main = operands.endswith(",")
            yield number, operands

    def require_one_run(self, *, spool: bool) -> None:
        """What the job of a program under test needs besides (ADR-0028): no return code ends it before its result is written down, and it
        is not started again after a system failure. JES3 starts a job again unless its //*MAIN statement or its class says otherwise (JCL
        Reference, //*MAIN statement, FAILURE), and the class cannot be seen here. For JES2 the line is a comment, and the class decides.
        On the spool the return codes are read from the job's log. The system writes them there after every end only when it is asked to:
        without them the program's own lines would be all that stands there."""
        if self.has_cond:
            raise JobStatementError(self._line_with("COND="), "COND on the JOB statement would end a run before its result is written down")
        if spool and not self._all_messages:
            raise JobStatementError(self._line_with("MSGLEVEL="), "the return code of a program under test is read from the job's log, and is there "
                                                                 "for certain only with MSGLEVEL=(1,1)")
        found = [(number, value) for number, operands in self._main()
                 for value in re.findall(r"(?:^|,)FAILURE=([A-Z]+)", operands)]
        if [value for _, value in found] != ["CANCEL"]:
            raise JobStatementError(found[-1][0] if found else len(self._lines),
                                    "a program under test must not be started again after a system failure: put one line "
                                    "//*MAIN FAILURE=CANCEL behind the JOB statement. JES3 reads it; for JES2 it is a comment, and the "
                                    "job class must say it")

    def _line_with(self, parameter: str) -> int:
        return next((number for number, line in enumerate(self._lines, 1) if parameter in line and not line.startswith("//*")), 1)

    def render(self, job_name: str, job_id: str) -> list[str]:
        if not re.fullmatch(MVS_MEMBER, job_name) or not re.fullmatch(r"[A-Z0-9]{8}", job_id):
            raise ValueError("a job's name or id is not in its form")
        return [line.replace(JOB_PLACE, job_name).replace(ID_PLACE, job_id) for line in self._lines]
