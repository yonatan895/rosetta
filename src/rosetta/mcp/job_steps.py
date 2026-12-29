# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The steps of a job as z/OS runs them (ADR-0033, decision 7): each EXEC of a program with what the EXEC of its procedure, and the DD statements
behind that, change in it.

Pure, and the only place for these rules. They are those of the MVS JCL Reference: its chapters on procedures, on the DD and on the EXEC
statement. What that leaves open, what z/OS does not accept and what may stand in a member that was not read is a doubt on the steps
that it concerns, never a choice made in silence."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final

from rosetta.agent.member_references import (
    GENERATION,
    NOT_FOLLOWED,
    Dd,
    Job,
    Step,
    Told,
    Unread,
    not_carried,
)
from rosetta.zos_names import exact_dataset_name

# --- what the map says (decided 2026-12-29 by the coordinator under the maintainer's delegation)
NAMELESS: Final = "no name is given, so it is a temporary data set"
NOTHING: Final = "no data set: {what}"
NOT_USED: Final = ", so {name} is not used"
BEHIND_NOTHING: Final = ", not read: it stands behind one without a data set"
SECOND: Final = ", not used: the first DD statement of this name holds"
NO_LIBRARY: Final = "it is no library"
BY_NAME: Final = "the DD statement that it names is not looked for here"
NOT_CARRIED: Final = "not worked out here"
IN_UNREAD: Final = "a {name} in {what}"  # as a library that is searched
UNREAD: Final = "it was not read in full"
# Doubts on a step.
NO_STEP: Final = "{what} names no step of the procedure, which z/OS does not accept"
TWO_STEPS: Final = "{what} names more than one step of the procedure: which one is changed is not worked out here"
NESTED: Final = "{what} is for a step that calls another procedure, which z/OS does not accept"
TWO_NAMES: Final = "{what} names more than one step, which z/OS does not accept"
PARMDD_FOR_ALL: Final = "for which steps PARMDD holds that names none is not worked out here"
ON_VOLUME: Final = "{name} names {data_set} on a volume of its own, and only the one of the catalog can be read here"
TWICE: Final = "{name} stands more than once in the step or behind EXEC: which one is changed is not worked out here"
NOT_DATA: Final = "{name} is data in the JCL of the procedure, and z/OS accepts only other data in its place"

# --- which operands of a DD statement exclude each other, each pair once: coded on an overriding statement, one takes the other away
_IN_STREAM: Final = frozenset(["*", "DATA"])
_POSITIONAL: Final = _IN_STREAM | {"DUMMY", "DYNAM"}
_ONLY_WITH: Final[Mapping[str, frozenset[str]]] = {name: frozenset([name, *others.split()]) for name, others in {
    "PATH": "BLKSIZE BUFNO DSNTYPE DUMMY FILEDATA LRECL NCP PATHDISP PATHMODE PATHOPTS RECFM TERM",
    "DDNAME": "DCB BLKSIZE BUFNO DIAGNS LIKE REFDD", "QNAME": "DCB", "DYNAM": "DCB"}.items()}
_NOT_WITH: Final[Mapping[str, frozenset[str]]] = {name: frozenset(others.split()) for name, others in {
    "SYSOUT": "* DATA SUBSYS DISP VOLUME VOL LABEL EXPDT RETPD DATACLAS LIKE AMP PROTECT CHKPT ROACCESS",
    "SUBSYS": "* DATA AMP MODIFY ROACCESS SEGMENT", "*": "DATA DUMMY", "DATA": "DUMMY"}.items()}
_ENDS_DUMMY: Final = _IN_STREAM | {"DSN", "PATH", "SUBSYS", "SYSOUT"}
_NOTHING: Final = frozenset(["NULLFILE", "/dev/null"])  # names with the effect of DUMMY
_READ: Final = ("ISPLLIB", "SYSEXEC", "SYSPROC", "SYSTSIN")  # what the map reads of a step beside the libraries for its programs


def _exclude(one: str, other: str) -> bool:
    return any(a in _ONLY_WITH and b not in _ONLY_WITH[a] or b in _NOT_WITH.get(a, ()) for a, b in ((one, other), (other, one)))


