"""The size of the test suite, per area: collected cases and bytes of test code, held at a ceiling.

tests/suite-ceiling.json holds one line of numbers per area: the size of the suite at that
commit. check fails when an area holds more than its line (raise the line: an edit the
reviewer sees, named in the summary of check --base), when it holds less (run lower),
when a test file belongs to no area, and when the file is not exactly what this script
writes. So a change that removes tests lowers its lines with lower, a change that adds
tests raises them by hand, and a train sets the file once with set.

  python scripts/suite_ceiling.py check [--nodes FILE] [--base REV] [--summary FILE]
  python scripts/suite_ceiling.py lower [--nodes FILE]
  python scripts/suite_ceiling.py set --commit REV [--nodes FILE]

Cases are pytest's collected node ids for tests, no marker filter: read from FILE (the
evidence.json of a CI unit shard, or pytest --collect-only -q output) or, without it,
from one collection run here. Bytes are the tracked tests/**/*.py files. Exit 1: an area
is not at its line. Exit 2: the numbers, the area map or the collection cannot be used.

Set after merges, on a clean checkout of the commit to measure, then commit the file:
  python scripts/suite_ceiling.py set --commit HEAD
GitHub's first unit shard checks the collection it already recorded and, on a pull
request, states base against head per area in the job summary (one more collection, of
the base). GitLab's first test job collects once and prints the head table to its log:
its clone does not promise the base commit, so the delta is GitHub's alone. A collection
run here lists GitHub's cases on every host: it sets GITHUB_ACTIONS=true, which
tests/helpers_posix_shells.py reads where dash or a C compiler is missing. It runs no test.
Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CEILING = 'tests/suite-ceiling.json'
KINDS = ('cases', 'bytes')
# Area -> name prefixes. A file's name is its path under tests/ without .py and, at the top
# level, without test_ or helpers_; the longest prefix ending at _, / or the name's end wins.
AREAS = {
    'airgap': 'airgap chart_lifecycle check_live check_pod_images e2e image kube_forward '
              'local_gateway local_openobserve local_stack posix_shells run_local_vllm signing_closure '
              'sim_qdrant task_artifact',
    'answer': 'agent answer budget chat earlier_reads evidence feedback follow groups investigation live logging logs metric metrics '
              'ops plan_memory probe_gateway prompt redaction_props request_bounds sanitize served serving_gate state_of_play stream '
              'telemetry_privacy timeouts tokenizer tracing turn_record vllm_server_contract',
    'ci': 'acceptance agent_context agent_doctor ci devtools failfast hazard_sensitivity hygiene local_selection '
          'local_verify parallel_guard review_tooling suite_ceiling taskfile_contracts tooling_local',
    'corpus': 'bm25_weights builder chunk classify code_entries contextual docx embed_budget generated_documents '
              'generic_pdf hash_embed identifiers ingest integration_sim name_sweep parser publication_lifecycle '
              'qdrant query representation rerank rewrite rules_version run_ingest screen sim_parallel simulator '
              'split synthetic_png text_doc text_to_pdf word_fallback',
    'deploy': 'adfs check_defaults_diff config cross_process dependency egress_gate extension_surface ha_cluster helm '
              'license_inventory limits_file manifest map_values openshift_identities placement release systems_file tunables '
              'workspace_manifests',
    'devkit': 'advisor agents broker_load devkit isolation_proof opencode specs/agent specs/agents specs_agent',
    'eval': 'bench book_check capture_pool eval gold harness load loadtest miss_triage packing_diagnostic paraphrase '
            'render_report replay_sweep site spot_check tool_qualification venue verify_golden',
    'gap': 'gap',
    'shared': '__init__ conftest fakes fixtures',
    'specs': 'specs',
    'tools': 'dataset_lines fake gateway job_orders mcp openwebui spl_model splunk_explore virtual_loop '
             'zos_jobs zos_systems coding_loop',
}
PREFIXES = {prefix: area for area, words in AREAS.items() for prefix in words.split()}
assert len(PREFIXES) == sum(len(words.split()) for words in AREAS.values()), 'a prefix names two areas'

Numbers = dict[str, dict[str, int]]


class Refusal(Exception):
    """The numbers, the area map or the collection cannot be used."""


def area_of(path: str) -> str | None:
    name = path[len('tests/'):-len('.py')]
    if '/' not in name:
        name = re.sub(r'^(test|helpers)_', '', name)
    matches = [prefix for prefix in PREFIXES if name == prefix or name.startswith((prefix + '_', prefix + '/'))]
    return PREFIXES[max(matches, key=len)] if matches else None


def git(root: Path, *args: str) -> str:
    return subprocess.run(['git', *args], cwd=root, check=True, capture_output=True, text=True).stdout


def sizes_at(root: Path, rev: str | None) -> dict[str, int]:
    """Bytes of each tracked tests/**/*.py: of the working tree, or of the tree of rev."""
    if rev is None:
        paths = git(root, 'ls-files', '-z', '--', 'tests').split('\0')
        return {path: (root / path).stat().st_size for path in paths
                if path.endswith('.py') and (root / path).is_file()}
    rows = (row.split('\t', 1) for row in git(root, 'ls-tree', '-r', '-l', '-z', rev, '--', 'tests').split('\0') if row)
    return {path: int(meta.split()[3]) for meta, path in rows if path.endswith('.py')}


def node_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.startswith('tests/') and '::' in line]


def collect(root: Path) -> list[str]:
    """Every node id pytest collects under tests, with the unit lane's plugins and no marker filter."""
    path = os.pathsep.join(filter(None, [str(root / 'src'), os.environ.get('PYTHONPATH')]))
    env = {**os.environ, 'PYTHONPATH': path, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'ORT_DISABLE_TELEMETRY': '1',
           'GITHUB_ACTIONS': 'true'}
    env.pop('PYTEST_ADDOPTS', None)
    done = subprocess.run([sys.executable, '-m', 'pytest', '--collect-only', '-q', '-p', 'anyio.pytest_plugin',
                           '-p', 'no:cacheprovider', '-o', 'addopts=', 'tests'],
                          cwd=root, env=env, capture_output=True, text=True, check=False)
    if done.returncode:
        raise Refusal(f'the collection failed (pytest exit {done.returncode})')
    return node_lines(done.stdout)


