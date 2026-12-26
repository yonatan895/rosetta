"""What a file must say that describes a language of programs (ADR-0028, docs/deploy.md#site-languages): the one set of rules for the deploy,
which reads the file, and for the service, which works with it. `coding_loop/languages/cobol.yaml` explains each field.

Standard library only, nothing of the package and Python 3.9: the deploy loads this file on the operator's host. A site's file is trusted as
the rest of its settings is. What is refused here is a mistake: with it the job around a program, the proof of its end or the words to the
model would not hold. Which programs and data sets a step may name is the security product's to say.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any

NAME = r"[a-z][a-z0-9]{0,15}"
GO, ARGUMENT, LINE = "@GO@", "@ARGUMENT@", "@LINE@"
SAID = "SAID"  # the data set for what a program writes besides OUT
TOLD = ("ONCE", "DATA", "SAID", "TIME", "PATH")  # sentences of ours in `tell`, each on a line of its own
COPIES = "COPIES"  # there too, where it is wanted: the program in `copies`
ALONE = "@ALONE@"  # a line there, before what holds only for a program without other files
FORMS = ("rexx", "hlasm", "c")  # `agent/script_check.py` judges a text of these
# What the names between @ signs in the steps can become at most, and what the job around a program has already. A test pins these to the
# service's own (`zos_jobs/templates.py`, `coding_loop/templates/`).
LONGEST = {"WORK": 26, "ID": 8, "VOL": 6, "ARGUMENT": 40, "STEPLIBS": 44, "MACLIBS": 44}
STEPS = frozenset(("OWN", "WHERE", "OUT0", "SAID0", "BEGUN", "GO", "AB", "M0", "M4", "M8", "M12", "M16", "M20", "MX", "FIN", "SAIDC", "OUTC"))
DATA_SETS = frozenset(("IN", "OUT", "WHERE", "BEGUN", "RC", "DONE"))
DD_NAMES = ("IN", "OUT", "PATH")
LAST_COLUMN, PARM_MAX, RECORD_MAX = 71, 49, 80
_COND_COLUMN = 64  # leaves room for a digit behind each name in it
_MAKES_MAX = 7  # the last one's COND asks for all others and for the two steps before them, and it holds eight tests

_TEXT, _NUMBER, _MAPPING, _LIST = "a text", "a whole number", "a mapping of fields", "a list"
_FORM, _FORMS, _WAYS = "a form of text", "a form of text, or a list of them", "a mapping of fields, or a list of them"
_TYPES: dict[str, Any] = {_TEXT: str, _NUMBER: int, _MAPPING: dict, _LIST: list, _FORM: str, _FORMS: (str, list), _WAYS: (dict, list)}
_FIELDS = {"title": _TEXT, "writes_with": _TEXT, "form": _TEXT, "steps": _TEXT, "good": _MAPPING, "start": _WAYS, "tell": _TEXT, "use": _TEXT, "beside": _TEXT, "comment": _MAPPING,
           "wrong": _LIST, "refused": _LIST, "uncounted": _FORMS, "binder": _TEXT, "run_time": _TEXT, "listing": _TEXT, "copies": _TEXT, "faulty": _TEXT}
_START = {"has": _FORMS, "pgm": _TEXT, "parm": _TEXT}
_WRONG = {"beyond": _NUMBER, "has": _FORMS, "begins": _FORMS, "first_line": _FORMS}
_REFUSED = {"in": _TEXT, "messages": _FORMS, "line": _FORM, "above": _FORMS}

_PLACE_RE = re.compile(r"@([A-Z]+)@")
_SHORT_RE = re.compile(r"[A-Z#$][A-Z0-9#$]{0,6}")
_STATEMENT_RE = re.compile(r"//(\S*) +(EXEC|DD) +(\S.*)")
_GOES_ON_RE = re.compile(r"// {1,13}(\S.*)")
_OPERANDS_RE = re.compile(r"(?:[^\s']|'[^']*')*")
_OF_THE_RUN_RE = re.compile(r"\bDSN(?:AME)?='?@WORK@\.@ID@\.([^,\s()']*)")
_TEMPORARY_RE = re.compile(r"\bDSN(?:AME)?=&&([^,\s()]*)")
_PART_RE = re.compile(rf"\[[^\]]+\]|{LINE}|.")
_WHOLE_RE = re.compile(r"(?:[^\[\]{}]|\[[^\[\]{}]+\]|\{(?:[^\[\]{}]|\[[^\[\]{}]+\])+\})+")
_MEANS = {"?": ".", " ": " +?", "{": "(?:", "}": ")", LINE: "(?P<line>[0-9]+)"}
_IN_FRONT = r"(?:[0-9].{5})?\s*"  # of the first word of a line: a sequence number and blanks


class Mistake(ValueError):
    """What cannot be used. `place` leads to its field, as in ("wrong", 2, "tell"), and `line` is that of a text which has several."""

    def __init__(self, place: Sequence[str | int], text: str, line: int = 0) -> None:
        super().__init__(f"{'.'.join(map(str, place))}{': ' if place else ''}{text}")
        self.place = tuple(place)
        self.line = line


# What the service takes from a description that was checked

def lines(text: str) -> tuple[str, ...]:
    return tuple(text.rstrip("\n").split("\n"))


def makes(held: Mapping[str, Any]) -> dict[str, int]:
    """The steps that make a program ready, each with the highest return code that is still good."""
    good = held.get("good", {})
    return {name: good.get(name, 0) for _, name, operation, _ in _statements(held["steps"]) if operation == "EXEC"}


def steps(held: Mapping[str, Any]) -> str:
    """The steps as `coding_loop/frame.py` takes them: without comments, and each with a COND, so that none runs after one that failed."""
    good, tests, out = makes(held), ["(0,NE,OWN)", "(0,NE,WHERE)"], []
    for line in held["steps"].splitlines():
        statement = _STATEMENT_RE.fullmatch(line)
        if line == GO:
            out += ["@BEGUN@", GO]
        elif statement and statement[2] == "EXEC":
            operands = _operands(statement[3])
            out += [line[:statement.start(3)] + operands.rstrip(",") + ",", *_cond(tests, "," if operands.endswith(",") else "")]
            tests.append(f"({good[statement[1]]},LT,{statement[1]})")
        elif not line.startswith("//*"):
            out.append(line)
    return "\n".join(out) + "\n"


def _cond(tests: Sequence[str], after: str) -> list[str]:
    """The lines of a COND with these tests."""
    margin = f"//{'':13}"
    out = [f"{margin}COND=("]
    for number, test in enumerate(tests, 1):
        part = test + ("," if number < len(tests) else f"){after}")
        if len(out[-1] + part) > _COND_COLUMN:
            out.append(margin)
        out[-1] += part
    return out


def starts(held: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The ways to start a program, each with its `pgm` and `parm`, and all but the last with `has`. The argument is the PARM, if the steps do
    not have it."""
    return [{"pgm": "PROGRAM", "parm": "" if ARGUMENT in _sent(held) else ARGUMENT, **one} for one in _many(held.get("start", {}))]


