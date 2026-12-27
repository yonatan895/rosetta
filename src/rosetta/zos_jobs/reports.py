"""What a call says of a job (ADR-0027). `texts.told` has the sentence for each."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal

from rosetta.zos_jobs.joblog import Step
from rosetta.zos_jobs.messages import AssemblerMessage

type Kind = Literal["assemble", "disassemble", "dump"]
type Part = Literal["LIST", "MSGS", "DSM", "LOG"]


class State(StrEnum):
    REFUSED = "refused"  # nothing was submitted; at most a source is left, which the cleaning takes
    WRITTEN = "written"  # the source is on z/OS and reads back the same; the job was not submitted
    ACCEPTED = "accepted"  # sent, or perhaps sent; this call could not see whether it ended
    FINISHED = "finished"  # the job ended; its result was not read to its end, so nothing is said of it
    READ = "read"
    LATE = "late"  # sent, or perhaps sent; the system was asked and shows no end of it
    LOST = "lost"  # no end of it is seen half an hour after the id was made


class Reason(StrEnum):
    EMPTY = "empty"
    TOO_MANY_LINES = "too_many_lines"
    LINE_TOO_LONG = "line_too_long"
    CHARACTER = "character"
    BAD_NAME = "bad_name"
    BUSY = "busy"
    TOO_MANY_KEPT = "too_many_kept"
    NO_SESSION = "no_session"  # all sessions that this service may have are in use
    UNKNOWN_ID = "unknown_id"
    LOGON_REFUSED = "logon_refused"
    LOGON_STOPPED = "logon_stopped"  # no logon was sent; the bridge's breaker logs which of its reasons it was
    TLS = "tls"
    NO_ANSWER = "no_answer"
    NO_TIME = "no_time"  # the caller's time was over; nothing is known against the system
    FTP_FAILED = "ftp_failed"
    NO_SPACE = "no_space"
    WRITE_FAILED = "write_failed"
    READ_BACK_DIFFERS = "read_back_differs"
    SUBMIT_REFUSED = "submit_refused"
    REPLY_LOST = "reply_lost"
    NOT_CONFIRMED = "not_confirmed"  # the submit was answered, with an error or without a job's number
    HELD = "held"
    NOT_SEEN = "not_seen"  # the self-test's job was not listed in time
    NOT_ENDED = "not_ended"
    NO_RECORD = "no_record"
    NOT_DELETED = "not_deleted"
    DELETION_ASKED = "deletion_asked"  # the system took the order, and the output was still there at the end of the call
    IN_USE = "in_use"  # somebody reads or deletes the job just now
    NO_CATALOG = "no_catalog"
    NOT_FOUND = "not_found"  # what was just stored
    NOT_READ = "not_read"
    TOO_LONG = "too_long"
    NO_OUTPUT = "no_output"  # the job ended, and JES shows this user none of its output
    NOT_OURS = "not_ours"  # what stands under the job's number does not name this job
    NO_NUMBER = "no_number"  # the job ended, and its number, which its output is asked by, is not known
    NO_KIND = "no_kind"  # the id does not say what the job was for
    MISSING = "missing"  # an output that this kind of job makes is not there for this user to read
    NO_STEP_CODES = "no_step_codes"
    COND = "cond"
    NO_RETURN_CODE = "no_return_code"
    NO_MESSAGES = "no_messages"  # neither a return code nor messages
    NO_SOURCE = "no_source"
    INCOMPLETE = "incomplete"  # a disassembled source without a proof that the disassembler ended with 0
    JCL_ERROR = "jcl_error"
    CANCELLED = "cancelled"
    BAD_SECTION = "bad_section"  # an order for a report of a dump that is none
    NO_REPORT = "no_report"  # IPCS made none of the reports that were asked for


class Refused(Exception):
    """A reason to stop, with the user's line it is about."""

    def __init__(self, reason: Reason, line: int | None = None) -> None:
        super().__init__(reason.value)
        self.reason = reason
        self.line = line