def read_nodes(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding='utf-8')
        if not text.lstrip().startswith('{'):
            return node_lines(text)
        nodes = json.loads(text)['unit_coverage']['collect']['all']
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Refusal(f'{path} holds no collection record') from error
    if not (isinstance(nodes, list) and all(isinstance(node, str) for node in nodes)):
        raise Refusal(f'{path} holds no collection record')
    return nodes


def measure(sizes: dict[str, int], nodes: list[str], *, strict: bool = True) -> Numbers:
    """Cases and bytes per area. strict: a file with no area is refused."""
    if strict and not nodes:
        raise Refusal('no collected cases')
    files = [node.split('::', 1)[0] for node in nodes]
    if strict:
        unmapped = sorted({path for path in [*sizes, *files] if area_of(path) is None})
        if unmapped:
            raise Refusal('no area for ' + ', '.join(unmapped) + ': add its name prefix to AREAS in ' + Path(__file__).name)
    totals: Numbers = {area: dict.fromkeys(KINDS, 0) for area in [*AREAS, 'unmapped']}
    for path, size in sizes.items():
        totals[area_of(path) or 'unmapped']['bytes'] += size
    for path in files:
        totals[area_of(path) or 'unmapped']['cases'] += 1
    if strict or totals['unmapped'] == dict.fromkeys(KINDS, 0):
        del totals['unmapped']
    return totals


def render(numbers: Numbers, commit: str) -> str:
    rows = [f'    "{area}": {{"cases": {numbers[area]["cases"]}, "bytes": {numbers[area]["bytes"]}}}' for area in AREAS]
    return ('{\n  "schema_version": 1,\n  "set_from": "' + commit + '",\n  "areas": {\n' + ',\n'.join(rows) + '\n  }\n}\n')


def parse(text: str) -> tuple[Numbers, str]:
    """The numbers and the commit they were set from; refused unless text is exactly what render writes."""
    try:
        data = json.loads(text)
        commit, areas = data['set_from'], data['areas']
        if not (data['schema_version'] == 1 and re.fullmatch('[0-9a-f]{40}', commit) and list(areas) == list(AREAS)
                and all(list(row) == list(KINDS) and all(type(row[kind]) is int and row[kind] >= 0 for kind in KINDS)
                        for row in areas.values())):
            raise ValueError('shape')
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise Refusal(f'{CEILING} is not a ceiling file: one line per area of AREAS, whole numbers') from error
    if render(areas, commit) != text:
        raise Refusal(f'{CEILING} is not the text this script writes for its numbers (a repeated or reordered line?)')
    return areas, commit


def base_numbers(root: Path, rev: str) -> tuple[Numbers | None, bool]:
    """For the summary only: the numbers of rev, and whether its cases could be collected."""
    try:
        sizes = sizes_at(root, rev)
    except subprocess.CalledProcessError:
        return None, False
    nodes = None
    with tempfile.TemporaryDirectory(prefix='suite-ceiling-') as scratch:
        tree = Path(scratch) / 'base'
        try:
            git(root, 'worktree', 'add', '--detach', str(tree), rev)
            nodes = collect(tree)
        except (Refusal, subprocess.CalledProcessError, OSError):
            nodes = None
        finally:
            subprocess.run(['git', 'worktree', 'remove', '--force', str(tree)], cwd=root, check=False, capture_output=True)
    return measure(sizes, nodes or [], strict=False), nodes is not None