def _sent(held: Mapping[str, Any]) -> str:
    """The steps without their comments, which no job has."""
    return "\n".join(line for line in held["steps"].splitlines() if not line.startswith("//*"))


def codes(held: Mapping[str, Any], program: Sequence[str]) -> list[str]:
    """The lines of a program, with blanks where a comment stands."""
    marks = []
    for mark, column in sorted(held.get("comment", {}).items(), key=lambda one: -len(one[0])):  # the chart gives them back in another order
        if mark == "/*":
            marks.append(r"/\*(?s:.*?)(?:\*/|\Z)" if column == "lines" else r"/\*.*?(?:\*/|$)")
        else:
            marks.append(("" if column == "any" else f"(?<=^.{{{column - 1}}})") + re.escape(mark) + ".*")
    comment = re.compile("|".join(marks) or "(?!)", re.MULTILINE)
    text = comment.sub(lambda found: re.sub(".", " ", found[0]), "\n".join(program))
    return [line.rstrip() for line in text.split("\n")]


def counted(held: Mapping[str, Any], program: Sequence[str]) -> list[int]:
    """The numbers of the lines that the compiler counts, in their order."""
    words = [f"{word} " for word in _many(held.get("uncounted", []))]
    return [number for number, line in enumerate(program, 1) if not (words and begins(words, f"{line} "))]


