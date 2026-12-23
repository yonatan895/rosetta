"""Hold the stop of the Open WebUI pod while an answer is being written (docs/deploy.md#openwebui-shutdown).

    wait_answers.py SECONDS     the `openwebui` container's preStop hook

Open WebUI v0.13.4 runs an answer as a task of its own that its server's stop does not wait for, so
SIGTERM would lose it. While one is written the pod holds a connection that it opened itself: to the
agent, or to a gateway or the model gateway for a Team model. This ends when there has been none for
QUIET_S, or after SECONDS. Stdlib only; reads the kernel's connection table, no content."""
from __future__ import annotations

import sys
import time
from pathlib import Path

TABLES = (Path("/proc/net/tcp"), Path("/proc/net/tcp6"))
# The pod's one listener for others (the proxy): a connection on this local port is a caller's.
LISTENER_PORT = 8443
OPEN = ("01", "02")  # ESTABLISHED, SYN_SENT
# Longer than the pause before the docs Pipe asks once more, in which it holds no connection (its
# ASK_AGAIN_AFTER_S, 3 s); a finished answer is stored in the same time.
QUIET_S = 5.0


def _loopback(address: str) -> bool:
    """An address as /proc/net/tcp writes it: hex, each 4 bytes in host (little-endian) order."""
    if len(address) == 8:
        return address.endswith("7F")
    return address == "0" * 24 + "01000000" or (address[16:24] == "FFFF0000" and address.endswith("7F"))


def calls_out(table: str) -> int:
    """The open connections of one table that this pod made to somebody else."""
    found = 0
    for line in table.splitlines()[1:]:
        fields = line.split()
        local, remote, state = fields[1], fields[2], fields[3]
        if (state in OPEN and int(local.rpartition(":")[2], 16) != LISTENER_PORT
                and not _loopback(remote.rpartition(":")[0])):
            found += 1
    return found


def wait(seconds: float) -> None:
    end = time.monotonic() + seconds
    quiet = time.monotonic() + QUIET_S
    while (now := time.monotonic()) < min(end, quiet):
        if any(calls_out(table.read_text()) for table in TABLES if table.exists()):
            quiet = now + QUIET_S
        time.sleep(0.5)


if __name__ == "__main__":
    wait(float(sys.argv[1]))