@dataclass(frozen=True, slots=True)
class Dump:
    """What a job's look at a dump led to (ADR-0032). `missing` and `codes`: the reports that IPCS did not make, in words, and the
    numbers of the messages it gave."""

    name: str | None
    section: str | None  # None: the first look
    level: str | None  # "same" or "differs", as IPCS says it; None where it says neither
    its_level: str
    ipcs_level: str
    codes: tuple[str, ...]
    missing: tuple[str, ...]
    nothing: bool  # none of the reports
    whole: bool  # the session came to its end
    storage: bool  # it was asked for a report that can show storage
    abend: bool
    at: str  # the address in the PSW of the error, and its address space
    asid: str
    stopped: tuple[str, str] | None = None  # the command that ended abnormally within the step, and its code or ""
    no_ipcs: bool = False  # TSO knows no such command
    cut: bool = False  # the listing goes on behind the most that is read


@dataclass(frozen=True, slots=True)
class JobReport:
    """What is known of one job when the call ends. `submitted` is "unknown" after a submit without a confirmation
    until the end of the job is seen."""

    state: State
    system: str
    submitted: Literal["no", "yes", "unknown"] = "no"
    job_id: str | None = None
    job: str | None = None  # the number JES gave
    reason: Reason | None = None
    line: int | None = None  # the user's line that a refusal is about
    notes: tuple[str, ...] = ()
    return_code: int | None = None
    flagged: int | None = None
    messages: tuple[AssemblerMessage, ...] = ()
    kind: Kind | None = None
    missing: tuple[Part, ...] = ()  # what this kind of job makes and this user is not shown
    log_read: bool = False
    steps: tuple[Step, ...] = ()  # from the job's log, where it can be read, and from the list of jobs
    abend: str | None = None  # of the job, as that list has it
    terminal: tuple[str, ...] = ()  # the assembler's short output, as it stands
    text: tuple[str, ...] = ()  # a disassembly's source, or a listing or job log that has to tell the outcome: its first part
    more: bool = False  # `part` has more of `text`
    looked_at: datetime | None = None
    dump: Dump | None = None
    look_again: bool = True  # this system reads dumps now, so another look can be ordered


class Stage(StrEnum):
    """The stages of the self-test, in order."""

    LOGON = "logon"
    CREATE = "create"
    READ_BACK = "read_back"
    ERASE = "erase"
    SUBMIT = "submit"
    JOB_SEEN = "job_seen"
    OUTPUT_SEEN = "output_seen"
    OUTPUT_READ = "output_read"
    DELETE = "delete"


@dataclass(frozen=True, slots=True)
class SelfTest:
    """`done` holds the stages that worked. `reason` says why the next one did not; those behind it were not tried.
    `remarks` are about the site's JOB statement and fail nothing."""

    system: str
    job_id: str
    job: str | None
    done: tuple[Stage, ...]
    reason: Reason | None = None
    remarks: tuple[Reason, ...] = ()

    @property
    def failed(self) -> Stage | None:
        return next((stage for stage in Stage if stage not in self.done), None)


@dataclass(frozen=True, slots=True)
class PartReport:
    """`lines` with `more` false are the last ones. A piece of a page is never given: then `reason` is set."""

    lines: tuple[str, ...]
    more: bool
    reason: Reason | None = None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class JobRow:
    job_id: str
    kind: Kind | Literal["self-test"] | None  # None: one that this release does not know
    sent: datetime
    job: str | None  # the number JES gave, where it is kept
    state: Literal["ended", "waiting", "no_end"]


@dataclass(frozen=True, slots=True)
class JobList:
    system: str
    rows: tuple[JobRow, ...] = ()
    most: int = 0
    reason: Reason | None = None


@dataclass(frozen=True, slots=True)
class DeleteReport:
    """`begun`: something of the job was gone before the `reason` came, so nothing is told of it any more."""

    system: str
    job_id: str
    reason: Reason | None = None
    left: int = 0  # data sets that could not be deleted
    begun: bool = False