def findings(held: Mapping[str, Any], program: Sequence[str]) -> list[tuple[int, str]]:
    """What `wrong` has against a program: the number of each line, and the sentence."""
    found: list[tuple[int, str]] = []
    code = codes(held, program)
    for rule in held.get("wrong", ()):
        if "beyond" in rule:
            at = [number for number, line in enumerate(code, 1) if len(line) > rule["beyond"]]
        elif "has" in rule:
            at = [number for number, statement in _joined(code) if has(rule["has"], statement)]
        elif "begins" in rule:
            such = {number for number, line in enumerate(program, 1) if begins(rule["begins"], line)}
            at = sorted(number for number in such if number - 1 not in such)  # of lines that follow each other the first
        else:
            at = [1] if begins(rule["first_line"], "".join(program[:1])) else []
        found += [(number, rule["tell"]) for number in at]
    return sorted(found, key=lambda one: one[0])


def _joined(code: Iterable[str]) -> Iterator[tuple[int, str]]:
    """Each statement in one piece, with the number of its first line. A + or - at the end of a line joins it with the next one."""
    first, parts = 0, list[str]()
    for number, line in enumerate(code, 1):
        first = first or number
        parts.append(line.rstrip("+-"))
        if not line.endswith(("+", "-")):
            yield first, "".join(parts)
            first, parts = 0, []


# Forms of text. `?` is one character, `*` any text or none, `[ESU]` or `[0-8]` one of these characters, `{A,B}` one of these texts, and a blank
# one or more of them. Small letters are as capitals. A form that ends with a letter or digit does not match in a longer word; `*` lets it.
#
# The parts between the `*` are looked for one behind the other. One expression for all would begin again at each place where the first part
# stands. A statement can be as long as the program, and nothing else runs in the connector meanwhile.

def has(forms: Any, text: str) -> bool:
    """Whether one of the forms stands anywhere in a text, but not behind the first letters of a word."""
    text = re.sub("  +", " ", text)
    return any(find(form, text, "" if re.match(r"[^\w@#$?\[{]", form) else r"(?<![\w@#$.])") for form in _many(forms))


def begins(forms: Any, line: str) -> bool:
    return find(forms, line, _IN_FRONT, first=True) is not None


def find(forms: Any, text: str, front: str = "", *, first: bool = False) -> tuple[int, str] | None:
    """Where the first of the forms that a text holds begins, and the number for @LINE@ in it. `front` is a regular expression for what stands
    before a form. With `first` both stand at the beginning of the text."""
    for form in _many(forms):
        begun, *others = _parts(form, front)
        found = begun.match(text) if first else begun.search(text)
        at, number = found.start(1) if found else 0, ""
        while found:
            number = found.groupdict().get("line") or number
            if not others:
                return at, number
            found = others.pop(0).search(text, found.end())
    return None


@functools.cache
def _parts(form: str, front: str) -> tuple[re.Pattern[str], ...]:
    """A regular expression for each part of a form. The first group of the first one is where the form begins."""
    parts, inside = ["(" if form.startswith("*") else f"{front}("], False
    for part in _PART_RE.findall(form):
        inside = part == "{" or inside and part != "}"
        if part == "*":
            parts.append("(")
        elif len(part) > 1 and part != LINE:
            parts[-1] += re.sub(r"[\\^]", r"\\\g<0>", part)
        else:
            parts[-1] += "|" if part == "," and inside else _MEANS.get(part) or re.escape(part)
    parts[-1] += r"(?![\w@#$])" if re.search(r"[\w@#$?\]}]$", form) else ""
    return tuple(re.compile(f"{one})", re.IGNORECASE) for one in parts)


