#!/usr/bin/env python3
"""How many processes a GitLab job runs, and the unit tests of one "test" job in that many.

  python scripts/gitlab_processes.py                               print the number
  python scripts/gitlab_processes.py unit SHARD SHARDS JUNIT_XML   run one shard of the unit tests

The number is the project variable CI_TEST_PROCESSES (1 to 8). Without it: one for each whole CPU of the
container's limit, at most 4, and no more than its memory limit holds. Without a CPU limit: 1.

GitHub's runner of a shard does the work (scripts/unit_evidence.py): each process has a temporary folder and a
report of its own, and an independent collection says which tests the one report must hold, each once.
Exit 1: a test or a process failed, or the report is not whole. Exit 2: wrong use. Standard library only.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import unit_evidence

VARIABLE = 'CI_TEST_PROCESSES'
CGROUP = Path('/sys/fs/cgroup')  # the limits of this container (cgroup version 2)
MOST = 4
GIB = 1 << 30  # a process needs up to 1 GiB, and the job up to 1 GiB besides
DURATIONS = Path('tests/unit-durations.json')
# The runner prints the logs when its processes have ended, so it must end before GitLab ends the job (30 minutes).
LIMIT_S = 27 * 60


def limits(name: str) -> list[int]:
    """The numbers of one limit file; none where there is no limit."""
    try:
        words = (CGROUP / name).read_text().split()
    except OSError:
        return []
    return [] if words[:1] in ([], ['max']) else [int(word) for word in words]


def processes() -> int:
    asked = os.environ.get(VARIABLE, '')
    if asked:
        if asked not in tuple('12345678'):
            raise ValueError(f'{VARIABLE} must be a number from 1 to 8')
        return int(asked)
    cpu, memory = limits('cpu.max'), limits('memory.max')
    number = min(MOST, cpu[0] // cpu[1]) if cpu else 1
    return max(1, min(number, memory[0] // GIB - 1) if memory else number)


def unit(shard: int, shards: int, junit: Path, number: int) -> int:
    unit_evidence.SHARD_LIMIT_S = LIMIT_S
    print(f'unit shard {shard} of {shards}, test processes: {number}. Their logs follow when all have ended.', flush=True)
    with tempfile.TemporaryDirectory(prefix='unit-logs-') as logs:
        code, proof = unit_evidence.run_shard(ROOT, sys.executable, shard, junit.absolute(), Path(logs), shards=shards,
                                              durations=DURATIONS, processes=number)
    if code:
        print(f'FAIL: a test or a process failed (exit -9 above: killed, as a rule for memory; then lower {VARIABLE})',
              file=sys.stderr)
        return 1
    # Exit code 0 of every process does not show that each test ran, and ran once.
    unit_evidence.validate(proof, shard, junit.read_bytes(), unit_evidence.input_hashes(ROOT), shards=shards)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    run = parser.add_subparsers(dest='mode').add_parser('unit')
    run.add_argument('shard', type=int)
    run.add_argument('shards', type=int)
    run.add_argument('junit', type=Path)
    args = parser.parse_args(argv)
    try:
        number = processes()
    except ValueError as error:
        print(f'FAIL: {error}', file=sys.stderr)
        return 2
    if args.mode is None:
        print(number)
        return 0
    try:
        return unit(args.shard, args.shards, args.junit, number)
    except (OSError, ValueError, KeyError, ET.ParseError) as error:
        print('FAIL: not every test of this shard ran exactly once, or a process left no record '
              f'({type(error).__name__}); the processes are above', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
