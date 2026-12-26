"""A script that refuses has to end there."""

from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = str(Path(__file__).parent)
# A check in Python says what is wrong, in one line for each thing; the script's own last line says what that means.
SUMS_UP = re.compile(
    r"\(see [a-z ]*above|the cause is above|FAIL: (running pods do not use the verified|requested Qdrant volume sizes differ"
    r"|Route \S+ (did not converge|ownership is not established)|E_RULES_CHANGED: the new generation must be built)")


def ends_where_it_refuses(run):
    """`subprocess.run` for the tests. A refusal that is only printed looks right to a test that reads the message,
    because a later check may stop the run after all. So a run that prints FAIL: does not end with 0, and nothing
    else refuses behind it."""

    def checked(*args, **kwargs):
        done = run(*args, **kwargs)
        if done.stderr and sys._getframe(1).f_code.co_filename.startswith(HERE):
            text = done.stderr if isinstance(done.stderr, str) else done.stderr.decode("utf-8", "replace")
            refusals = list(dict.fromkeys(line for line in text.splitlines() if line.startswith("FAIL: ")))
            if refusals:
                assert done.returncode != 0, f"refused, but it ended with 0: {refusals}"
                *found, last = refusals
                kinds = {line.split()[1] for line in found}
                assert not found or (SUMS_UP.search(last) and len(kinds) == 1), f"it went on after a refusal: {refusals}"
        return done

    return checked
