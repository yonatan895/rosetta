"""The job around a program (ADR-0028).

For each way to prove the end of a run there is one frame of steps, the same for every language. It finds out which system it is on, makes
the data sets for the output, and writes down that the program begins and what it left. It has a place for the steps of a language that make
a program ready (`@MAKE@`) and one for those that run it (`@RUN@`). A step of the frame behind the first place runs only when that
went well, so what is wrong with a step of the frame is corrected once. That stands in its COND (`@FAILED@`). A COND holds eight tests, and those of
the frame need six. So of more than two steps no COND asks, and one IF statement does for all (`@MADE@`).

A language's own file has both, with the line `@BEGUN@` between them. A program that is one step names `@GO@` and goes on with its own DD
statements. The line `//*PROGRAM` stands for the lines of a program that is steps itself.

A run can have several files. Each is made ready by the steps of its language, which get the file's number behind their names and behind those of
their data sets, and it stands under its own name in one of three libraries of the run. The languages know nothing of that: each writes its
steps for one file.

The program's step, or one before it, needs the run's `SRC` or `IN`. So a job that still waits when both are deleted does not come to the program.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from rosetta.coding_loop.language import Language
from rosetta.zos_jobs.templates import JobTemplate, TemplateError

OWN_STEPS = "//*PROGRAM"
ONE = "PROGRAM"  # the name of a program that is the only file of its run
FILES_MAX = 9  # the number of a file is one digit
_IN_COND_MAX = 2
_DIR = Path(__file__).with_name("templates")
_GO, _LIBRARIES, _SYMBOLS = ((_DIR / name).read_text(encoding="utf-8") for name in ("go.jcl", "libraries.jcl", "symbols.jcl"))
# The libraries of a run with several files. Each has the name of the DD statement by which a step finds the programs in it.
_LIBRARY = ("SYSEXEC", "SYSPROC", _MODULES := "STEPLIB")
_CALLED = "SYSLIB"  # by which the binder finds what a program calls
_OF_ALL = ("IN", "OUT", "SAID")  # data sets that a run has once
_STEP_RE = re.compile(r"^//(\S+) +EXEC\b", re.MULTILINE)
_PIECE_RE = re.compile(r"^//(\S*) +DD (?:.*,\n// +)*.*\n|^.*\n", re.MULTILINE)  # a DD statement, or another line
_DATA_SET_RE = re.compile(r"(@WORK@\.@ID@\.|&&)([A-Z#$][A-Z0-9#$]*)")
_MEMBER_RE = re.compile(rf"{_DATA_SET_RE.pattern}\({ONE}\)")
_SAID0_RE = re.compile(r"^//SAID0 .*?(?=^@MAKE@$)", re.MULTILINE | re.DOTALL)


def steps_of(jcl: str) -> tuple[str, ...]:
    """The names of the steps, in their order."""
    return tuple(_STEP_RE.findall(jcl))


def went_well(makes: Mapping[str, int]) -> dict[str, tuple[str, ...]]:
    """What goes into a frame to ask whether each step that makes a program ready ended with its highest good code or less."""
    if len(makes) <= _IN_COND_MAX:
        return {"FAILED": tuple(f"({most},LT,{step})" for step, most in makes.items()), "MADE": (), "ENDIF": ()}
    tests = " &\n    ".join(f"{step}.RC <= {most}" for step, most in makes.items())
    return {"FAILED": (), "MADE": tuple(f"IF ({tests}) THEN".split("\n")), "ENDIF": ("ENDIF",)}


def library_of(language: Language) -> str | None:
    """The library in which other files of a run find a program in this language: the DD statement by which its own step finds the member
    that was made. None: they cannot, so it is the one that is started."""
    return next((name for name, dd in _dds(_run_part(language)).items() if name in _LIBRARY and _made(language) in _DATA_SET_RE.findall(dd)), None)


@dataclass(frozen=True, slots=True)
class File:
    """One file of a run, under the name by which another one of it is started."""

    name: str
    language: Language
    program: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Layout:
    """The whole job for the files of a run, the last of which is started."""

    template: JobTemplate
    makes: Mapping[str, int]  # the steps that make the files ready, each with the highest return code that is still good
    around: frozenset[str]  # the names of all steps that are not the program's
    # For each file: what stands in the run for the last part of a data set's name in the steps of its language, where that is another one.
    # After // it is the name of a DD statement in steps of the program itself.
    kinds: tuple[Mapping[str, str], ...]
    own_steps: bool  # the program is steps itself, which say what they need


def _make_part(language: Language) -> str:
    return language.steps.partition("@BEGUN@\n")[0]


def _run_part(language: Language) -> str:
    return language.steps.partition("@BEGUN@\n")[2]


def _made(language: Language) -> tuple[str, str] | None:
    """The library in which the steps of a language put the program that they made ready, as they name it."""
    found = _MEMBER_RE.search(_make_part(language))
    return (found[1], found[2]) if found else None


def _dds(steps: str) -> dict[str, str]:
    """The DD statements by their names, each with the lines that belong to it: more data sets, or in-stream data."""
    found: dict[str, str] = {}
    name = ""
    for line in steps.splitlines(keepends=True):
        name = begun[1] if (begun := re.match(r"//(\S+) +DD ", line)) else name
        if name:
            found[name] = found.get(name, "") + line
    return found


def _unnamed(dd: str) -> list[str]:
    """The lines of a DD statement as they stand behind another one."""
    return re.sub(r"\A//\S+", lambda name: f"{'//':<{len(name[0])}}", dd).splitlines(keepends=True)


def _of_file(steps: str, language: Language, n: int, name: str) -> str:
    """Steps of a language for the file with this number, which stands under this name in a library of the run."""
    for step in map(re.escape, language.makes):
        steps = re.sub(rf"^//{step}(?: (?= +EXEC\b)|(?= EXEC\b))", lambda label: f"{label[0].rstrip()}{n}", steps, flags=re.MULTILINE)
        steps = re.sub(rf"(?<=,){step}(?=\))|(?<=\*\.){step}(?=\.)|(?<![\w.]){step}(?=\.(?:RC|RUN|ABEND)\b)", lambda asked: f"{asked[0]}{n}", steps)
    library = library_of(language)

    def fitted(piece: re.Match[str]) -> str:
        sets = _DATA_SET_RE.findall(piece[0])
        if library and piece[1] is not None and _made(language) in sets:
            disposition, member = ("OLD", f"({name})") if _MEMBER_RE.search(piece[0]) else ("SHR", "")
            return _library_dd(piece[1], library, disposition, member)
        # In data, && is no data set.
        return _DATA_SET_RE.sub(lambda one: one[0] if one[2] in _OF_ALL or one[1] == "&&" and piece[1] is None else f"{one[0]}{n}", piece[0])
    return _PIECE_RE.sub(fitted, steps)


def _library_dd(name: str, library: str, disposition: str = "SHR", member: str = "") -> str:
    return f"//{name:<8} DD DISP={disposition},\n//         DSN=@WORK@.@ID@.{library}{member}\n"


def _bound(steps: str) -> str:
    """The binder also finds the modules of the run by which a program calls another file without looking for it at run time."""
    first, *others = re.split(r"(?m)^(?=//\S+ +EXEC\b)", steps)
    for at, step in enumerate(others):
        if f"@WORK@.@ID@.{_MODULES}(" in step:
            ours, dd = _library_dd(_CALLED, _MODULES), _dds(step).get(_CALLED)
            others[at] = step.replace(dd, ours + "".join(_unnamed(dd))) if dd else step + ours
    return first + "".join(others)


class Frame:
    def __init__(self, name: str, text: str, needed: tuple[str, ...] = ()) -> None:
        self.name, self._text, self._needed = name, text, needed
        self.steps, self.last = frozenset(steps_of(text)), steps_of(text)[-1]

    @classmethod
    def read(cls, name: str, needed: tuple[str, ...]) -> Frame:
        return cls(name, (_DIR / name).read_text(encoding="utf-8"), needed)

    def around(self, language: Language) -> JobTemplate:
        """The whole job for a language."""
        make, begun, run = language.steps.partition("@BEGUN@\n")
        if not begun or steps_of(make) != tuple(language.makes) or self.steps.intersection(steps_of(language.steps)):
            raise TemplateError(f"the steps of {language.name} are not those of its record, or have a name of {self.name}")
        return self._filled(language.name, make, run, language.region)

    def _filled(self, what: str, make: str, run: str, region: str) -> JobTemplate:
        text = self._text.replace("@MAKE@\n", make).replace("@RUN@\n", run).replace("@GO@\n", _GO.replace("@REGION@", region))
        return JobTemplate(f"{self.name} with {what}", text, self._needed)

    def layout(self, files: Sequence[File]) -> Layout:
        """The job for these files. One file has the job of its language, and its name does not stand in it."""
        *others, last = files
        started = last.language
        own_steps = OWN_STEPS in started.steps
        if not others:
            return Layout(self.around(started), started.makes, self.steps | started.makes.keys(), ({},), own_steps)
        if len(files) > FILES_MAX or any(library_of(one.language) is None for one in others):
            raise TemplateError(f"a run has at most {FILES_MAX} files, and all but the started one stand in a library")
        run = _of_file(_run_part(started), started, len(files), last.name)
        run = _SYMBOLS + run if own_steps else re.sub(rf"\b{ONE}\b", last.name, run)
        dds = _dds(run)
        begins = run[:run.index(next(iter(dds.values())))] if dds else run
        # A language's DD statements stand once in the step GO, with the number of its last file. Of two with one name the first stands, and what
        # both programs write by it goes to its data set.
        number = {one.language.name: n for n, one in enumerate(files, 1)}
        said, shared = {started.name: "SAID"}, dict[str, dict[str, str]]()
        for language in {one.language.name: one.language for one in others if one.language.name != started.name}.values():
            n = number[language.name]
            for dd, own in _dds(_run_part(language)).items():
                if own_steps:
                    said |= {language.name: f"//{dd}"} if ".SAID" in own else {}
                elif ONE not in own or dd in _LIBRARY:  # else it starts a program, and one is started already
                    text = _of_file(own, language, n, "").replace(".SAID", f".SAID{n}")
                    if dd not in dds:
                        dds[dd] = text
                    elif dd in _LIBRARY:
                        dds[dd] += "".join(line for line in _unnamed(text) if line not in _unnamed(dds[dd]))
                    else:
                        ours, theirs = _DATA_SET_RE.findall(own), _DATA_SET_RE.findall(dds[dd])
                        shared.setdefault(language.name, {}).update((kind, there) for (_, kind), (_, there) in zip(ours, theirs, strict=False))
                    if ".SAID" in text and (found := re.search(r"\.(SAID[1-9]?)\b", dds[dd])):
                        said[language.name] = found[1]
        make, makes = _LIBRARIES, dict.fromkeys(steps_of(_LIBRARIES), 0)
        for kind in sorted({kind for kind in said.values() if kind[4:].isdigit()}):
            first = _SAID0_RE.search(self._text)
            assert first is not None
            make += first[0].replace("//SAID0 ", f"//{kind} ").replace(".SAID,", f".{kind},")
            makes[kind] = 0
        kinds = []
        for n, one in enumerate(files, 1):
            language = one.language
            make += _bound(_of_file(_make_part(language), language, n, one.name))
            makes |= {f"{step}{n}": most for step, most in language.makes.items()}
            once = {kind for _, kind in _DATA_SET_RE.findall(_run_part(language))}
            kinds.append({kind: f"{kind}{number[language.name] if kind in once else n}" for _, kind in _DATA_SET_RE.findall(language.steps)
                          if kind not in _OF_ALL} | shared.get(language.name, {}) | {"SRC": f"SRC{n}", "SAID": said.get(language.name, "")})
        template = self._filled(f"{len(files)} files", make, run if own_steps else begins + "".join(dds.values()), started.region)
        names = steps_of("\n".join(template.lines))
        if len(set(names)) < len(names):
            raise TemplateError(f"with a number behind it a step has a name of {self.name}, or of another step")
        return Layout(template, makes, frozenset(names) - {"GO"}, tuple(kinds), own_steps)
