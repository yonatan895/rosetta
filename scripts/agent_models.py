"""Run the agents VM's process models when a change reaches them; otherwise report them as skipped.

The models (tests/specs/agent_*.py) and their tests (tests/specs_agent_*.py) describe the worker,
notes and test tools of the agents VM. The unit lane does not collect them: it admits no skipped
test, and they change only with those tools. GitHub's agent-models job and one GitLab unit job call
this script.

  python scripts/agent_models.py choose --base REV [--summary FILE] [--output FILE]
  python scripts/agent_models.py run [--base REV]

choose prints RUN or SKIPPED with the reason, appends the line to FILE of --summary, and writes
run=yes or run=no to FILE of --output. run does the same choice, then runs every model test and
fails unless each collected one executed and passed. SKIPPED is never a pass: no test ran.

The choice is scripts/local_selection.py's (import closure, string references), by the one-pass
index of tests/devtools/selection.py, on the paths changed since REV. The models also run when the
choice cannot be made: no REV (main, nightly, dispatched, tag and release runs), an unreadable or
empty change list, a broad input (locks, pytest configuration, task runner), or a file no test maps
to. Prose is the exception: docs/ never selects them, because they name its pages and read none,
and other prose no test names is no unknown file.
"""
from __future__ import annotations

import argparse
import gc
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.devtools import selection as one_pass

from scripts import check_junit_clean, local_selection
from scripts.review_tooling import PROSE_PATTERNS, _match_any, changed_paths

# The models and their tests by name, so a deleted one still counts.
OWN = ('tests/' + local_selection.MODEL_PREFIX, 'tests/specs/agent')


def model_tests(root: Path = ROOT) -> list[str]:
    found = (root / 'tests').glob(local_selection.MODEL_PREFIX + '*.py')
    return sorted(path.relative_to(root).as_posix() for path in found)


def reason_to_run(changed: list[str], *, root: Path = ROOT, index: one_pass.Index | None = None) -> str | None:
    """Why the models must run for these changed paths, or None when no path reaches them."""
    if not changed:
        return 'the changed files are not known'
    changed = [path for path in changed if not path.startswith('docs/')]
    selection = one_pass.select(index or one_pass.build_index(root), changed)
    if selection.broad:
        return f'{selection.broad[0]} can affect every test'
    reached = [path for path in changed if path.startswith(OWN)]
    reached += [path for test in model_tests(root) for path in selection.reasons.get(test, ())]
    if reached:
        return f'{reached[0]} reaches them'
    known = {path for paths in selection.reasons.values() for path in paths} | set(selection.harness)
    unknown = [path for path in changed if path not in known and not _match_any(path, PROSE_PATTERNS)]
    return f'no test maps to {unknown[0]}' if unknown else None


def choose(base: str) -> tuple[bool, str]:
    changed = changed_paths(base, cwd=ROOT) if base else []
    reason = reason_to_run(changed) if base else 'no base revision: a full run'
    if reason:
        return True, f"RUN: the agents VM's process models: {reason}"
    return False, (f"SKIPPED, not run: the agents VM's process models ({len(model_tests())} test files); "
                   f'none of the {len(changed)} changed files reaches them')


def run() -> int:
    tests = model_tests()
    if not tests:
        print(f'FAIL: no tests/{local_selection.MODEL_PREFIX}*.py to run', file=sys.stderr)
        return 1
    env = {key: value for key, value in os.environ.items() if key not in check_junit_clean.AMBIENT}
    env['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
    with tempfile.TemporaryDirectory(prefix='agent-models-') as scratch:
        report = str(Path(scratch) / 'junit.xml')
        command = [sys.executable, '-m', 'pytest', '-q', '-p', 'anyio.pytest_plugin', '-p', 'no:cacheprovider',
                   '--junitxml=' + report, *tests]
        code = subprocess.run(command, cwd=ROOT, env=env, check=False).returncode
        # A skipped, deselected or missing test is a failure here, as in the unit lane.
        return code or check_junit_clean.main(['--selection=' + ' '.join(tests), report])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('mode', choices=('choose', 'run'))
    parser.add_argument('--base', default='', help='revision the change is read from (empty: run)')
    parser.add_argument('--summary', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    wanted, line = choose(args.base)
    print(line, flush=True)
    for path, text in ((args.summary, line), (args.output, 'run=' + ('yes' if wanted else 'no'))):
        if path:
            with path.open('a', encoding='utf-8') as handle:
                handle.write(text + '\n')
    return run() if args.mode == 'run' and wanted else 0


if __name__ == '__main__':
    gc.disable()  # The index keeps millions of syntax nodes; collecting only rescans them.
    raise SystemExit(main())