def _many(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


# The rules

def check(name: str, held: Mapping[str, Any]) -> None:
    """Raise `Mistake` for the first thing that cannot be used."""
    if re.fullmatch(NAME, name) is None:
        raise Mistake((), "the name of a language is 1 to 16 of a-z and 0-9, with a letter first")
    _fields((), held, _FIELDS, ("writes_with", "steps", "tell", "copies"))
    for field in ("title", "writes_with"):
        if re.fullmatch("[ -~]{1,20}", held.get(field, "-")) is None:
            raise Mistake((field,), "must be one line of at most 20 characters")
    if held.get("form", FORMS[0]) not in FORMS:
        raise Mistake(("form",), f"must be one of: {', '.join(FORMS)}")
    _check_steps(held)
    _check_start(held)
    _check_tell(held)
    for mark, column in held.get("comment", {}).items():
        if not mark.strip() or column not in ("any", *(["lines"] if mark == "/*" else [])) and not (type(column) is int and 0 < column <= RECORD_MAX):
            raise Mistake(("comment", mark), "must be the column in which such a comment begins, or any, and for /* also lines")
    for number, rule in enumerate(held.get("wrong", ()), 1):
        _fields(("wrong", number), rule, {**_WRONG, "tell": _TEXT}, ("tell",))
        if len(_WRONG.keys() & rule.keys()) != 1:
            raise Mistake(("wrong", number), f"needs exactly one of: {', '.join(_WRONG)}")
    _check_refused(held)
    _check_program(held, "copies")
    if "faulty" in held:
        _check_program(held, "faulty")


def _fields(place: tuple[str | int, ...], held: Any, known: Mapping[str, str], needed: Sequence[str] = ()) -> None:
    if not isinstance(held, dict):
        raise Mistake(place, f"must be {_MAPPING}")
    for name in needed:
        if name not in held:
            raise Mistake(place, f"must set {name}")
    for name, value in held.items():
        if name not in known:
            raise Mistake((*place, name), f"is no field here. There are: {', '.join(known)}")
        kind = known[name]
        if isinstance(value, bool) or not isinstance(value, _TYPES[kind]) or value in ("", [], {}):
            raise Mistake((*place, name), f"must be {kind}")
        if kind in (_FORM, _FORMS) and not all(map(_is_form, _many(value))):
            raise Mistake((*place, name), "is no form of text: each [ needs its ], each { its } with no * between them, and a range such as 0-8 its "
                                          "lower end first")


def _is_form(form: Any) -> bool:
    if not isinstance(form, str) or not form.isprintable() or _WHOLE_RE.fullmatch(form) is None:
        return False
    try:
        return bool(_parts(form, ""))
    except re.error:
        return False


def _statements(text: str) -> Iterator[tuple[int, str, str, str]]:
    """Each statement: the number of its line, its name, EXEC or DD, and its operands in one piece. @GO@ is one whose operation it is."""
    left = [(number, line) for number, line in enumerate(text.splitlines(), 1) if not line.startswith("//*")]
    while left:
        number, line = left.pop(0)
        if line == GO:
            yield number, "", GO, ""
            continue
        statement = _STATEMENT_RE.fullmatch(line)
        if statement is None:
            raise Mistake(("steps",), f"only EXEC and DD statements stand here, their data, comments and the line {GO}", number)
        operands, last = _operands(statement[3], number), number
        while operands.endswith(","):
            goes_on = _GOES_ON_RE.fullmatch(left[0][1]) if left else None
            if goes_on is None:
                raise Mistake(("steps",), "this line ends with a comma, so the next one must go on with it, in column 4 to 16", last)
            last = left.pop(0)[0]
            operands += _operands(goes_on[1], last)
        yield number, statement[1], statement[2], operands
        if statement[2] == "DD" and operands.partition(",")[0] == "*":
            while left and left[0][1] not in ("/*", GO) and not left[0][1].startswith("//"):
                left.pop(0)
            if left and left[0][1] == "/*":
                left.pop(0)


def _operands(text: str, number: int = 0) -> str:
    """What stands before the comment of a line."""
    comment = _OPERANDS_RE.sub("", text, count=1)
    if comment.startswith("'"):
        raise Mistake(("steps",), "a text between apostrophes must end in the line in which it begins", number)
    return text[:len(text) - len(comment)]


def _kinds(text: str) -> dict[str, bool]:
    """The last part of the name of each data set of the run that the steps name, and whether that is before @GO@."""
    found: dict[str, bool] = {}
    making = True
    for _, _, operation, operands in _statements(text):
        making = making and operation != GO
        for kind in _OF_THE_RUN_RE.findall(operands):
            found.setdefault(kind, making)
    return found


def _check_steps(held: Mapping[str, Any]) -> None:
    place = ("steps",)
    for number, line in enumerate(held["steps"].splitlines(), 1):
        if line == GO or line.startswith("//*"):
            continue
        if not (line.isascii() and line.isprintable()):
            raise Mistake(place, "a tab or a character outside ASCII stands here", number)
        if line.startswith(ARGUMENT):
            raise Mistake(place, f"{ARGUMENT} cannot begin a line, because one that looks like JCL would end the data. Write a blank before it", number)
        if not LONGEST.keys() >= set(_PLACE_RE.findall(line)) or "@" in _PLACE_RE.sub("", line):
            raise Mistake(place, f"an @ stands only around these names: {', '.join(LONGEST)}. {GO} has a line of its own", number)
        comma = re.fullmatch(r"//\S* +EXEC .*[^,]", line) is not None
        if (long := comma + len(_PLACE_RE.sub(lambda found: "X" * LONGEST[found[1]], line))) > LAST_COLUMN:
            raise Mistake(place, f"with the longest names{' and the comma before its COND' if comma else ''} this line has {long} columns, and "
                                 f"{LAST_COLUMN} are the most", number)
        if re.search(r"\bSYSOUT=(?!\*)", line):
            raise Mistake(place, "SYSOUT must be *, so that MSGCLASS of the JOB statement is the only output class", number)
    names: list[str] = []
    gone = False
    for number, name, operation, operands in _statements(held["steps"]):
        if operation == GO:
            if gone:
                raise Mistake(place, f"{GO} stands here twice", number)
            gone = True
        elif operation == "EXEC":
            _check_step(name, operands, names, gone, number)
            names.append(name)
        elif not names and not gone:
            raise Mistake(place, f"an EXEC statement or the line {GO} must come first", number)
        elif gone and name in DD_NAMES:
            raise Mistake(place, f"the program's step has {', '.join(DD_NAMES)} already", number)
        for one in _OF_THE_RUN_RE.findall(operands) + _TEMPORARY_RE.findall(operands):
            if _SHORT_RE.fullmatch(one) is None:
                raise Mistake(place, "the last part of @WORK@.@ID@.NAME, and the name behind &&, has at most 7 characters", number)
        if DATA_SETS.intersection(_OF_THE_RUN_RE.findall(operands)):
            raise Mistake(place, f"the data sets {', '.join(sorted(DATA_SETS))} of a run belong to the job around the program", number)
    if not gone:
        raise Mistake(place, f"the line {GO} is missing. Before it stand the steps that make a program ready, behind it the DD statements of the "
                             "step that runs it")
    kinds = _kinds(held["steps"])
    if "SRC" not in kinds:
        raise Mistake(place, "no DD statement reads the program, which stands in @WORK@.@ID@.SRC")
    if kinds.get(SAID) is not False:
        raise Mistake(place, f"behind {GO} a DD statement must name @WORK@.@ID@.{SAID}, for what the program writes with {held['writes_with']}")
    for name, most in held.get("good", {}).items():
        if name not in names or type(most) is not int or not 0 <= most <= 4095:
            raise Mistake(("good", name), f"must be a step before {GO}, with the highest return code that is still good")


def _check_step(name: str, operands: str, names: Sequence[str], gone: bool, number: int) -> None:
    if gone:
        raise Mistake(("steps",), f"behind {GO} stand DD statements only: they belong to the one step that runs the program", number)
    if not operands.startswith("PGM="):
        raise Mistake(("steps",), "this step calls a procedure. Write out its steps: the JESJCL of a job that calls it shows them", number)
    if "COND=" in operands:
        raise Mistake(("steps",), "leave COND out: each step gets one, so that none runs after one that failed", number)
    if _SHORT_RE.fullmatch(name) is None or name in STEPS or name in names:
        raise Mistake(("steps",), "a step needs a name of its own, of at most 7 characters, and these are taken: " + ", ".join(sorted(STEPS)), number)
    if len(names) == _MAKES_MAX:
        raise Mistake(("steps",), f"at most {_MAKES_MAX} steps make a program ready: the COND of one more would need more than eight tests", number)


def _check_start(held: Mapping[str, Any]) -> None:
    given = held.get("start", {})
    for number, one in enumerate(_many(given), 1):
        place = ("start", number) if isinstance(given, list) else ("start",)
        _fields(place, one, _START)
        if ("has" in one) is (number == len(_many(given))):
            raise Mistake(place, "every way to start needs has, but the last one, which is for all other programs, has none")
    for number, one in enumerate(starts(held), 1):
        place = ("start", number) if isinstance(given, list) else ("start",)
        if re.fullmatch(r"[A-Z#$@][A-Z0-9#$@]{0,7}", one["pgm"]) is None:
            raise Mistake((*place, "pgm"), "must be the name of a program, in capitals")
        parm = one["parm"]
        if re.fullmatch("[ -%(-~]*", parm) is None or len(parm.replace(ARGUMENT, "X" * LONGEST["ARGUMENT"])) > PARM_MAX:
            raise Mistake((*place, "parm"), f"must be at most {PARM_MAX} characters with an argument of {LONGEST['ARGUMENT']}, without ' and &")
        if ARGUMENT not in parm + _sent(held):
            raise Mistake((*place, "parm"), f"must hold {ARGUMENT}, or the steps must: else the argument of a test is lost")


def _check_tell(held: Mapping[str, Any]) -> None:
    told = lines(held["tell"])
    for number, line in enumerate(told, 1):
        if line == ALONE and not "".join(told[number:number + 1]).startswith("- "):
            raise Mistake(("tell",), f"behind {ALONE} begins, with a hyphen, what holds only for a program without other files", number)
    ours = [found[1] for line in told if line != ALONE and (found := _PLACE_RE.fullmatch(line))]
    if sorted(ours) not in (sorted(TOLD), sorted((*TOLD, COPIES))):
        raise Mistake(("tell",), f"must hold each of these once, on a line of its own: {', '.join(f'@{one}@' for one in TOLD)}. Sentences of ours "
                                 f"take their place. It may hold @{COPIES}@, for the program in copies")


def _check_refused(held: Mapping[str, Any]) -> None:
    kinds = _kinds(held["steps"])
    for number, one in enumerate(held.get("refused", ()), 1):
        place = ("refused", number)
        _fields(place, one, _REFUSED, ("in", "messages"))
        if one["in"] not in kinds:
            raise Mistake((*place, "in"), "must be the last part of a data set @WORK@.@ID@.NAME that the steps write")
        if one.get("line", LINE).count(LINE) != 1:
            raise Mistake((*place, "line"), f"must hold {LINE} once, where the number of the program's line stands")
        _, *others = [(at, operands) for at, _, _, operands in _statements(held["steps"]) if one["in"] in _OF_THE_RUN_RE.findall(operands)]
        for at, operands in others:
            if re.search(r"\bDISP=\(?MOD\b", operands) is None:
                raise Mistake(("steps",), f"what is written here would take the place of the messages that refused looks for in {one['in']}: write "
                                          "DISP=MOD, or give it another name", at)
    for field, making, where in (("binder", True, "before"), ("listing", True, "before"), ("run_time", False, "behind")):
        if field in held and kinds.get(held[field]) is not making:
            raise Mistake((field,), f"must be the last part of a data set @WORK@.@ID@.NAME that is written {where} {GO}")
    if ("refused" in held or "binder" in held) is not ("faulty" in held):
        raise Mistake((), "faulty and refused belong together: a program with a fault shows the self-test that the system's word on it is seen")


def _check_program(held: Mapping[str, Any], field: str) -> None:
    program = lines(held[field])
    for number, line in enumerate(program, 1):
        if not (line.isascii() and line.isprintable()) or len(line) > RECORD_MAX:
            raise Mistake((field,), f"a line of a program has at most {RECORD_MAX} characters of ASCII, without tabs", number)
    for number, text in findings(held, program):
        raise Mistake((field,), f"a rule of your own in wrong refuses this line: {text}", number)
