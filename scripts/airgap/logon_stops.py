#!/usr/bin/env python3
"""Which z/OS user's logons a running connector has stopped, judged before a deploy (docs/deploy.md#zos-logon-stop).

  logon_stops.py pods              stdin: kubectl get pods -l app=rag-mcp-ftp -o json
                                   print "POD USER_SECRET STARTED" for each pod that runs
  logon_stops.py unchanged STARTED stdin: the times at which the Secret was written, one word each
                                   exit 0 when none is after STARTED, 1 when one is, 2 when it cannot be told

A new pod counts its logons from zero, so it would send a password again that z/OS has refused.
"""

from __future__ import annotations

import json
import sys


def running(document: dict) -> list[str]:
    lines = []
    for pod in document.get("items", []):
        if pod["metadata"].get("deletionTimestamp") or pod.get("status", {}).get("phase") != "Running":
            continue
        env = {entry["name"]: entry for container in pod["spec"]["containers"] if container["name"] == "bridge"
               for entry in container.get("env", [])}
        secret = env["MCP_FTP_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"]
        lines.append(f"{pod['metadata']['name']} {secret} {pod['status']['startTime']}")
    return lines


def main(argv: list[str]) -> int:
    try:
        if argv == ["pods"]:
            print("\n".join(running(json.load(sys.stdin))))
            return 0
        started, written = argv[1], sys.stdin.read().split()
        # Both in the API server's one form, YYYY-MM-DDThh:mm:ssZ, which sorts as time does.
        return 2 if not written else 0 if all(time <= started for time in written) else 1
    except (ValueError, KeyError, TypeError, IndexError):
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
