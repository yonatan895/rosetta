"""What a person is told of a job, one fixed sentence for each outcome (ADR-0027; every text proposed 2026-12-24).

No text holds a server's reply. A job whose submit was not answered is never told as one that did not run.
"""

from __future__ import annotations

from rosetta.zos_jobs.service import JobReport, Reason, State
from rosetta.zos_jobs.session import SOURCE_LINES_MAX

_REFUSED: dict[Reason, str] = {
    Reason.EMPTY: "There is no source to assemble.",
    Reason.TOO_MANY_LINES: f"The source has more than {SOURCE_LINES_MAX} lines, so it was not sent.",
    Reason.LINE_TOO_LONG: "Line {line} is longer than 80 characters, so the source was not sent.",
    Reason.CHARACTER: "Line {line} holds a tab or a character that the code page of {system} does not have, so the source "
                      "was not sent.",
    Reason.BAD_NAME: "One of the names is not a valid z/OS name, so nothing was sent.",
    Reason.BUSY: "Another job is being sent to {system}. Try again in a moment.",
    Reason.TOO_MANY_KEPT: "{system} already keeps as many jobs as it may. Each is deleted after a day. Nothing was sent.",
    Reason.UNKNOWN_ID: "Nothing is kept on {system} under this id. Results are deleted after a day.",
    Reason.LOGON_STOPPED: "{system} refused the logon, or logons are stopped after a refused one. An operator must act. "
                          "This request sent no job.",
    Reason.NO_PASSWORD: "The logon to {system} is not set up. This request sent no job.",
    Reason.TLS: "The connection to {system} could not be verified. This request sent no job.",
    Reason.NO_ANSWER: "{system} did not answer. This request sent no job.",
    Reason.FTP_FAILED: "The FTP server of {system} did not do a step that is needed. This request sent no job.",
    Reason.NO_SPACE: "There is no space in the work area of {system}. This request sent no job.",
    Reason.WRITE_FAILED: "{system} did not store the source. This request sent no job.",
    Reason.READ_BACK_DIFFERS: "The source arrived changed on {system}, first in line {line}. This request sent no job.",
}


def told(report: JobReport) -> str:
    text = _outcome(report).format(system=report.system, line=report.line, id=report.job_id)
    return " ".join([text, *report.notes])


def _outcome(report: JobReport) -> str:
    job = f", job {report.job}" if report.job else ""
    match report.state:
        case State.REFUSED:
            return _REFUSED[report.reason or Reason.FTP_FAILED]
        case State.WRITTEN if report.reason is Reason.SUBMIT_REFUSED:
            return "{system} did not take the job. The source was stored, and nothing ran."
        case State.WRITTEN if report.reason is Reason.FTP_FAILED:
            return "The FTP server of {system} does not take jobs now. The source was stored, and nothing ran."
        case State.WRITTEN:
            return "The connection to {system} ended before the job was sent. Nothing ran."
        case State.LOST:
            return ("There is no result of {id} after 30 minutes. The job may have been cancelled or held, or it could not "
                    "start. Look on {system} for the job with the programmer name {id}.")
        case State.FINISHED:
            return "The job {id} finished on {system}, but its result could not be read. Ask: result of {id}."
        case State.READ if report.reason is Reason.NO_RETURN_CODE:
            return (f"The job {{id}} ended on {{system}}{job}, without a return code in its listing: its program ended "
                    "abnormally, or the listing was cut. The job's own log may say why, for example a refused access.")
        case State.READ if report.return_code is None:
            return f"Disassembled on {{system}}{job}."
        case State.READ:
            count = report.flagged or 0
            return (f"Assembled on {{system}}{job}: return code {report.return_code}, "
                    f"{count or 'no'} statement{'' if count == 1 else 's'} flagged.")
        case _ if report.reason is Reason.REPLY_LOST:
            return ("The connection to {system} ended while the job was being sent. It is not known whether the job ran. "
                    "It was not sent again. Ask: result of {id}.")
        case _ if report.submitted == "yes":
            return f"The job was sent to {{system}}{job}, and has not finished. Ask: result of {{id}}."
        case _:
            return "The job {id} has not finished on {system}, or has not started. Ask again: result of {id}."
