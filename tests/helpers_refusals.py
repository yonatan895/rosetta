"""A script that refuses has to end there."""

from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = str(Path(__file__).parent)
# What one check prints for each thing that it finds: such lines come in any number, before the line with which the script ends.
_FOUND = (
    r"pod \S+ (container|is) ", r"(Deployment|StatefulSet) \S+ (container|has|is) ", "missing or ambiguous ", "cannot establish current ",
    "workload inventory is invalid", "rendered Qdrant release refused: ", "the existing Qdrant StatefulSet has different volume sizes",
    "Route exposure preflight refused: ", "application ownership preflight refused ", "(docs Pipe|shared prompt) provisioning refused: ",
    "served code differs from the signed commit ", "/app cannot be listed ", "the agent rollout is not complete ", r"\d+ (of \d+ )?agent pod\(s\) ",
    "E_(RULES_CHANGED: the live|REPOINT_NOT_PUBLISHED|UNKNOWN_KEY|UNATTENDED_QDRANT)[: ]", "Qdrant (GET|POST) /", r"\S+ must be (true/false$|http\(s\) )")
FOUND = re.compile(f"FAIL: ({'|'.join(_FOUND)})")


def ends_where_it_refuses(run):
    """`subprocess.run` for the tests. A refusal that is only printed looks right to a test that reads the message,
    because a later check may stop the run after all. So a run that prints FAIL: or ::error:: does not end with 0, and
    behind a FAIL: of a script stands no other one."""

    def checked(*args, **kwargs):
        done = run(*args, **kwargs)
        if done.stderr and sys._getframe(1).f_code.co_filename.startswith(HERE):
            text = done.stderr if isinstance(done.stderr, str) else done.stderr.decode("utf-8", "replace")
            said = list(dict.fromkeys(line for line in text.splitlines() if line.startswith(("FAIL: ", "::error::"))))
            assert not said or done.returncode != 0, f"it refused, and ended with 0: {said}"
            lines = [line for line in said if line.startswith("FAIL: ")]
            command = args[0] if args else kwargs["args"]
            in_python = not isinstance(command, str) and Path(str(command[0])).name.startswith("python")  # one line for each thing it finds
            own = [line for line in lines if not FOUND.match(line)]
            assert in_python or own in ([], lines[-1:]), f"it went on after it refused, or one check says all this (add it to FOUND): {lines}"
        return done

    return checked
