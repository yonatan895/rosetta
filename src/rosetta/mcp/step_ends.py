# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""What stands before a job's log in every read of it: how each step ended, and how much of the log says so (ADR-0012 D2 as amended
2026-12-27).

The file is looked through while it arrives, also the part that the result leaves out, so it costs z/OS nothing. The messages are those of the
system's initiator, the same under JES2 and JES3 (MVS System Messages, volume 8, of z/OS 2.2 and 3.2); what JES3 refuses before a job starts
is from JES3 Messages. Only names, codes and numbers of messages are taken from the log, never its text. What cannot be told from a program's
own line is listed as not certain, and a line that is missing proves nothing."""

from __future__ import annotations

import codecs
import re
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Final, NamedTuple

from rosetta.zos_joblog import BEFORE, CANCELLED, Step, end_in

JOB_LOG: Final = "JESMSGLG"
ROOM_BYTES: Final = 2000  # of the result, at most; also at most a quarter of it
_LINE_CHARS: Final = 400  # no message that is read here is longer

# Fixed lines and words of a result (PROPOSED 2026-12-27).
STEPS_LINE = "How the steps of job {job} ended, listed by Rosetta from the messages of z/OS in this file, in their order. Steps found: {n}{unsure}."
UNSURE = ", of these not certain: {n}"
NAMELESS = "a step without a name"
NAME_NOT_SHOWN = "a step whose name cannot be shown here"
NO_STEP_LINE = "No message of z/OS in this file says how a step of job {job} ended."
RETURN_CODE = "return code {code:04d}"
ABEND = "abend {code}"
CANCELLED_STEP = "cancelled, abend {code}"
ABEND_NO_CODE = "abend, its code cannot be read here"
NOT_EXECUTED = "not executed"
BY_CONDITION = "not executed because of a condition ({ids})"
REFUSED = "refused before it began ({ids})"
NO_WORD = "ended, no message says how"
NO_END = "began, no message says how it ended"
NOT_CERTAIN = "{end} (not certain)"
NOT_CERTAIN_LINE = "Not certain: z/OS does not confirm there that the step was over, so a program may have written the line."
NOT_LISTED_LINE = "Steps not listed here for lack of room: {what}."
KINDS: Final = ("{n} with an abend or an end that is not clear", "{n} with another return code than 0000", "{n} not executed",
                "{n} with return code 0000")
# Of a file that tells every step, and how each ended from the last failure on: an answer that says "all later steps were skipped" is often wrong.
BEHIND_LINE = "After {step}, the last step that ended otherwise than with 0000: {ran} ran and ended with 0000{names}, {left} not executed."
REPLACED_LINE = "Lines on a step's end that are not listed, because a later line tells the end of a step of that name: {n}."
JOB_LINE = "The job: {words} ({id})."
JOB_LOG_LINE = "These lines tell abends. The messages on return codes, and on steps that were not executed, are in JESYSMSG."
RUNS_LINE = "The job was started {n} times in this file."
RUNS_LISTED = " The steps of every start are listed."  # not in the job log, which tells abends only
FILES_LINE = "The job has {n} files {dd}. Only this one was read."
RUNNING_LINE = "z/OS lists the job as still running."
TO_THE_END_LINE = "This rests on the whole file, lines 1 to {n}, up to the end of the job."
NO_JOB_END_LINE = "This rests on the whole file, lines 1 to {n}. They do not show the end of the job, so ends of steps may be missing."
CUT_LINE = "This rests on lines 1 to {n} of the file. What follows them was not read, so ends of steps may be missing."
# What a message says of the whole job, in z/OS's own words. IEF452I also comes for a job that was cancelled while it waited.
OF_THE_JOB: Final = {
    "IEFC452I": "JOB NOT RUN - JCL ERROR", "IEF452I": "JOB NOT RUN - JCL ERROR", "IEF453I": "JOB FAILED - JCL ERROR",
    "IEF378I": "JOB FAILED - CATALOG DISPOSITION ERROR", "IEF201I": "JOB TERMINATED BECAUSE OF CONDITION CODES",
    "IEF451I": "ENDED BY CC", "IEF402I": "FAILED IN ADDRESS SPACE", "IAT4801": "EXPRESS CANCELED BY INTERPRETER DSP"}
_LAST: Final = frozenset({"IEFC452I", "IEF452I", "IEF453I", "IEF451I", "IAT4801", "IEF404I", "$HASP395", "IEF033I", "IEF376I"})  # no step follows them
_CONDITIONS: Final = frozenset({"IEF201I", "IEF202I", "IEF206I"})
_ENDS: Final = frozenset({"IEF142I", "IEF272I", "IEF450I", "IEF472I"})

_MESSAGE_RE = re.compile(rf"{BEFORE}(?P<id>\$HASP[0-9]{{3}}|IAT[0-9]{{4}}|IEF[AC]?[0-9]{{3}}I|IGD17[0-9]{{3}}I)\s+(?P<text>\S.*)")
_CLOCK_RE = re.compile(r"[ 01-]? {0,3}[0-9]{2}[.:][0-9]{2}[.:][0-9]{2}")
_NAME_RE = re.compile(r"(?!.{9})\*?(?![0-9])[^\s.,:;=()'\"*+/<>&\[\]-]{1,8}")
_WHOLE_CODE_RE = re.compile(r"COND CODE\s+[0-9]{4}(?![0-9])")
_ABEND_CODE_RE = re.compile(r"S[0-9A-F]{3}|U[0-9]{4}")
_JOB_CODE_RE = re.compile(r"ENDED\W+((?:RC|ABEND)=[SU]?[0-9A-F]{3,4})\b")
_ANY_MESSAGE_RE = re.compile(rf"{BEFORE}[A-Z$]{{3,5}}[0-9]{{3,5}}[A-Z]?\s")
_CONVERTER_RE = re.compile(r"\s+[0-9]+\s+IEFC[0-9]{3}I\s")  # an error in the JCL, behind the number of its statement
_LOCATE_RE = re.compile(r"LOCATE FOR STEP=([^,\s]+)")


def _are_names(texts: Sequence[str]) -> bool:
    """Whether each can be shown as the name of a step. The signs # @ $ are other letters in some countries' code pages, and z/OS names
    with a * what BPXBATCH starts."""
    return all(_NAME_RE.fullmatch(text) and text.isprintable() and text == text.upper() for text in texts)


class _End(NamedTuple):
    names: tuple[str, ...]  # of the step that calls a procedure, and of the procedure's step; text of the log, so only `str` shows them
    kind: int  # the place in KINDS: the order in which they get room
    how: str
    certain: bool = True

    @property
    def shown(self) -> str:
        return ".".join(self.names) or NAMELESS if _are_names(self.names) else NAME_NOT_SHOWN

    def __str__(self) -> str:
        return f"{self.shown}: {self.how if self.certain else NOT_CERTAIN.format(end=self.how)}"


class StepEnds:
    """Reads one log of a job as it arrives (`watching`, then `finish`) and says what it tells (`lines`)."""

    def __init__(self, job: str, dd: str, encoding: str) -> None:
        self._job, self._dd = job.upper(), dd
        self._decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        self._open = ""  # the start of a line that has not ended yet
        self._count = 0
        self._whole = self._clock = self._known = self._begun = self._job_ended = False
        self._ends: list[_End] = []
        self._unsure: set[tuple[str, ...]] = set()  # steps with an end that is not certain
        self._refused: dict[_End, None] = {}  # by JES3, of a job that has not begun
        self._told: dict[tuple[str, ...], _End] = {}  # ends of which z/OS did not say yet that the step is over
        self._running: tuple[str, ...] | None = None
        self._began_surely = True  # not when the step before was not over
        self._about: list[tuple[str, list[str]]] = []  # messages since the last end: a step may be refused by one
        self._locate = ""
        self._starts = self._replaced = 0
        self._of_job: dict[str, str] = {}

    def watching(self, feed: Callable[[bytes], bool]) -> Callable[[bytes], bool]:
        """`feed`, with every byte that z/OS sends to it looked at here too."""
        def both(chunk: bytes) -> bool:
            self._read(self._decoder.decode(chunk))
            return feed(chunk)
        return both

    def finish(self, *, whole: bool) -> None:
        self._whole = whole
        if whole:  # else the last line may be half a line
            self._read(self._decoder.decode(b"", final=True))
            if self._open:
                self._open = "" if "IEF236I" in self._open else self._open  # it ends with a name, and nothing shows that the name is whole
                self._read("\n")
        no_end = self._running is not None and self._running not in self._told
        self._not_confirmed()
        self._ends += [_End(self._running, 0, NO_END, self._began_surely)] if no_end and self._running is not None else []
        self._ends = self._ends if self._begun else [*self._refused, *self._ends]

    def _read(self, text: str) -> None:
        first, *rest = text.split("\n")
        self._open += first[:_LINE_CHARS]
        for line in rest:
            self._count += 1
            self._line(self._open[:_LINE_CHARS].rstrip("\r"))
            self._open = line[:_LINE_CHARS]

    def _line(self, line: str) -> None:
        if self._dd == JOB_LOG:
            clock = _CLOCK_RE.match(line) is not None
            if self._clock and not clock:
                return  # it goes on with the message before, which can be a program's
            self._clock = clock
        found = _MESSAGE_RE.match(line)
        if found is None:
            self._known = self._known or (_ANY_MESSAGE_RE if self._clock else _CONVERTER_RE).match(line) is not None
            return
        number, text = found["id"], found["text"]
        if number == "IEF373I":
            self._step_over(text.split("/"))
        elif number in _ENDS:
            if (end := end_in(line, self._job)) and (number != "IEF142I" or _WHOLE_CODE_RE.search(line)):
                self._end(number, end[0])
        elif number.startswith("IAT44"):
            self._not_located(number, text)
        elif self._job == (words := [*filter(None, re.split(r"[\s/,()-]+", text)), "", "", ""])[at := {"ALLOC.": 2, "JOB": 1}.get(words[0], 0)]:
            self._known = True
            self._job_message(number, text, words[at + 1:])
        elif number.startswith("IGD17"):  # SMS does not name the step for which it made no data set
            self._about.append((number, []))

    def _job_message(self, number: str, text: str, after: list[str]) -> None:
        """A message that names the job; `after` are its words behind the name."""
        if number != "IEF236I":
            self._about.append((number, after))
        if self._running is not None and self._running not in self._told:
            return  # while a step runs, z/OS says nothing here of another one or of the job's end
        names = tuple(name for name in reversed(after[:2]) if name)
        if number == "IEF236I" and self._dd != JOB_LOG:
            self._not_confirmed()
            self._began_surely = self._running is None
            self._running, self._begun, self._job_ended = names, True, False
        elif number in ("IEF403I", "IEF375I"):
            self._starts, self._begun, self._job_ended = self._starts + 1, True, False
        elif number in _LAST and not self._told:
            self._job_ended = True
        if number in OF_THE_JOB:
            self._of_job[number] = OF_THE_JOB[number]
        elif number == "$HASP395" and (code := _JOB_CODE_RE.search(text)):
            self._of_job[number] = f"ENDED - {code[1]}"

    def _not_confirmed(self) -> None:
        self._ends += [end._replace(certain=False, kind=0) for end in self._told.values()]
        self._unsure.update(self._told)
        self._told = {}

    def _end(self, number: str, step: Step) -> None:
        names = tuple(name for name in (step.name, step.within) if name)
        self._known, self._begun, self._job_ended = True, True, False
        in_order = [*reversed(names)]
        ids = list(dict.fromkeys(one for one, after in self._about if one.startswith("IGD17") or (names and after[:len(names)] == in_order)))
        self._about = []
        if step.code is not None:
            end = _End(names, 1 if step.code else 3, RETURN_CODE.format(code=step.code))
        elif number != "IEF272I":
            code = step.abend if step.abend and _ABEND_CODE_RE.fullmatch(step.abend) else None
            end = _End(names, 0, (CANCELLED_STEP if code in CANCELLED else ABEND).format(code=code) if code else ABEND_NO_CODE)
        elif conditions := [one for one in ids if one in _CONDITIONS]:
            end = _End(names, 2, BY_CONDITION.format(ids=", ".join(conditions)))
        else:
            end = _End(names, 0, REFUSED.format(ids=", ".join(ids[:3]))) if ids else _End(names, 2, NOT_EXECUTED)
        if self._dd == JOB_LOG:  # nothing but the system writes there without a sign
            self._ends.append(end)
            return
        before = self._told.pop(names, None)
        if before and (before != end or number != "IEF472I"):  # which tells again what IEF450I told
            self._replaced += 1
        self._told[names] = end

    def _step_over(self, parts: list[str]) -> None:
        """z/OS says that a step is over. Its last word before that on the step's end is its own."""
        if len(parts) < 3 or parts[0].strip() != "STEP" or self._dd == JOB_LOG:
            return
        name = parts[1].strip()

        def its_name(one: tuple[str, ...]) -> bool:
            """A procedure's step without a name has none here, and in the other messages that of the calling step alone."""
            return name in one if name else len(one) < 2
        names = next((one for one in reversed(self._told) if its_name(one)), None)
        its = self._running if self._running and name in self._running else (name,) if name else ()
        end = self._told.pop(names) if names is not None else _End(its, 0, NO_WORD, its not in self._unsure)
        self._known, self._begun, self._job_ended, self._about = True, True, False, []
        self._not_confirmed()
        # While one step runs no other one ends.
        its_own = self._running in (None, end.names)
        if its_own and self._began_surely:
            self._ends.append(end)
        else:
            self._ends.append(end._replace(certain=False, kind=0))
            self._unsure.add(end.names)
        if its_own:
            self._running, self._began_surely = None, True

    def _not_located(self, number: str, text: str) -> None:
        """JES3 looks for the data sets of all steps before it starts a job. A job that started all the same was not refused."""
        if number in ("IAT4404", "IAT4405") and self._locate:
            self._refused[_End((self._locate,), 0, REFUSED.format(ids=number))] = None
        step = _LOCATE_RE.match(text) if number == "IAT4401" else None
        self._locate = step[1] if step else ""

    def lines(self, room: int, *, running: bool = False, files: int = 1) -> list[str]:
        """What to say before the log, in about `room` bytes; nothing of a file that shows nothing of the job."""
        if not self._known and not self._ends:
            return []
        said = [JOB_LINE.format(words=words, id=number) for number, words in self._of_job.items()]
        if self._dd != JOB_LOG and self._whole and self._job_ended and self._starts < 2 and all(end.certain for end in self._ends):
            last = max((at for at, end in enumerate(self._ends) if end.kind < 2), default=len(self._ends))
            behind = self._ends[last + 1:] if last < len(self._ends) and self._ends[last].how not in (NO_WORD, NO_END) else []
            ran = [end.shown for end in behind if end.kind == 3]
            if behind:
                said.append(BEHIND_LINE.format(step=self._ends[last].shown, ran=len(ran), left=len(behind) - len(ran),
                                               names=f" ({', '.join(ran)})" if 0 < len(ran) <= 8 else ""))
        if self._replaced:
            said.append(REPLACED_LINE.format(n=self._replaced))
        if self._dd == JOB_LOG and not any(end.kind in (1, 3) for end in self._ends):
            said.append(JOB_LOG_LINE)
        if self._starts > 1:
            said.append(RUNS_LINE.format(n=self._starts) + (RUNS_LISTED if self._dd != JOB_LOG else ""))
        if files > 1:
            said.append(FILES_LINE.format(n=files, dd=self._dd))
        if running and not self._job_ended:
            said.append(RUNNING_LINE)
        said.append((CUT_LINE if not self._whole else TO_THE_END_LINE if self._job_ended else NO_JOB_END_LINE).format(n=self._count))
        if not self._ends:
            return [NO_STEP_LINE.format(job=self._job), *said]
        unsure = sum(not end.certain for end in self._ends)
        head = STEPS_LINE.format(job=self._job, n=len(self._ends), unsure=UNSURE.format(n=unsure) if unsure else "")
        rows = [str(end) for end in self._ends]
        room -= sum(len(line.encode()) + 1 for line in (head, *said, NOT_CERTAIN_LINE))
        if sum(len(row.encode()) + 1 for row in rows) > room:
            room -= len(NOT_LISTED_LINE) + len(", ".join(KINDS)) + 20
        kept: set[int] = set()
        for at in sorted(range(len(rows)), key=lambda at: self._ends[at].kind):
            room -= len(rows[at].encode()) + 1
            if room < 0:
                break
            kept.add(at)
        left = Counter(end.kind for at, end in enumerate(self._ends) if at not in kept)
        if left:
            said.insert(0, NOT_LISTED_LINE.format(what=", ".join(KINDS[kind].format(n=left[kind]) for kind in sorted(left))))
        if unsure:
            said.insert(0, NOT_CERTAIN_LINE)
        return [head, *(rows[at] for at in sorted(kept)), *said]