def _merged(own: Dd, over: Dd) -> Dd:
    """A DD statement of a procedure after the one that overrides it, which changes only the operands that it codes."""
    if "DUMMY" in over.operands:  # takes every operand away but DCB
        return over
    found = dict(own.operands)
    for key, value in over.operands.items():
        if key not in _POSITIONAL and not value.text:  # coded without a value
            found.pop(key, None)
            continue
        for other in [other for other in found if _exclude(key, other)]:
            del found[other]
        if key in _ENDS_DUMMY and value.text not in _NOTHING:
            found.pop("DUMMY", None)
            if "DSN" not in over.operands and found.get("DSN", Told()).text in _NOTHING:
                del found["DSN"]
        found[key] = value
    if "SYSOUT" in over.operands and "DSN" not in over.operands and "SYSOUT" in found:
        found.pop("DSN", None)  # it would give the output a part of its name, and no data set
    return replace(over, operands=found, data=over.data if _IN_STREAM & over.operands.keys() else own.data)


@dataclass(frozen=True, slots=True)
class File:
    """What stands behind a DD name at one place of its concatenation: a data set, or in `said` what there is instead. `why`: the name
    is not known. One that is not `read` says why in `said` too."""

    name: str
    place: int
    data_set: str = ""  # LIBRARY, LIBRARY(MEMBER) or a generation
    said: str = ""
    why: str = ""
    data: tuple[str, ...] | None = None  # the records behind DD *
    read: bool = True
    nothing: bool = False  # as DUMMY has it: no data set, and nothing behind it is read
    volume: str = ""  # the one that the statement names, so z/OS does not ask the catalog

    @property
    def text(self) -> str:
        return self.data_set + self.said + (f": {self.why}" if self.why else "")

    @property
    def library(self) -> Told:
        """As one that is searched."""
        if not self.data_set:
            return Told(self.said, self.why or (BY_NAME if self.said.startswith("DDNAME=") else NO_LIBRARY))
        return Told(self.data_set, NOT_FOLLOWED["generation"]) if GENERATION.fullmatch(self.data_set) else Told(self.data_set.partition("(")[0])


def _file(name: str, place: int, dd: Dd) -> File:
    """What z/OS allocates for one statement."""
    of = dd.operands
    data_set, nothing = of.get("DSN", Told()), next((key for key in ("PATH", "DSN") if key in of and of[key].text in _NOTHING), "")
    if "DUMMY" in of or nothing:
        not_used = NOT_USED.format(name=data_set.text) if "DUMMY" in of and data_set.text and not nothing else ""
        return File(name, place, said=NOTHING.format(what=f"{nothing}={of[nothing].text}" if nothing and "DUMMY" not in of else "DUMMY") + not_used, nothing=True)
    if _IN_STREAM & of.keys():
        return File(name, place, said=f"in the job, {len(dd.data)} record{'s' if len(dd.data) != 1 else ''}", data=dd.data)
    others = [key for key in ("PATH", "DDNAME", "QNAME", "SYSOUT", "SUBSYS") if key in of and (of[key].text or of[key].why)]
    said, whys = ", ".join(f"{key}={of[key].text}" for key in others), [of[key].why for key in others if of[key].why]
    if "DYNAM" in of:
        said = "DYNAM"
    if not data_set.text:
        odd = ", ".join(told.text if told.text in ("", key) or not key else f"{key}={told.text}" for key, told in of.items() if told.odd)
        return File(name, place, said=said or odd or NAMELESS, why="; ".join(whys) or (NOT_CARRIED if odd and not said else ""))
    known = exact_dataset_name(data_set.text) or GENERATION.fullmatch(data_set.text) is not None
    if data_set.why or not known or "SYSOUT" in others:  # with SYSOUT the name is no data set's
        return File(name, place, said=", ".join(filter(None, (said, f"DSN={data_set.text}" if said else data_set.text))),
                    why="; ".join([*whys, *([data_set.why or NOT_FOLLOWED["form"]] if data_set.why or not known else [])]))
    volume = next((f"{key}={of[key].text}" for key in ("VOL", "VOLUME") if key in of and re.search("(SER|REF)=", of[key].text)), "")
    return File(name, place, data_set.text, "".join(f", {one}" for one in (volume, said) if one), "; ".join(whys), volume=volume)