def raised(root: Path, rev: str, ceiling: Numbers) -> list[str]:
    """Each line of ceiling above its line at rev, or the one sentence saying why none can be named."""
    try:
        git(root, 'rev-parse', '--verify', '--quiet', rev + '^{commit}')
    except subprocess.CalledProcessError:
        return [f'The base {rev} is not in this checkout: no delta is stated and raised lines are not named.']
    try:
        text = git(root, 'show', f'{rev}:{CEILING}')
    except subprocess.CalledProcessError:
        return [f'The base has no {CEILING}: every line is new.']
    try:
        before = {area: {kind: int(row[kind]) for kind in KINDS} for area, row in json.loads(text)['areas'].items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        return [f'The {CEILING} of the base cannot be read: raised lines are not named.']
    return [f'CEILING RAISED: {area} {kind} {format(before[area][kind], ",") if area in before else "no line"}'
            f' -> {ceiling[area][kind]:,}'
            for area in AREAS for kind in KINDS if area not in before or ceiling[area][kind] > before[area][kind]]


def summary(head: Numbers, ceiling: Numbers, verdicts: list[str], base: Numbers | None, base_cases: bool,
            notes: list[str]) -> str:
    def cell(area: str, kind: str) -> str:
        now = head[area][kind]
        if base is None or (kind == 'cases' and not base_cases):
            return f'{now:,}'
        before = base.get(area, dict.fromkeys(KINDS, 0))[kind]
        return f'{before:,} -> {now:,} ({now - before:+,})'

    out = ['### Test suite size', '', '| area | cases | ceiling | bytes of test code | ceiling |', '|---|---|---|---|---|']
    out += [f'| {area} | {cell(area, "cases")} | {ceiling[area]["cases"]:,} | {cell(area, "bytes")} '
            f'| {ceiling[area]["bytes"]:,} |' for area in AREAS]
    total = {kind: sum(head[area][kind] for area in AREAS) for kind in KINDS}
    out += [f'| all | {total["cases"]:,} | | {total["bytes"]:,} | |', '']
    if base is not None and not base_cases:
        out += ['Base cases were not collected, so the cases column is the head alone.', '']
    out += notes + (verdicts or ['Every area is at its ceiling.'])
    return '\n'.join(out) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('mode', choices=('check', 'lower', 'set'))
    parser.add_argument('--nodes', type=Path, help='a unit evidence.json or pytest --collect-only -q output')
    parser.add_argument('--base', default='', help='check: revision to state the delta against (empty: none)')
    parser.add_argument('--summary', type=Path, help='check: file the summary is appended to')
    parser.add_argument('--commit', help='set: the commit, checked out here, that the numbers are taken from')
    parser.add_argument('--root', type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root, target = args.root, args.root / CEILING
    try:
        if args.mode == 'set':
            if not args.commit:
                raise Refusal('set needs --commit')
            commit = git(root, 'rev-parse', '--verify', args.commit + '^{commit}').strip()
            dirty = git(root, 'status', '--porcelain', '--untracked-files=all', '--', 'tests', f':(exclude){CEILING}')
            if commit != git(root, 'rev-parse', 'HEAD').strip() or dirty.strip():
                raise Refusal(f'set takes its numbers from a clean checkout of {args.commit}: check it out first')
            numbers = measure(sizes_at(root, None), read_nodes(args.nodes) if args.nodes else collect(root))
            target.write_text(render(numbers, commit), encoding='utf-8')
            print(f'{CEILING} set from {commit}')
            return 0
        try:
            ceiling, commit = parse(target.read_text(encoding='utf-8'))
        except OSError as error:
            raise Refusal(f'{CEILING} is missing') from error
        head = measure(sizes_at(root, None), read_nodes(args.nodes) if args.nodes else collect(root))
    except (Refusal, subprocess.CalledProcessError) as error:
        print(f'FAIL: {error}', file=sys.stderr)
        return 2
    sizes = [(area, kind, head[area][kind], ceiling[area][kind]) for area in AREAS for kind in KINDS]
    over = [f'OVER THE CEILING: {area} holds {now:,} {kind}, its ceiling is {line:,} ({now - line:+,}): '
            f'raise its line in {CEILING}' for area, kind, now, line in sizes if now > line]
    above = [f'ABOVE THE SUITE: {area} ceiling is {line:,} {kind}, the suite holds {now:,} ({now - line:+,}): '
             f'run python scripts/suite_ceiling.py lower' for area, kind, now, line in sizes if now < line]
    if args.mode == 'lower':
        target.write_text(render({area: {kind: min(head[area][kind], ceiling[area][kind]) for kind in KINDS}
                                  for area in AREAS}, commit), encoding='utf-8')
        print('\n'.join(over or [f'{CEILING}: every area is at its ceiling']))
        return 1 if over else 0
    base, base_cases = base_numbers(root, args.base) if args.base else (None, False)
    text = summary(head, ceiling, over + above, base, base_cases, raised(root, args.base, ceiling) if args.base else [])
    print(text, end='')
    if args.summary:
        with args.summary.open('a', encoding='utf-8') as handle:
            handle.write(text)
    return 1 if over or above else 0


if __name__ == '__main__':
    raise SystemExit(main())
