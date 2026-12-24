#!/usr/bin/env python3
"""Which z/OS user's logons a connector has stopped, judged before a deploy (docs/deploy.md#zos-logon-stop).

  logon_stops.py pods              stdin: kubectl get pods -l app=rag-mcp-ftp -o json
                                   print "POD USER_SECRET STARTED KIND" for each pod that runs; KIND is connector
                                   (of a systems file) or single
  logon_stops.py keep NAME         stdin: "USER_SECRET STARTED KIND" lines; print ConfigMap NAME, which holds them
  logon_stops.py kept              stdin: that ConfigMap as JSON, or nothing; print "- USER_SECRET STARTED KIND" lines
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
        kind = "connector" if "zos-connector" in pod["metadata"].get("labels", {}) else "single"
        lines.append(f"{pod['metadata']['name']} {secret} {pod['status']['startTime']} {kind}")
    return lines


def record(name: str, lines: list[str]) -> dict:
    """The newest time for each Secret; one that a connector used stays marked so."""
    held: dict[str, tuple[str, str]] = {}
    for line in lines:
        secret, started, kind = line.split()
        before = held.get(secret, (started, kind))
        held[secret] = (max(started, before[0]), min(kind, before[1]))
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name},
            "data": {secret: " ".join(value) for secret, value in held.items()}}


def main(argv: list[str]) -> int:
    try:
        if argv == ["pods"]:
            print("\n".join(running(json.load(sys.stdin))))
            return 0
        if argv[0] == "keep":
            print(json.dumps(record(argv[1], sys.stdin.read().splitlines())))
            return 0
        if argv == ["kept"]:
            text = sys.stdin.read()
            for secret, value in (json.loads(text).get("data") or {}).items() if text.strip() else ():
                started, kind = value.split()
                print("-", secret, started, kind)
            return 0
        started, written = argv[1], sys.stdin.read().split()
        # Both in the API server's one form, YYYY-MM-DDThh:mm:ssZ, which sorts as time does.
        return 2 if not written else 0 if all(time <= started for time in written) else 1
    except (ValueError, KeyError, TypeError, IndexError):
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