@dataclass(frozen=True, slots=True)
class Gap:
    """What was not read: it can have a DD statement of every name but those `before` it, which hold whatever it has, and it can go on with the
    concatenation of the `last` one."""

    what: str
    before: frozenset[str] = frozenset()
    last: str = ""


@dataclass(frozen=True, slots=True)
class Files:
    """The DD statements of a step, or those in front of the first step of a job, as z/OS takes them together, and in `unread`
    the places among them that were not read."""

    files: tuple[File, ...] = ()
    unread: tuple[Gap, ...] = ()

    @property
    def missing(self) -> str:
        """What was not read of them; "" for nothing."""
        return ", ".join(dict.fromkeys(one.what for one in self.unread))

    def of(self, name: str) -> tuple[File, ...]:
        return tuple(one for one in self.files if one.name == name and one.read)

    def libraries(self, *names: str) -> tuple[Told, ...]:
        """What is searched behind DD names, in their order, also what is not known of it."""
        found: list[Told] = []
        for name in names:
            can = [(name in one.before, Told(IN_UNREAD.format(name=name, what=one.what), UNREAD)) for one in self.unread if name not in one.before or one.last == name]
            found += [*(told for behind, told in can if not behind), *(file.library for file in self.of(name)), *(told for behind, told in can if behind)]
        return tuple(found)


def _grouped(dds: Iterable[Dd | Unread]) -> dict[str, list[dict[int, Dd]]]:
    """By DD name each statement with those concatenated to it, by their places."""
    found: dict[str, list[dict[int, Dd]]] = {}
    for dd in dds:
        if isinstance(dd, Dd) and "." not in dd.name:
            them = found.setdefault(dd.name, [])
            if not dd.place or not them:
                them.append({})
            them[-1][dd.place] = dd
    return found


def _put_together(own: Sequence[Dd | Unread], over: Sequence[Dd | Unread], doubts: list[str]) -> Files:
    """The statements of a step with those behind the EXEC of its procedure: each of these changes the one with its name and place, or is added."""
    mine, theirs = _grouped(own), _grouped(over)
    found: list[File] = []
    for name in dict.fromkeys([*mine, *theirs]):
        first, *more = [*mine.get(name, []), *theirs.get(name, [])]
        if name in mine and name in theirs:
            first, more = dict(mine[name][0]), [*mine[name][1:], *theirs[name][1:]]
            if more:
                doubts.append(TWICE.format(name=name))
            for place, dd in theirs[name][0].items():
                if place in first and _IN_STREAM & first[place].operands.keys() and not (_IN_STREAM | {"NULLOVRD"}) & dd.operands.keys():
                    doubts.append(NOT_DATA.format(name=name))
                first[place] = _merged(first[place], dd) if place in first else dd
        doubts += [told.odd for dd in first.values() for told in dd.operands.values() if told.odd]
        ended = False  # a program gets no more behind a data set that is none
        for place, dd in sorted(first.items()):
            file = _file(name, place, dd)
            found.append(replace(file, said=file.said + BEHIND_NOTHING, read=False) if ended else file)
            ended |= file.nothing
        found += (replace(file, said=file.said + SECOND, read=False) for them in more for place, dd in sorted(them.items()) for file in [_file(name, place, dd)])
    before: list[str] = []
    unread = [Gap(one.what) for one in over if isinstance(one, Unread)]  # it can change each of them
    for one in own:
        if isinstance(one, Unread):
            unread.append(Gap(one.what, frozenset(before), before[-1] if before else ""))
        else:
            before.append(one.name)
    return Files(tuple(found), tuple(unread))


# --- the EXEC statements

type Operands = Sequence[tuple[str, str, Told]]  # PARM, PARMDD and COND with the step that each names


def _changed(own: Operands, by: Operands, name: str, first: bool) -> Operands:
    """The operands of an EXEC in a procedure after those of the EXEC that calls it. One that names a step is for that step alone; without a
    step COND is for all, and PARM for the first, while it takes that of the others away. PARM and PARMDD exclude each other. The last one holds."""
    found = list(own)
    for key, step, value in by:
        if step and step != name:
            continue
        found = [one for one in found if one[1] or (one[0] == "COND") != (key == "COND")]
        if (value.text or value.why) and (step or first or key == "COND"):
            found.insert(0, (key, "", value))
    return found


