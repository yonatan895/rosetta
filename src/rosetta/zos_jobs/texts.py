"""What a person is told of a job, one fixed sentence for each outcome (ADR-0027; every text proposed 2026-12-24).

No text holds a server's reply. A sentence says what was seen, and a cause only where it was seen too. A job whose
submit was not confirmed is never told as one that did not run.
"""

from __future__ import annotations

from rosetta.zos_jobs.service import RESULT_MAX_MB, JobReport, Reason, State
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
    Reason.LOGON_REFUSED: "{system} refused the logon of this service. No other logon is sent until an operator acts. "
                          "This request sent no job.",
    Reason.LOGON_STOPPED: "This service sends no logon to {system} until an operator acts. Its log says why. This request "
                          "sent no job.",
    Reason.NO_PASSWORD: "The logon to {system} is not set up. This request sent no job.",
    Reason.TLS: "The secure connection to {system} failed. This request sent no job.",
    Reason.NO_ANSWER: "There was no working connection to {system}. This request sent no job.",
    Reason.FTP_FAILED: "The FTP server of {system} did not do a step that is needed. This request sent no job.",
    Reason.NO_SPACE: "There is no space in the work area of {system}. This request sent no job.",
    Reason.WRITE_FAILED: "{system} did not store the source. This request sent no job.",
    Reason.READ_BACK_DIFFERS: "The source arrived changed on {system}, first in line {line}. This request sent no job.",
}

_NO_OUTCOME: dict[Reason | None, str] = {
    Reason.NO_RETURN_CODE: "but its listing stops before the assembler's return code. More may be flagged than its messages "
                           "say.",
    Reason.NO_MESSAGES: "but its listing stops before the assembler's return code and its messages are missing, so what was "
                        "flagged is not known.",
    Reason.NO_SOURCE: "and left no disassembled source.",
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
            return "The FTP server of {system} did not confirm that it takes jobs. The source was stored, and nothing ran."
        case State.WRITTEN:
            return "The connection to {system} failed before the job was sent. The source was stored, and nothing ran."
        case State.LOST:
            return ("There is no result of {id} after 30 minutes. The job may have been cancelled or held, or it could not "
                    "start. Look on {system} for the job with the programmer name {id}.")
        case State.FINISHED if report.reason is Reason.TOO_LONG:
            return (f"The job {{id}} ended on {{system}}{job}. Its result is longer than the {RESULT_MAX_MB} MB this service "
                    "reads, so its outcome is not known. Its parts can still be read.")
        case State.FINISHED:
            return f"The job {{id}} ended on {{system}}{job}, but its result was not read to the end. Ask again: result of {{id}}."
        case State.READ if report.reason in _NO_OUTCOME:
            listing = " Ask: listing of {id}." if report.text else " Its listing is empty."
            return f"The job {{id}} ended on {{system}}{job}, {_NO_OUTCOME[report.reason]}{listing} The job's own log may say why."
        case State.READ if report.return_code is None:
            return f"Disassembled on {{system}}{job}."
        case State.READ:
            count = report.flagged
            flagged = "" if count is None else f", {count or 'no'} statement{'' if count == 1 else 's'} flagged"
            return f"Assembled on {{system}}{job}: return code {report.return_code}{flagged}."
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
