"""How much tests and documents may cost: the seconds of the suite, and the bytes of both for each byte of code.

tests/suite-ceiling.json holds the three numbers. They are lowered when tests or documents are cut; raising one is
the maintainer's decision, so the file is one of those that need the Verifier's approval.

  python scripts/suite_ceiling.py check [--junit TESTS_XML] [--base REV] [--summary FILE]
  python scripts/suite_ceiling.py refresh [DIR]

check reads the recorded times (tests/unit-durations.json) and the tracked files, collects nothing and runs
nothing. With --junit (each GitHub unit shard) it also refuses new slow tests that the record does not know.
refresh takes the unit shards' files of a green run (gh run download RUN -p 'evidence-unit-*'), writes the
record and lowers the numbers to what is there now; it never raises them. Without DIR it keeps the record.

Runners differ by half in speed from run to run. So refresh and --junit first divide by the median change of
the tests that the record knows. And refresh keeps the time of a test that did not change by half: only added,
removed and changed tests move the seconds.
Exit 1: above a ceiling. Exit 2: a file cannot be used. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.unit_durations import DEFAULT_MS, durations

CEILING = 'tests/suite-ceiling.json'
RECORD = 'tests/unit-durations.json'
KEYS = {'seconds': 'recorded seconds', 'test_percent': 'bytes of test code per 100 bytes of code',
        'doc_percent': 'bytes of documents per 100 bytes of code'}
HISTORY = ('docs/release-notes.md', 'docs/records/')  # grows with every release and is not rewritten
CODE = (('src/', ('.py',)), ('scripts/', ('.py', '.sh')), ('charts/', ('.py', '.yaml', '.tpl')))
KNOWN_MS = 200  # a test shorter than this says more about the runner's noise than about its speed
NEW_SECONDS = 40  # what the tests of one of the four shards that the record does not know may take together


class Refusal(Exception):
    """A file cannot be used."""


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise Refusal(f'{path.name} cannot be read') from error
    return data


def ceiling_of(data: object) -> dict[str, int]:
    if not (isinstance(data, dict) and set(data) == set(KEYS) and all(type(v) is int and v > 0 for v in data.values())):
        raise Refusal(f'{CEILING} must hold {" and ".join(KEYS)}, each a whole number')
    return data


def slower(new: Mapping[str, int], known: Mapping[str, int]) -> float:
    """How much slower the runner of new was than the record: the median over the tests that both hold."""
    ratios = [new[node] / ms for node, ms in known.items() if ms >= KNOWN_MS and new.get(node)]
    return statistics.median(ratios) if ratios else 1.0


def settled(ms: float, before: int) -> int:
    """The time to record. What changed by less than half, or is short in both, is the runner's noise, not the test."""
    noise = before and (max(ms, before) < KNOWN_MS or (ms <= 1.5 * before and before <= 1.5 * ms))
    return before if noise else max(round(ms), DEFAULT_MS)


def numbers(root: Path, record: Mapping[str, int]) -> dict[str, int]:
    paths = subprocess.run(['git', 'ls-files', '-z'], cwd=root, check=True, capture_output=True, text=True).stdout.split('\0')
    size = {path: (root / path).stat().st_size for path in paths if path and (root / path).is_file()}
    code = sum(n for path, n in size.items() if any(path.startswith(top) and path.endswith(ends) for top, ends in CODE))
    tests = sum(n for path, n in size.items() if path.startswith('tests/') and path.endswith('.py'))
    docs = sum(n for path, n in size.items() if path.startswith('docs/') and path.endswith('.md') and not path.startswith(HISTORY))
    return {'seconds': -(-sum(record.values()) // 1000), 'test_percent': -(-100 * tests // max(code, 1)),
            'doc_percent': -(-100 * docs // max(code, 1))}


def raised(root: Path, rev: str, ceiling: Mapping[str, int]) -> list[str]:
    done = subprocess.run(['git', 'show', f'{rev}:{CEILING}'], cwd=root, capture_output=True, text=True, check=False)
    try:
        before = ceiling_of(json.loads(done.stdout))
    except (ValueError, Refusal):
        return [f'{rev} holds no {CEILING} of this form, so no raise can be named.']
    return [f'CEILING RAISED: {KEYS[key]} {before[key]:,} -> {value:,}: the maintainer decides'
            for key, value in ceiling.items() if value > before[key]]


def new_and_slow(junit: Path, record: Mapping[str, int]) -> list[str]:
    ran = durations([junit])['ms']
    speed = slower(ran, record)
    new = sorted(((ms / speed / 1000, node) for node, ms in ran.items()
                  if node not in record and ms / speed >= KNOWN_MS), reverse=True)
    total = sum(seconds for seconds, _ in new)
    if total <= NEW_SECONDS:
        return []
    return [(f'NEW AND SLOW: tests that {RECORD} does not know took {total:.0f} s in this shard, {NEW_SECONDS} s are allowed. '
             'Make them cheaper, or cut others and run refresh. The slowest:'),
            *(f'  {seconds:6.1f} s  {node[:200]}' for seconds, node in new[:10])]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('mode', choices=('check', 'refresh'))
    parser.add_argument('runs', nargs='?', type=Path, help='refresh: the folder with the unit shards of a green run; none: lower the numbers only')
    parser.add_argument('--junit', type=Path, help="check: this shard's tests.xml")
    parser.add_argument('--base', default='', help='check: revision against which a raised ceiling is named')
    parser.add_argument('--summary', type=Path, help='check: file to which the result is appended')
    parser.add_argument('--root', type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.mode != 'refresh' and args.runs is not None:
        parser.error('only refresh takes a folder')
    root = args.root
    try:
        record, ceiling = read_json(root / RECORD)['ms'], ceiling_of(read_json(root / CEILING))
        if args.runs is not None:
            fresh = durations([args.runs])
            speed = slower(fresh['ms'], record)
            record = fresh['ms'] = {node: settled(ms / speed, record.get(node, 0)) for node, ms in fresh['ms'].items()}
            (root / RECORD).write_text(json.dumps(fresh, indent=0, sort_keys=True) + '\n', encoding='utf-8')
            print(f'the run was {speed:.2f} times as slow as the record')
        if args.mode == 'refresh':
            now = numbers(root, record)
            ceiling = {key: min(now[key], ceiling[key]) for key in KEYS}
            (root / CEILING).write_text(json.dumps(ceiling, indent=2) + '\n', encoding='utf-8')
        now = numbers(root, record)
        lines = [f'OVER THE CEILING: {now[key]:,} {name}, at most {ceiling[key]:,}: cut some, or ask the maintainer to raise {CEILING}'
                 for key, name in KEYS.items() if now[key] > ceiling[key]]
        lines += new_and_slow(args.junit, record) if args.junit else []
        notes = raised(root, args.base, ceiling) if args.base else []
    except (Refusal, KeyError, TypeError, AttributeError, subprocess.CalledProcessError) as error:
        print(f'FAIL: {error}', file=sys.stderr)
        return 2
    text = '\n'.join([*(f'{name}: {now[key]:,} of at most {ceiling[key]:,}' for key, name in KEYS.items()), *notes, *lines])
    print(text)
    if args.summary and (notes or lines):
        with args.summary.open('a', encoding='utf-8') as handle:
            handle.write('### Cost of tests and documents\n\n```\n' + text + '\n```\n')
    return 1 if lines else 0


if __name__ == '__main__':
    raise SystemExit(main())
