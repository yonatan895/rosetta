"""`/runs` of a connector: runs that a worker elsewhere orders, each under an id of its own (ADR-0028).

An id is one run, however often its order comes and whatever breaks between. The log of the work is the worker's, and nothing is kept here that a
finding rests on: each call brings the whole order, and what stands on z/OS says how far the run is. Where that leaves it open whether the job
was sent, it is sent again. Its first steps make a data set that must be new, so z/OS itself refuses a second job of a run. What the job writes to
prove its end holds a number that is made of the whole order and of the job that it becomes here. So another order under the same id is seen, and
so is a job that a connector with other settings, or of another release, sent: that one is not read by the rules of today.

What is not known is told as that, and what could not be read is no finding: the worker asks again.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rosetta.coding_loop.agreement import (
    argument_fault,
    lines_fault,
)
from rosetta.coding_loop.evidence import OUTPUT_LINES_MAX, Evidence, Ran, Unknown
from rosetta.coding_loop.frame import FILES_MAX, ONE, File, library_of, steps_of
from rosetta.coding_loop.language import Language
from rosetta.coding_loop.loop import TRIES, place
from rosetta.coding_loop.run_ids import MARK_RE, RUN_ID_RE
from rosetta.coding_loop.runs import (
    STORED_RE,
    Listed,
    NotReady,
    NotShown,
    OtherRun,
    RunJobs,
    RunSession,
    Trial,
)
from rosetta.coding_loop.store import Run, Why
from rosetta.zos_jobs.connection import (
    LINK_ERRORS,
    RECORD_CHARS,
    SOURCE_LINES_MAX,
    NotDone,
    NotSent,
    ReplyLost,
    Said,
    SpoolJob,
    log,
)
from rosetta.zos_jobs.reports import Reason, Refused
from rosetta.zos_jobs.service import check_source
from rosetta.zos_jobs.templates import TemplateError
from rosetta.zos_names import batch_job_number

PATH = "/runs"
# Within these a call answers. A start sends nothing later than that after it came, so a worker that waits longer knows that it is over.
START_S, LOOK_S, DELETE_S = 150.0, 60.0, 60.0
WAIT_S_MAX = 40.0  # that a look stays for the end of the run
POLL_S = 2.0
# A job that was sent is not sent again before this, because JES may not list it at once, or this system may not list it at all.
LISTED_S, SEND_AGAIN_S = 30.0, 600.0
NO_JOBS_S = 86_400.0  # that a list of jobs is not asked for once it was refused, where nothing rests on it
_KNOWN_MAX = 1000
_NAME_RE = re.compile("[A-Z][A-Z0-9]{0,7}")
_ON_TEXT = {
    Reason.EMPTY: "It is empty.",
    Reason.TOO_MANY_LINES: f"It has more than {SOURCE_LINES_MAX} lines.",
    Reason.LINE_TOO_LONG: f"Line {{line}} is longer than {RECORD_CHARS} characters.",
    Reason.CHARACTER: "Line {line} holds a tab or a character that the code page does not have.",
}
# After one of these no other job of the run says anything else: the program ran, or could not be made ready.
_CERTAIN = (Ran.ENDED, Ran.ABNORMAL, Ran.CHANGED, Ran.REFUSED)
_NO_END = Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_END)
_MESSAGES = {
    "not_ready": "The run may not have been sent. Send the same again later: it runs only once.",
    "not_read": "The system could not be read, so nothing is known. Ask again later.",
    "deleted": "This run was deleted. Take a new id.",
    "other_run": "This id stands for another job: for other files, another start, argument or input, or from before the connector was changed. Take a "
                 "new id.",
}
_PLACE = "0" * 16  # for the number, in the job that it is made of
# How several files go together, for the model that writes them. What each language says of it follows (`Language.beside`).
_TOGETHER = """\
A run can have several files, {most} at most. The job makes all of them ready and then starts one, with the argument of the test. That one can start
the others by their names: {where}.
- All of them use the same IN, OUT and PATH. A program that opens OUT to write begins it anew, so let only one of them write it."""
_ONLY_STARTED = "- No other file can start one in {titles}."


type Call = Callable[[], dict[str, Any]]


class _Answer(Exception):
    """An answer that is no success. A message is fixed words, and names at most a file of the order and a line of it."""

    def __init__(self, status: int, code: str, message: str, **more: Any) -> None:
        super().__init__(code)
        self.status = status
        self.body = {"code": code, "message": message, **more}


def _not_done(code: str, why: str, *, final: bool = False, what: str = "") -> _Answer:
    """`final`: a person has to act first. `what` the system refused, by the name of the operation (`JobConnection`)."""
    return _Answer(503, code, _MESSAGES[code], why=why, final=final, **({"what": what} if what else {}))


def _not_this(code: str) -> _Answer:
    """Nothing will ever be known of this order under its id."""
    return _Answer(409, code, _MESSAGES[code])


@contextlib.contextmanager
def _reading() -> Iterator[None]:
    """What an order lacks is told before anything is done."""
    try:
        yield
    except (KeyError, TypeError, ValueError) as exc:
        log(f"runs: no order: error={type(exc).__name__} at {place(exc)}")
        raise _Answer(400, "invalid_request", "This is no order for a run.") from exc


class _CannotRun(_Answer):
    """For the model: nothing was sent, and with the same text nothing ever will be."""

    def __init__(self, file: str | None, message: str) -> None:
        super().__init__(400, "cannot_run", message, file=file)


def _was_not_run(name: str, why: str) -> _CannotRun:
    return _CannotRun(name, f"{name} was not run. {why.removeprefix('The program was not run. ')}")


@dataclass(slots=True)
class _Known:
    """What this process still knows of a run. It spares z/OS a question or a job, and no finding rests on it."""

    calls: threading.Lock = field(default_factory=threading.Lock)  # one at a time
    secret: str | None = None
    sent: int = 0  # how often its job was, and when that was last tried
    tried: float = -SEND_AGAIN_S
    number: str | None = None
    deleted: bool = False


class RunService:
    """The runs of one test system. `offers` says whether programs in a language may be run there now. Thread-safe."""

    def __init__(self, runs: RunJobs, offers: Callable[[str], bool]) -> None:
        self.system = runs.system.name
        self._runs, self._offers = runs, offers
        self._on_spool = runs.system.results == "spool"
        self._known: dict[str, _Known] = {}
        self._adding = threading.Lock()
        self._no_jobs, self._no_jobs_until = 0, 0.0  # how often the list of jobs was refused where nothing rests on it

    # What an order says

    def _read(self, asked: Mapping[str, Any]) -> tuple[Run, Trial]:
        """The run that is ordered, as it is sent."""
        with _reading():
            run_id, mark, start, argument = (_text(asked[key]) for key in ("id", "mark", "start", "argument"))
            files = [tuple(_text(one[key]) for key in ("name", "language", "text")) for one in _list(asked["files"])]
            given = [_text(line) for line in _list(asked["input"])]
            if not RUN_ID_RE.fullmatch(run_id) or not MARK_RE.fullmatch(mark):
                raise ValueError("id or mark")
        if not 1 <= len(files) <= FILES_MAX:
            raise _CannotRun(None, f"Nothing was run. A run has 1 to {FILES_MAX} files.")
        names = [name for name, *_ in files]
        for name in names:
            if not _NAME_RE.fullmatch(name):
                raise _CannotRun(name, "Nothing was run. The name of a file has 1 to 8 characters, A to Z and 0 to 9, and a letter comes first.")
            if names.count(name) > 1:
                raise _CannotRun(name, f"Nothing was run. Two files have the name {name}.")
        if start not in names:
            raise _CannotRun(None, "Nothing was run. The file to start is not among the files.")
        lines = tuple(line.rstrip(" ") for line in given)
        if fault := argument_fault(argument):
            raise _CannotRun(None, f"Nothing was run. The argument {fault}.")
        if fault := lines_fault("the input", lines, RECORD_CHARS, SOURCE_LINES_MAX):
            raise _CannotRun(None, f"Nothing was run. {fault[0].upper()}{fault[1:]}.")
        made = {name: self._file(name, language, text, started=name == start) for name, language, text in files}
        main, others = made.pop(start), _called_first(made.values())
        for one in others:
            before = "" if one.language is main.language else _before(one)
            if before and not any(before in " ".join(line.upper().split()) for other in (main, *others) if other is not one for line in other.program):
                raise _was_not_run(one.name, f"The file that starts it must issue the command {before} first: without it a statement that the "
                                             "system does not take is not seen.")
        # A program that is started runs those of its language in the same way.
        whole = [line for one in (main, *others) if one.language is main.language for line in one.program]
        trial = Trial(main.language, main.program, main.language.start(whole), lines, argument, main.name, others)
        try:
            layout = self._runs.proof.frame.layout(trial.files)
            job = self._runs.jcl(run_id, _PLACE, trial)
        except TemplateError:
            raise _CannotRun(None, "Nothing was run. These files do not fit into one job with this argument.") from None
        if layout.own_steps and (taken := sorted(layout.around.intersection(steps_of("\n".join(main.program))))):
            raise _was_not_run(start, f"The job around it has steps with these names already: {', '.join(taken)}. Give its steps others.")
        number = hashlib.sha256(json.dumps([mark, self.system, files, start, argument, given, job]).encode()).hexdigest()[:16].upper()
        return Run(run_id, 1, 0, number, 0.0, None, None, quiet=False), trial

    def _file(self, name: str, spoken: str, text: str, *, started: bool) -> File:
        language = self._runs.languages.get(spoken)
        if language is None:  # that may be new, so nothing is said of an earlier order
            raise _CannotRun(name, f"{name} cannot be run: its language cannot be used on {self.system}.")
        if not started and library_of(language) is None:
            raise _was_not_run(name, "No other file can start a program in its language, so it can only be the one that is started.")
        try:
            lines = tuple(check_source(text))
        except Refused as refusal:
            raise _was_not_run(name, _ON_TEXT[refusal.reason].format(line=refusal.line)) from None
        if fault := language.fault(lines):
            raise _was_not_run(name, fault)
        return File(name, language, lines)

    # The three calls

    def start(self, asked: Mapping[str, Any], came: float) -> dict[str, Any]:
        """Send a run, if it is not there. Its job has no number while the system did not confirm it: then the same call settles it."""
        run, trial = self._read(asked)
        if closed := next((one.name for one in trial.files if not self._offers(one.language.name)), None):
            raise _CannotRun(closed, f"{closed} cannot be run: its language cannot be used on {self.system} before its self-test has passed.")
        with self._at(run.id, came + START_S, "not_ready") as (at, known):
            self._check(run, known)
            known.secret = run.secret
            return self._job(run, self._sent(at, run, trial, known, came + START_S))

    def look(self, asked: Mapping[str, Any], came: float) -> dict[str, Any]:
        """What came of a run. It never starts one."""
        try:
            run, trial = self._read(asked)
        except _CannotRun as exc:  # it was sent once, so the settings are others now
            raise _not_this("other_run") from exc
        with _reading():
            until = came + min(WAIT_S_MAX, max(0.0, float(asked.get("wait_s", 0))))
        hidden = 0
        with self._at(run.id, came + LOOK_S, "not_read") as (at, known):
            self._check(run, known)
            while True:
                try:
                    number, state, evidence = self._seen(at, run, trial, known)
                except NotShown:  # what the system lists and does not show, it will not show later either
                    hidden += 1
                    if hidden < TRIES:
                        time.sleep(POLL_S)
                        continue
                    number, state, evidence = known.number, "not_known", Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_OUTPUT)
                if evidence or time.monotonic() + POLL_S > until:
                    break
                time.sleep(POLL_S)
        if evidence:
            log(f"system={self.system} run={run.id} job={number} ran={evidence.ran} unknown={evidence.unknown}")
        return self._job(run, number) | {"state": state, "evidence": _told(evidence) if evidence else None}

    def delete(self, run_id: str, number: str | None, came: float) -> dict[str, Any]:
        """Delete all that a run left, and say whether it is certain that nothing is left and that none of its jobs can start its program."""
        with _reading():
            if not RUN_ID_RE.fullmatch(run_id) or number and batch_job_number(number) is None:
                raise ValueError("id or number")
        with self._at(run_id, came + DELETE_S, "not_read") as (at, known):
            known.deleted = True
            run = Run(run_id, 1, 0, "", 0.0, number or known.number, None, quiet=True)
            try:
                left, why = self._cleared(at, run)
                if why in ("in_use", "not_known"):  # over z/OSMF an output goes a little later, and a job may just be ending
                    time.sleep(POLL_S)
                    left, why = self._cleared(at, run)
            except NotDone as exc:
                left, why = [at.path(run_id)], exc.said
            # Of several refusals the one that is not to be asked for again.
            what = max(at.refused, key=lambda one: at.refused[one] is Said.NOT_AUTHORIZED, default="") if left else ""
            why = at.refused.get(what, why)
        log(f"system={self.system} run={run_id} deleted, left={len(left)} {why} {what}".rstrip())
        return {"gone": not left, "left": left} | ({"why": why} if left else {}) | ({"what": what} if what else {})

    def about(self, came: float) -> dict[str, Any]:
        """What can be run here now, in words for the model that writes the programs."""
        spoken = [one for name, one in self._runs.languages.items() if self._offers(name)]
        return {"languages": [{"name": one.name, "title": one.title, "about": one.about, "wrote": one.wrote, "only_started": library_of(one) is None,
                               "use": one.use + one.use_beside} for one in spoken], "together": _together(spoken)}

    def left(self, came: float) -> dict[str, Any]:
        """The ids of which something stands on the system."""
        with self._session(came + LOOK_S, "not_read") as at:
            names, whole = at.under()
        parts = [name.removeprefix(f"{self._runs.prefix}.").partition(".")[0] for name in names]
        return {"ids": sorted({part for part in parts if RUN_ID_RE.fullmatch(part)}), "whole": whole}

    # How they do it

    @contextlib.contextmanager
    def _session(self, until: float, code: str) -> Iterator[RunSession]:
        try:
            with self._runs.session(until - time.monotonic(), counted=True) as at:
                try:
                    yield at
                except (NotSent, *LINK_ERRORS) as exc:
                    if refusal := at.not_done(exc):
                        raise refusal from exc
                    raise
        except OtherRun:
            raise _not_this("other_run") from None
        except NotReady as exc:
            raise _not_done(code, exc.why, final=exc.final) from exc
        except NotDone as exc:
            log(f"system={self.system} runs: {code}: {exc.what}: {exc.said}")
            raise _not_done(code, exc.said, what=exc.what) from exc
        except (NotSent, *LINK_ERRORS) as exc:
            log(f"system={self.system} runs: {code}: error={type(exc).__name__}")
            raise _not_done(code, Why.NO_CONNECTION) from exc

    @contextlib.contextmanager
    def _at(self, run_id: str, until: float, code: str) -> Iterator[tuple[RunSession, _Known]]:
        """A session for the only call that has to do with this run now."""
        with self._adding:
            known = self._known.setdefault(run_id, _Known())
            if len(self._known) > _KNOWN_MAX:
                del self._known[next(iter(self._known))]
        if not known.calls.acquire(timeout=max(0.0, until - time.monotonic())):
            raise _not_done(code, "busy")
        try:
            with self._session(until, code) as at:
                yield at, known
        finally:
            known.calls.release()

    def _check(self, run: Run, known: _Known) -> None:
        if known.deleted:
            raise _not_this("deleted")
        if known.secret not in (None, run.secret):
            raise OtherRun

    def _job(self, run: Run, number: str | None) -> dict[str, Any]:
        return {"id": run.id, "job": {"name": self._runs.system.job_name(run.id), "number": number}}

    def _jobs(self, at: RunSession, run: Run) -> Listed:
        """`RunSession.jobs`. Where the results are data sets the user of the jobs needs no right to see one, and nothing rests on it. So it is no
        refusal of a run, and for a day it is not asked for again."""
        if time.monotonic() >= self._no_jobs_until or self._on_spool:
            try:
                listed = at.jobs(run)
                if listed.ended:  # all that is asked for was answered
                    self._no_jobs = 0
                return listed
            except LINK_ERRORS as exc:
                if self._on_spool:
                    raise
                if isinstance(exc, NotDone):
                    self._no_jobs += TRIES if exc.said is Said.NOT_AUTHORIZED else 1
                    if self._no_jobs >= TRIES:
                        self._no_jobs, self._no_jobs_until = 0, time.monotonic() + NO_JOBS_S
        return Listed([], [], [], whole=False)

    def _sent(self, at: RunSession, run: Run, trial: Trial, known: _Known, until: float) -> str | None:
        """The number of the run's job, which is sent if it is not there."""
        kinds = at.kinds(run)
        if "WHERE" in kinds:
            at.same(run, at.data_set(run, "WHERE", 2))
        jobs = self._jobs(at, replace(run, number=known.number))
        if jobs.going or jobs.ended:
            return (jobs.going or jobs.ended)[0].number
        waits = time.monotonic() - known.tried < (LISTED_S if jobs.whole else SEND_AGAIN_S)
        if waits or _began(kinds) or known.sent == TRIES:
            return known.number
        if fault := at.fault(trial):
            raise _was_not_run(trial.name, fault)
        if at.changed(run, kinds, trial):  # nothing is there, or what a transfer that broke left
            left, all_gone = at.clear(run, stored_only=True)  # another process can have sent the job by now
            if refused := at.refused.get("delete"):
                raise NotDone("delete", refused)
            if left or not all_gone:
                raise NotReady(Why.NOT_WRITTEN)
            at.write(run, trial)
        if time.monotonic() > until:
            raise NotReady(Why.NO_CONNECTION)
        try:
            known.number = at.submit(run, trial)
        except NotDone as exc:
            if isinstance(exc.__cause__, ReplyLost):  # it went out before it was refused, so it may be there
                known.tried = time.monotonic()
            raise
        known.sent, known.tried = known.sent + 1, time.monotonic()
        log(f"system={self.system} run={run.id} job={known.number} files={len(trial.files)} sent")
        return known.number

    def _seen(self, at: RunSession, run: Run, trial: Trial, known: _Known) -> tuple[str | None, str, Evidence | None]:
        """The job's number, how far the run is, and what it left. The data sets are read before the jobs: a job that began is listed."""
        kinds = at.kinds(run)
        if "WHERE" in kinds:
            at.same(run, at.data_set(run, "WHERE", 2))
        jobs, began = self._jobs(at, replace(run, number=known.number)), _began(kinds)
        if not (jobs.going or jobs.ended) and jobs.whole and time.monotonic() - known.tried > LISTED_S:
            known.number = None  # it went without a trace, so the next order sends it again
        number, ended = (next((job.number for job in listed), known.number) for listed in ((*jobs.going, *jobs.ended), (*jobs.ended, *jobs.going)))
        found: list[tuple[str | None, Evidence]]
        if self._on_spool:  # of two jobs the system refused the second, which has nothing to say
            found = [(job.number, seen) for job in jobs.ended if (seen := at.look(replace(run, number=job.number), trial))]
            found.sort(key=lambda one: (one[1].ran not in _CERTAIN, one[1].ran is Ran.NOT_KNOWN, one[1].unknown is Unknown.NO_END))
        else:
            found = [(ended, seen)] if (seen := at.look(run, trial)) else []
        if found and not (jobs.going and self._on_spool and found[0][1].ran not in _CERTAIN):
            number, evidence = found[0]
            return number, "not_known" if evidence.ran is Ran.NOT_KNOWN else "done", evidence
        if jobs.going:
            return number, "running" if began or any(job.status == "ACTIVE" for job in jobs.going) else "waiting", None
        # Its job ended without a word, or its data sets are gone, or it began and no job of it is listed any more.
        if jobs.ended or not kinds or began and (jobs.cut or self._on_spool and jobs.whole):
            return number, "not_known", _NO_END
        return number, "running" if began else "waiting", None

    def _cleared(self, at: RunSession, run: Run) -> tuple[list[str], str]:
        """Delete all of a run, the programs and the input before the rest, and name what is still there, and why. A job that has not ended holds one
        of its data sets until its program is over, and without the programs one that waits starts nothing."""
        name, refused = at.job_name(run), list[SpoolJob]()
        if self._on_spool:
            jobs = self._jobs(at, run)
            refused = [job for job in (*jobs.ended, *jobs.cut) if not at.delete_output(job)]
        kept, _ = at.clear(run)
        names, whole = at.under(run.id)
        jobs = self._jobs(at, run)
        left = [*names, *(f"{name} {job.number}" for job in (*jobs.going, *(jobs.ended + jobs.cut if self._on_spool else ())))]
        if not whole:
            left.append(at.path(run.id))
        if self._on_spool and not jobs.whole and run.number is None:
            left.append(name)
        if not left:
            return left, ""
        if jobs.going or not whole or not (kept or refused):  # none was refused, as far as can be seen
            return left, "in_use"
        return left, "refused" if jobs.whole else "not_known"  # a job that is not listed can hold it


