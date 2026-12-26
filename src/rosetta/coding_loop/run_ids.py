"""The names of the runs that a worker orders (ADR-0028): made here for the worker, and known again by `RUN_ID_RE`.

A run holds the input and the output of a test, and that test may be held back from the model. So the worker lets its model read nothing that
has such an id in its name. Standard library only, so that any process can ask.
"""

from __future__ import annotations

import re
import secrets
import string
from typing import NamedTuple

_ANY = string.digits + string.ascii_uppercase
# The G stands where an assembly has its A (`zos_jobs/service.py`). The name of a job is a prefix of one to four characters and the end of the
# id. So the 9 tells a run even behind a prefix of four, but for one name in 36 of the other jobs of this service.
RUN_ID_RE = re.compile("J[0-9][0-9A-Z]G9[0-9A-Z]{3}")
MARK_RE = re.compile("[0-9A-F]{16}")


class NewRun(NamedTuple):
    id: str
    mark: str  # what the job writes to prove its end is made of it, so no model may see it


def new_run() -> NewRun:
    """The id and the mark of one more run. The caller stores both before it sends them, and asks again for an id that it has already."""
    return NewRun(f"J{secrets.choice(string.digits)}{secrets.choice(_ANY)}G9{''.join(secrets.choice(_ANY) for _ in range(3))}",
                  secrets.token_hex(8).upper())
