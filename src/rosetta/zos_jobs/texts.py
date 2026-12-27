"""What a person is told of a job, one fixed sentence for each outcome (ADR-0027; every text accepted 2026-12-25, but
those that only z/OSMF leads to, which are proposed and marked so, and those about dumps, all proposed 2026-12-26).

No text holds a server's reply. A sentence says what was seen, and a cause only where it was seen too. A job whose
submit was not confirmed is never told as one that did not run.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from rosetta.zos_jobs.connection import SOURCE_LINES_MAX
from rosetta.zos_jobs.ipcs import FIRST, LENGTH_MAX, SECTIONS
from rosetta.zos_jobs.reports import (
    DeleteReport,
    Dump,
    JobList,
    JobReport,
    Part,
    PartReport,
    Reason,
    SelfTest,
    Stage,
    State,
)
from rosetta.zos_jobs.results import LONGER, RESULT_MAX_MB, STEP

_REFUSED: dict[Reason, str] = {
    Reason.EMPTY: "There is no source to assemble.",
    Reason.TOO_MANY_LINES: f"The source has more than {SOURCE_LINES_MAX} lines, so it was not sent.",
    Reason.LINE_TOO_LONG: "Line {line} is longer than 80 characters, so the source was not sent.",
    Reason.CHARACTER: "Line {line} holds a tab or a character that the code page of {system} does not have, so the source "
                      "was not sent.",
    Reason.BAD_NAME: "One of the names is not a valid z/OS name, so nothing was sent.",
    Reason.BUSY: "Another job is being sent to {system}. Try again in a moment.",
    Reason.NO_SESSION: "All sessions that this service may have with {system} are in use, so nothing was sent. Try again in a moment.",
    Reason.TOO_MANY_KEPT: "{system} already keeps as many jobs as it may, and each goes after a day. Nothing was sent. To free a place, ask: "
                          "jobs on {system}, then: delete, with the id of one that nobody needs.",
    Reason.UNKNOWN_ID: "Nothing is kept on {system} under this id. What a job left goes after a day, or when somebody deletes it.",
    Reason.LOGON_REFUSED: "{system} refused the logon of this service. No other logon is sent until an operator acts. "
                          "This request sent no job.",
    Reason.LOGON_STOPPED: "This service sends no logon to {system} until an operator acts. Its log says why. This request "
                          "sent no job.",
    Reason.TLS: "The secure connection to {system} failed. This request sent no job.",
    Reason.NO_TIME: "The time of this request was over before {system} had answered everything. This request sent no job.",
    Reason.NO_ANSWER: "There was no working connection to {system}. This request sent no job.",
    Reason.FTP_FAILED: "{system} did not do a step that is needed. This request sent no job.",
    Reason.NO_SPACE: "There is no space in the work area of {system}. This request sent no job.",
    Reason.WRITE_FAILED: "{system} did not store the source. This request sent no job.",
    Reason.READ_BACK_DIFFERS: "The source arrived changed on {system}, first in line {line}. This request sent no job.",
    Reason.BAD_SECTION: f"A section of a dump is one of: {', '.join(SECTIONS)}. where, code and storage need an address and an asid in "
                        f"hexadecimal, and code and storage take a length up to {LENGTH_MAX}. Nothing was sent.",
}

_NO_OUTCOME: dict[Reason | None, str] = {
    Reason.NO_RETURN_CODE: "but its listing stops before the assembler's return code. More may be flagged than its messages "
                           "say.",
    Reason.NO_MESSAGES: "but its listing stops before the assembler's return code and there are no messages to read, so what "
                        "was flagged is not known.",
    Reason.NO_SOURCE: "and left no disassembled source.",
}
_PARTS: dict[Part, str] = {"LIST": "listing", "MSGS": "output of messages", "DSM": "disassembled source", "LOG": "log"}
# What stands at the end of a job that JES shows, but not its output.
_NOT_SHOWN: dict[Reason | None, str] = {
    Reason.NO_OUTPUT: "The job {id} ended on {system}, but none of its output is visible to this service. Ask again: result of {id}. "
                      "If it stays so, its output class can be a held one, or one whose output is printed or deleted at once. The "
                      "class is MSGCLASS in the JOB statement that the site wrote.",
    Reason.NOT_OURS: "What stands on the spool of {system} under the job's number does not name {id}, so it is not shown.",
    Reason.NO_NUMBER: "The job {id} ended on {system}, but its number is not known, so its output cannot be read. Look on {system} "
                      "for the job whose JOB statement names {id}.",
    Reason.NO_KIND: "The job {id} ended on {system}, but its id does not say whether it assembled or disassembled, so nothing is said "
                    "of its output, and nothing was deleted.",
}


_LEVEL = ("The dump is of z/OS {its}, and this IPCS is of z/OS {own}: what it shows can be wrong or missing. An operator can give it the "
          "libraries of that level.")
_SAYS = {
    "BLS18451I": "IPCS cannot say what lies at this address.",
    "BLS18100I": "Some storage that IPCS looked for is not in the dump.",
    "BLS21101I": "The directory that IPCS needs was in use.",
}
_NO_REPORT = (" It can be that the data set is not there, that this service may not read it, or that it is no dump for IPCS: the output of "
              "SYSUDUMP, SYSABEND and CEEDUMP is text, to be read as the output of its job.")
_NO_DIRECTORY = (" z/OS reported an error with the directory that IPCS needs, a VSAM data set under the prefix of this service. Show the "
                 "message to an operator.")
_NO_IPCS = " z/OS did not find the command IPCS. Show this to an operator."
# What the code of an abnormal end means, and what can be done.
_NO_TIME = (" Its processor time was used up. The step asks for 5 minutes; a TIME on the JOB statement can allow less. Show this to an "
            "operator.")
_NO_STORAGE = (" z/OS had not enough storage for it. The step asks for 128 MB; a REGION on the JOB statement can allow less. Show this to an "
               "operator.")
_ABENDS = {"S322": _NO_TIME, "S80A": _NO_STORAGE, "S822": _NO_STORAGE, "S878": _NO_STORAGE}


def _ended_abnormally(report: JobReport) -> str:
    """Of a job that read a dump: what ended abnormally, and what can be done. Empty where nothing says so."""
    command, code = (report.dump.stopped if report.dump else None) or ("", "")
    if text := _abends(report):
        code = next((step.abend for step in report.steps if step.name == STEP["dump"] and step.abend), report.abend or "")
    elif command:
        text = f" The command {command} ended abnormally{f', code {code}' if code else ''}."
    more = " Ask: log of {id}." if report.log_read else " The job's own log may say more."
    return text and text + _ABENDS.get(code, more)


def _why_nothing(report: JobReport, dump: Dump) -> str:
    """Why IPCS made no report: what is known, and only where nothing is, what can be."""
    if ended := _ended_abnormally(report):
        return ended
    if dump.cut:
        return f" {LONGER}something can be missing."
    if "BLS21101I" in dump.codes:  # its sentence says it
        return " Order it again in a few minutes." if report.look_again else ""
    if any(code.startswith("IDC3") for code in dump.codes):
        return _NO_DIRECTORY
    if dump.no_ipcs:
        return _NO_IPCS
    if any(step.name == STEP["dump"] and step.code is None for step in report.steps):
        return f"{_step(report)} Ask: log of {{id}}."
    if dump.section:
        return "" if any(code in _SAYS for code in dump.codes) else _step(report)
    return _step(report) + _NO_REPORT


def _dump(report: JobReport, job: str) -> str:
    """What a job that read a dump found, before the facts themselves (ADR-0032)."""
    dump = report.dump
    assert dump is not None
    name = f" {dump.name}" if dump.name else ""
    says = [_SAYS[code] for code in dump.codes if code in _SAYS]
    if dump.level == "differs":
        says.append(_LEVEL.format(its=dump.its_level or "another level", own=dump.ipcs_level or "its own level"))
    if dump.nothing:
        what = f"no report of {dump.missing[0]} from" if dump.section else "no report of"
        listed = " What it said is below." if report.text else " It left no message."
        return " ".join([f"IPCS made {what} the dump{name} on {{system}}{job}.{listed}", *says]) + _why_nothing(report, dump)
    if dump.level is None:
        says.append("IPCS does not say whether its level fits the dump.")
    if not dump.whole:
        says.append((f"{LONGER}something can be missing." if dump.cut else
                     "The output stops before the end of the IPCS session, so something can be missing.") + _ended_abnormally(report))
    if dump.section:
        customer = " It can hold data of customers." if dump.storage else ""
        return " ".join([f"The section {dump.section} of the dump{name} on {{system}}{job}.{customer}", *says])
    if not dump.abend:
        says.append(f"It names no abend code{': a dump that an operator or a trap asked for has none' if dump.whole else ''}.")
    if dump.missing:
        says.append(f"IPCS made no report of {' and '.join(dump.missing)}." + (
            " Only a program under Language Environment has a traceback." if dump.whole and FIRST["CEEDUMP"].says in dump.missing else ""))
    if report.look_again and dump.at and dump.asid and dump.name:
        says.append(f"What lies at the address of the PSW: read dump {dump.name} on {{system}}, section where {dump.at} asid {dump.asid}.")
    if report.look_again:
        says.append(f"More sections: {', '.join(SECTIONS)}.")
    return " ".join([f"First look at the dump{name} on {{system}}{job}.", *says, "The reports themselves: listing of {id}."])


def told(report: JobReport) -> str:
    text = _outcome(report)
    if report.kind == "dump":
        text = text.replace("The source", "The order").replace("the source", "the order")
    text = text.format(system=report.system, line=report.line, id=report.job_id)
    return " ".join([text, *report.notes])


def _outcome(report: JobReport) -> str:
    job = f", job {report.job}" if report.job else ""
    match report.state:
        case State.REFUSED:
            return _REFUSED[report.reason or Reason.FTP_FAILED]
        case State.WRITTEN if report.reason is Reason.SUBMIT_REFUSED:
            return "{system} did not take the job. The source was stored, and nothing ran."
        case State.WRITTEN if report.reason is Reason.FTP_FAILED:
            return "{system} did not confirm that it takes jobs. The source was stored, and nothing ran."
        case State.WRITTEN if report.reason is Reason.NO_TIME:
            return "The time of this request was over before the job was sent. The source was stored, and nothing ran."
        case State.WRITTEN:
            return "The connection to {system} failed before the job was sent. The source was stored, and nothing ran."
        case State.LOST:
            return ("There is no result of {id} after 30 minutes. The job may have been cancelled or held, or it could not "
                    "start. Look on {system} for the job whose JOB statement names {id}.")
        case State.FINISHED if report.reason is Reason.TOO_LONG:
            return (f"The job {{id}} ended on {{system}}{job}. Its result is longer than the {RESULT_MAX_MB} MB this service "
                    "reads, so its outcome is not known. Its parts can still be read.")
        case State.FINISHED if report.reason in _NOT_SHOWN:
            return _NOT_SHOWN[report.reason]
        case State.FINISHED:
            return f"The job {{id}} ended on {{system}}{job}, but its result was not read to the end. Ask again: result of {{id}}."
        case State.READ if report.reason is Reason.CANCELLED:
            again = " If nobody meant to cancel it, order it again." if report.kind == "dump" and report.look_again else ""
            return f"The job {{id}} was cancelled on {{system}}{job}.{_abends(report)}{again}"
        case State.READ if report.reason is Reason.JCL_ERROR:
            return (f"The job {{id}} did not run as a whole on {{system}}{job}: the system reports a JCL error. It uses the same words "
                    "for a job that was cancelled while it waited. Ask: log of {id}.")
        case State.READ if report.reason is Reason.INCOMPLETE:
            return (f"The job {{id}} ended on {{system}}{job} and left a disassembled source, but there is no sign that the disassembler "
                    f"ended with return code 0, so the source may be incomplete.{_step(report)}{_listing(report)}")
        case State.READ if report.reason is Reason.MISSING:
            return (f"The job {{id}} ended on {{system}}{job}, but {_not_visible(report)}.{_may_be_gone(report)}"
                    f"{(report.dump and _ended_abnormally(report)) or _step(report)}"
                    f"{_listing(report) if report.text else ''}")
        case State.READ if report.reason in _NO_OUTCOME:
            return f"The job {{id}} ended on {{system}}{job}, {_NO_OUTCOME[report.reason]}{_listing(report)}{_step(report)}"
        case State.READ if report.dump is not None:
            return _dump(report, job)
        case State.READ if report.return_code is None:
            return f"Disassembled on {{system}}{job}.{_abends(report)}{_also_missing(report)}"
        case State.READ:
            count = report.flagged
            flagged = "" if count is None else f", {count or 'no'} statement{'' if count == 1 else 's'} flagged"
            return f"Assembled on {{system}}{job}: return code {report.return_code}{flagged}.{_abends(report)}{_also_missing(report)}"
        case State.LATE if report.reason is Reason.HELD:
            return f"The job {{id}} is held on {{system}}{job} and has not started. Ask again: result of {{id}}."
        case _ if report.reason is Reason.REPLY_LOST:
            return ("The job was being sent to {system}, and no confirmation came. It is not known whether the job ran. "
                    "It was not sent again. Ask: result of {id}.")
        case _ if report.reason is Reason.NOT_CONFIRMED:
            return ("The job was sent to {system}, and the answer was no confirmation. It is not known whether the job ran. "
                    "It was not sent again. Ask: result of {id}.")
        case State.ACCEPTED if report.submitted == "yes":
            return (f"The job was sent to {{system}}{job}. This request could not see whether it ended. "
                    "Ask: result of {id}.")
        case State.ACCEPTED:
            return "This request could not see whether the job {id} ended on {system}. Ask again: result of {id}."
        case _ if report.submitted == "yes":
            return f"The job was sent to {{system}}{job}, and there is no sign yet that it ended. Ask: result of {{id}}."
        case _:
            return "There is no sign yet that the job {id} ended on {system}. It may not have started. Ask again: result of {id}."


def shown(report: JobReport) -> list[str]:
    """What stands under the sentence: the assembler's messages by the user's line, then the text that the job left. All of it
    comes from the source or the system, so whoever shows it marks it as data."""
    lines = []
    for one in report.messages:
        place = (f"Line {one.line}: " if one.line else f"{one.origin}, record {one.origin_record}: " if one.origin else "")
        lines.append(f"{place}{one.code} {one.text}".rstrip())
    text = report.text or (() if report.messages else report.terminal)
    return [*lines, *([""] if lines and text else []), *text]


def next_page(report: JobReport) -> str:
    """How to go on where `shown` holds the first page only."""
    if not report.more:
        return ""
    part = ("log" if report.reason in (Reason.CANCELLED, Reason.JCL_ERROR) else
            "source" if report.kind == "disassemble" and report.reason in (None, Reason.INCOMPLETE) else "listing")
    return f"This is its first page. For the next one ask: {part} of {report.job_id} page 2."


def _abends(report: JobReport) -> str:
    steps = "".join(f" Step {step.name} ended abnormally, code {step.abend}." for step in report.steps if step.abend)
    return steps or (f" The job ended abnormally, code {report.abend}." if report.abend else "")  # proposed 2026-12-27


def _step(report: JobReport) -> str:
    """What the log says of the step that does the work, and every abnormal end."""
    assert report.kind is not None
    name = STEP[report.kind]
    if not report.log_read:
        return " The job's own log may say why."
    step = next((step for step in report.steps if step.name == name), None)
    if step is None:
        return f"{_abends(report)} The job's log does not show how step {name} ended."
    if step.code is not None and step.listed:
        return f"{_abends(report)} Step {name} ended with return code {step.code}."  # proposed 2026-12-25
    if step.code is not None:
        return f"{_abends(report)} The job's log shows return code {step.code} for step {name}."
    return _abends(report) + ("" if step.abend else f" Step {name} was not run.")


def _not_visible(report: JobReport) -> str:
    parts = " and ".join(f"its {_PARTS[part]}" for part in report.missing)
    return f"{parts} {'is' if len(report.missing) == 1 else 'are'} not visible to this service"


def _also_missing(report: JobReport) -> str:
    text = _not_visible(report) if report.missing else ""
    return f" {text[0].upper()}{text[1:]}." if text else ""


def _may_be_gone(report: JobReport) -> str:
    """Said only where the log shows that the step wrote it: a listing is there after every return code, a source after 0."""
    assert report.kind is not None
    code = next((step.code for step in report.steps if step.name == STEP[report.kind]), None)
    if code is None or (code != 0 and "LIST" not in report.missing):
        return ""
    return (f" {'It' if len(report.missing) == 1 else 'They'} can have been printed or deleted. The output class is MSGCLASS in the JOB "
            "statement that the site wrote.")


def _listing(report: JobReport) -> str:
    """Where a report has to send its reader on to the listing."""
    if "LIST" in report.missing:
        return _also_missing(replace(report, missing=("LIST",)))
    if report.reason is Reason.INCOMPLETE or report.text:
        return " Ask: listing of {id}."
    return " Its listing is empty."


_NO_PART: dict[Reason, str] = {
    Reason.MISSING: "The job {id} has no {part} that this service can see on {system}, or it is shorter.",
    Reason.NOT_ENDED: "The job {id} has not ended on {system}, so its {part} cannot be read yet.",
    Reason.NOT_READ: "The {part} of {id} was not read to its end, so nothing of it is shown. Ask again.",
    Reason.TOO_LONG: f"The {{part}} of {{id}} is longer than the {RESULT_MAX_MB} MB this service reads.",
}


def told_part(report: PartReport, system: str, job_id: str, part: Part, number: int) -> str:
    if report.reason is None:
        place = f", page {number}" if report.more or number > 1 else ""
        more = f" For the next page ask: {_PARTS[part].split()[-1]} of {job_id} page {number + 1}." if report.more else ""
        return " ".join([f"The {_PARTS[part]} of {job_id} on {system}{place}.{more}", *report.notes])
    text = _NO_PART.get(report.reason) or _NOT_SHOWN.get(report.reason) or _REFUSED.get(report.reason) or _REFUSED[Reason.FTP_FAILED]
    return text.format(system=system, id=job_id, part=_PARTS[part])


_ENDS = {"ended": "ended", "waiting": "no sign of its end yet", "no_end": "no sign of its end after 30 minutes"}
_KINDS = {"assemble": "assembly", "disassemble": "disassembly", "dump": "dump", "self-test": "self-test", None: "another kind of job"}


def rows_of(jobs: JobList) -> list[dict[str, Any]] | None:
    """The jobs for a list that holds those of other systems too; None when they could not be read."""
    return None if jobs.reason is not None else [
        {"at": row.sent.timestamp(), "what": _KINDS[row.kind], "state": _ENDS[row.state], "id": row.job_id} for row in jobs.rows]


def told_jobs(jobs: JobList) -> list[str]:
    """A line of its own for each job. It names nobody: this service does not know who sent a job."""
    if jobs.reason is not None:
        return [_REFUSED.get(jobs.reason, _REFUSED[Reason.FTP_FAILED]).format(system=jobs.system)]
    if not jobs.rows:
        return [f"This service keeps no job on {jobs.system}."]
    return [f"Jobs of this service kept on {jobs.system}: {len(jobs.rows)} of at most {jobs.most}. Each goes after a day."] + [
        f"{row.job_id}: {_KINDS[row.kind]}, sent {row.sent:%Y-%m-%d %H:%M} UTC, {_ENDS[row.state]}{f', job {row.job}' if row.job else ''}"
        for row in jobs.rows]


def told_delete(report: DeleteReport) -> str:
    match report.reason:
        case None if report.left:
            text = "The job {id} was deleted on {system}. {left} of its data sets could not be; they go after a day."
        case None:
            text = "What the job {id} left on {system} was deleted."
        case Reason.IN_USE:
            text = "Somebody reads the job {id} just now, so nothing was deleted. Try again in a moment."
        case Reason.NOT_ENDED:
            text = "The job {id} has not ended on {system}, so nothing was deleted."
        case Reason.NOT_SEEN:
            text = "There is no sign yet that the job {id} ended on {system}, so nothing was deleted. After 30 minutes it can be."
        case Reason.NOT_DELETED if not report.begun:
            text = "{system} refused to delete what the job {id} left. Nothing was deleted."
        case Reason.DELETION_ASKED:  # proposed 2026-12-25
            text = ("The deletion of {id} on {system} was asked for, and its output was still there when this request ended. "
                    "Ask again: delete {id}.")
        case _ if report.begun:
            text = "The deletion of {id} on {system} was not finished. Ask again: delete {id}."
        case _:
            text = _REFUSED.get(report.reason, _REFUSED[Reason.FTP_FAILED])
    return text.format(id=report.job_id, system=report.system, left=report.left)


_STAGES: dict[Stage, str] = {
    Stage.LOGON: "Logon",
    Stage.CREATE: "Data set created",
    Stage.READ_BACK: "Data set read back",
    Stage.ERASE: "Data set deleted",
    Stage.SUBMIT: "Submit",
    Stage.JOB_SEEN: "Job seen",
    Stage.OUTPUT_SEEN: "Output seen",
    Stage.OUTPUT_READ: "Output read",
    Stage.DELETE: "Output deleted",
}
_FAILED: dict[Reason, str] = {
    Reason.BUSY: "another job of this service is being sent; try again in a moment",
    Reason.LOGON_REFUSED: "the logon was refused; no other is sent until an operator acts",
    Reason.LOGON_STOPPED: "no logon is sent until an operator acts; the log says why",
    Reason.TLS: "the secure connection failed",
    Reason.NO_ANSWER: "the connection failed or ended",
    Reason.NO_TIME: "the time of the test was over",
    Reason.FTP_FAILED: "the server did not do a step that is needed",
    Reason.NO_SESSION: "all sessions that this service may have are in use; try again in a moment",
    Reason.SUBMIT_REFUSED: "the server refused the job",
    Reason.REPLY_LOST: "no confirmation came; the job may run",
    Reason.NOT_CONFIRMED: "the answer was no confirmation; the job may run",
    Reason.NOT_SEEN: "the job was not seen in time; it can still wait, or this user may not see it",
    Reason.NOT_ENDED: "the job was seen, but did not end in time",
    Reason.NO_OUTPUT: "the job ended, but its output is not visible; look at the output class, MSGCLASS in the JOB statement",
    Reason.NOT_OURS: "what stands under the job's number is not this job",
    Reason.NOT_READ: "the output was not read to its end",
    Reason.TOO_LONG: "the output is longer than the one line it should be",
    Reason.READ_BACK_DIFFERS: "what came back is not what was sent",
    Reason.NO_RECORD: "the output is right, but the job's last step did not write its record under the prefix",
    Reason.NOT_DELETED: "the server did not delete everything; this user may lack the right to delete",
    Reason.DELETION_ASKED: "the deletion was asked for, and the output was still there when the test ended",  # proposed 2026-12-25
    Reason.NO_SPACE: "there is no space for it",
    Reason.WRITE_FAILED: "the server refused to create a data set under the prefix; this user may lack the right, or the first part of "
                         "the name has no catalog of its own",
    Reason.NO_CATALOG: "the server refused to create a data set under the prefix, and its reply speaks of a catalog; the first part of "
                       "the name may have none of its own",
    Reason.NOT_FOUND: "the server took the data set but does not give it back; this user may lack the right to read it, or it was "
                      "not cataloged because the first part of the name has no catalog of its own",
}


_REMARKS: dict[Reason, str] = {
    Reason.NO_STEP_CODES: "The job log does not show the steps' return codes, so every disassembled source will be told as one that may "
                          "be incomplete. MSGLEVEL or JESLOG in the JOB statement, or the system's default for them, can leave them out.",
    Reason.COND: "The JOB statement has COND=, which can end a job after a return code, before its last step writes the finished "
                 "record. A job without that record can be told as late, and later as lost.",
}


def told_test(test: SelfTest) -> list[str]:
    """One line for each stage of the self-test, then one for each remark."""
    lines = [f"Self-test on {test.system}, id {test.job_id}" + (f", job {test.job}:" if test.job else ":")]
    for stage in Stage:
        if stage in test.done:
            result = "ok"
        elif stage is test.failed:
            how = "not tried" if test.reason is Reason.BUSY else "failed"
            result = f"{how}: {_FAILED[test.reason or Reason.FTP_FAILED]}"
        else:
            result = "not tried"
        lines.append(f"{_STAGES[stage]}: {result}")
    return lines + [f"Note: {_REMARKS[remark]}" for remark in test.remarks]