def _called_first(files: Iterable[File]) -> tuple[File, ...]:
    """Each file behind those that it names, as far as that can be: the binder joins a program to another one only when that is made already."""
    left, order = list(files), list[File]()
    names = {one.name: set(re.findall(r"[\w@#$]+", "\n".join(one.program).upper())) - {one.name} for one in left}
    while left:
        waits = {one.name for one in left}
        order.append(next((one for one in left if not waits & names[one.name]), left[0]))
        left.remove(order[-1])
    return tuple(order)


def _before(one: File) -> str:
    """The command that a job issues before it starts such a program itself, "" where there is none: a PARM for another program than this one that
    does not name it."""
    program, parameter = one.language.call(one.language.start(one.program), "")
    return "" if ONE in f"{program} {parameter}" else parameter


def _together(spoken: Sequence[Language]) -> str:
    stands: dict[str | None, list[str]] = {}
    for one in spoken:
        stands.setdefault(library_of(one), []).append(one.title)
    only_started = stands.pop(None, None)
    if not stands:
        return ""
    where = ", ".join(f"{' and '.join(titles)} in the library of DD {library}" for library, titles in stands.items())
    return "\n".join([_TOGETHER.format(most=FILES_MAX, where=where), *([_ONLY_STARTED.format(titles=" or ".join(only_started))] if only_started else []),
                      *(f"{one.title}:\n{one.beside}" for one in spoken if one.beside)])


