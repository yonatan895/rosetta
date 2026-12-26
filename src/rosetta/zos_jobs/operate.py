"""The operator's two calls in a connector's pod (docs/deploy.md#zos-jobs, scripts/airgap/zos_jobs.sh; ADR-0027 decision 10):

    python3 -m rosetta.zos_jobs.operate jcl [assemble|disassemble|dump|program]
    python3 -m rosetta.zos_jobs.operate self-test

Both go through the running service on this pod's own address, because one process holds the password and counts its refused
logons. `jcl` sends nothing to z/OS. Exit codes: 0 done, 1 a stage of the self-test failed, 2 there was no answer.
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.request

ADDRESS = "http://127.0.0.1:8081/jobs"
SELF_TEST_S = 110


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rosetta.zos_jobs.operate")
    parser.add_argument("what", choices=("jcl", "self-test"))
    parser.add_argument("kind", nargs="?", choices=("assemble", "disassemble", "dump", "program"), default="assemble")
    args = parser.parse_args(argv)
    try:
        held = json.loads(os.environ["MCP_JOBS"])
        system = held["system"]
        if args.kind == "program" and "programs" not in held:
            print("zos jobs: no programs are written for this connector")
            return 2
        if args.kind == "dump" and "dumps" not in held:
            print("zos jobs: this connector reads no dumps")
            return 2
        request = urllib.request.Request(ADDRESS, method="POST", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {os.environ['MCP_BRIDGE_AUTH_TOKEN'].strip()}"},
            data=json.dumps({"system": system, "action": args.what, "kind": args.kind, "within_s": SELF_TEST_S}).encode())
        with urllib.request.urlopen(request, timeout=SELF_TEST_S + 10) as reply:
            done = json.load(reply)
    except KeyError:
        print("zos jobs: this connector has no jobs block, so it runs no job")
        return 2
    except (OSError, ValueError) as exc:
        print(f"zos jobs: the service in this pod gave no answer ({type(exc).__name__}); its log says more")
        return 2
    print("\n".join([done["text"], *done["lines"]]))
    return 0 if done.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