def _misplaced(call: Step, operands: Operands) -> Iterator[str]:
    """What an EXEC of a procedure codes for a step that is not there, or cannot be changed."""
    names = Counter(one.name for one in call.inside)
    for dd in call.dds:
        if isinstance(dd, Dd) and not dd.place:
            what = f"{dd.step}.{dd.name}".lstrip(".") + f" of {dd.found_in} line {dd.line}"
            if "." in dd.name:
                yield TWO_NAMES.format(what=what)
            elif any(one.procedure.text for one in ([one for one in call.inside if one.name == dd.step] if dd.step else call.inside[:1])):
                yield NESTED.format(what=what)
            elif dd.step and names[dd.step] != 1:
                yield (TWO_STEPS if names[dd.step] else NO_STEP).format(what=what)
    for key, step, _ in operands:
        if step and names[step] != 1:
            yield (TWO_STEPS if names[step] else NO_STEP).format(what=f"{key}.{step} of {call.found_in} line {call.line}")
        elif key == "PARMDD" and not step:
            yield PARMDD_FOR_ALL


# --- the steps

@dataclass(frozen=True, slots=True)
class Ran:
    """A step that runs a program, or calls a procedure of which no step was read."""

    path: str  # RUN, or CALC.RUN in a procedure
    names: Collection[str]  # its own and that of the step that calls the procedure
    where: str
    program: Told
    procedure: Told
    parm: Told
    parm_dd: Told
    cond: Told
    dds: Files
    libraries: tuple[Told, ...]  # STEPLIB, else JOBLIB
    under: tuple[str, ...]  # what decides whether it runs
    doubts: tuple[str, ...]


def steps_of(job: Job) -> Iterator[Ran]:
    in_job = list[str]()
    of_job = _put_together(job.dds, (), in_job)

    def ran(step: Step, by: Step | None, operands: Operands, first: bool, doubts: Sequence[str]) -> Iterator[Ran]:
        """`by` calls the procedure in which this step stands, with `operands`."""
        mine, doubts = _changed(step.operands, operands, step.name, first), [*doubts, *step.doubts]
        if step.inside:
            doubts += _misplaced(step, mine)
            for number, one in enumerate(step.inside):
                yield from ran(one, step, mine, not number, doubts)
            return
        over = [dd for dd in by.dds if isinstance(dd, Unread) or (dd.step == step.name if dd.step else first)] if by else []
        doubts += [not_carried(f"&{name}", f"of DD {dd.name} in {dd.found_in} line {dd.line}, to which the procedure gives a value too")
                   for dd in over if by and isinstance(dd, Dd) for name in sorted(dd.symbols.keys() & by.owned.keys())
                   if dd.symbols[name] is None or dd.symbols[name] != by.owned[name]]
        dds = _put_together(step.dds, over, doubts)
        held = {key: value for key, of, value in reversed(mine) if not of}
        own = dds.of("STEPLIB")
        doubts += [*(value.odd for value in held.values() if value.odd), *(in_job if not own else ())]
        libraries = dds.libraries("STEPLIB") + (() if own else of_job.libraries("JOBLIB"))
        read = [*(own or of_job.of("JOBLIB")), *(file for name in _READ for file in dds.of(name))]
        doubts += [ON_VOLUME.format(name=file.name, data_set=file.data_set) for file in read if file.volume]
        yield Ran(".".join([*([by.name] if by and by.name else []), step.name or "(no name)"]), {step.name, by.name if by else ""} - {""},
                  f"{step.found_in} line {step.line}" + (f", called in {by.found_in} line {by.line}" if by else ""),
                  step.program, step.procedure, held.get("PARM", Told()), held.get("PARMDD", Told()), held.get("COND", Told()), dds, libraries,
                  step.under, tuple(dict.fromkeys(doubts)))
    for number, one in enumerate(job.steps):
        yield from ran(one, None, (), False, [why for first, why in job.late if number >= first])
