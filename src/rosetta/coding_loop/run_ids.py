"""The names of the runs that a worker orders (ADR-0028): made here for the worker, and recognised here for the tools that read z/OS.

A run holds the input and the output of a test, and that test may be held back from the model. So no tool that a model can use shows a data
set or a job of a run. Standard library only, so that any process can ask.
"""

from __future__ import annotations

import re
import secrets
import string
from typing import NamedTuple

_ANY = string.digits + string.ascii_uppercase
# An id by its characters. The G stands where an assembly has its A (`zos_jobs/service.py`). A job has its prefix, one to four characters, and
# the end of the id in its name. So the 9 tells a run even behind a prefix of four. There one name in 36 of another job of this service has it too.
_FORM = ("J", "[0-9]", "[0-9A-Z]", "G", "9", "[0-9A-Z]", "[0-9A-Z]", "[0-9A-Z]")
RUN_ID_RE = re.compile("".join(_FORM))
MARK_RE = re.compile("[0-9A-F]{16}")
_ANY_ID = "J[0-9][0-9A-Z][A-Z][0-9A-Z]{4}"  # those of the coding loop too


class NewRun(NamedTuple):
    id: str
    mark: str  # what the job writes to prove its end is made of it, so no model may see it


def new_run() -> NewRun:
    """The id and the mark of one more run. The caller stores both before it sends them, and asks again for an id that it has already."""
    return NewRun(f"J{secrets.choice(string.digits)}{secrets.choice(_ANY)}G9{''.join(secrets.choice(_ANY) for _ in range(3))}",
                  secrets.token_hex(8).upper())


def is_run_data_set(name: str, prefix: str) -> bool:
    """Whether a data set, or a member of one, is of a run. `prefix` is that of the programs in the settings."""
    return re.fullmatch(rf"{re.escape(prefix)}\.{_ANY_ID}(?:[.(].*)?", name.strip(" '").upper()) is not None


def is_run_job(name: str, job_prefix: str) -> bool:
    """Whether a job's name is that of a run. `job_prefix` is that of the jobs in the settings."""
    return re.fullmatch(re.escape(job_prefix) + "".join(_FORM[len(job_prefix):]), name.strip().upper()) is not None