def _began(kinds: set[str]) -> bool:
    """Whether a job of the run made something."""
    return any(not STORED_RE.fullmatch(kind) for kind in kinds)


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("no text")
    return value


def _list(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise TypeError("no list")
    return value


def _told(evidence: Evidence) -> dict[str, Any]:
    return {
        "ran": evidence.ran, "return_code": evidence.return_code, "output": evidence.output[:OUTPUT_LINES_MAX],
        "whole": len(evidence.output) <= OUTPUT_LINES_MAX, "said": evidence.said, "code": evidence.code, "file": evidence.file,
        "unknown": evidence.unknown, "system": evidence.system}


def mount(app: FastAPI, service: RunService) -> None:
    """The routes. They stand behind the token of the process."""

    def on_this_system(asked: Mapping[str, Any]) -> None:
        with _reading():
            system = asked["system"]
        if system != service.system:
            raise _Answer(409, "wrong_system", "This connector has no runs on that system.")

    async def answered(call: Call, code: str, status: int = 200) -> JSONResponse:
        try:
            return JSONResponse(await asyncio.to_thread(call), status_code=status)  # a caller that goes away stops nothing
        except _Answer as exc:
            return JSONResponse(exc.body, status_code=exc.status)
        except Exception as exc:  # noqa: BLE001 - its own message could hold a text of the order, which no log may
            log(f"system={service.system} runs: error={type(exc).__name__} at {place(exc)}")
            fault = _not_done(code, Why.FAULT)
            return JSONResponse(fault.body, status_code=fault.status)

    async def ordered(act: Callable[[Mapping[str, Any], float], dict[str, Any]], request: Request, code: str, status: int = 200) -> JSONResponse:
        came = time.monotonic()
        body = await request.body()

        def call() -> dict[str, Any]:
            with _reading():
                asked = json.loads(body)
            on_this_system(asked)
            return act(asked, came)
        return await answered(call, code, status)

    async def asked_for(act: Callable[[float], dict[str, Any]], request: Request) -> JSONResponse:
        came = time.monotonic()

        def call() -> dict[str, Any]:
            on_this_system(request.query_params)
            return act(came)
        return await answered(call, "not_read")

    @app.post(PATH)
    async def start(request: Request) -> JSONResponse:
        return await ordered(service.start, request, "not_ready", 202)

    @app.post(f"{PATH}/look")
    async def look(request: Request) -> JSONResponse:
        return await ordered(service.look, request, "not_read")

    @app.delete(f"{PATH}/{{run_id}}")
    async def delete(run_id: str, request: Request) -> JSONResponse:
        return await asked_for(functools.partial(service.delete, run_id, request.query_params.get("number")), request)

    @app.get(PATH)
    async def about(request: Request) -> JSONResponse:
        return await asked_for(service.about, request)

    @app.get(f"{PATH}/left")
    async def left(request: Request) -> JSONResponse:
        return await asked_for(service.left, request)
