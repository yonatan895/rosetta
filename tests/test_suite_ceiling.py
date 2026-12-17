"""The suite ceiling's refusals (scripts/suite_ceiling.py), on small committed checkouts."""
import subprocess
import tempfile

import pytest
from scripts import suite_ceiling as sc

CONFIG = 'def test_a():\n    pass\n\n\ndef test_b():\n    pass\n'
NODES = ['tests/test_config.py::test_a', 'tests/test_config.py::test_b', 'tests/test_ingest_x.py::test_c']


def git(root, *args):
    subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *args],
                   cwd=root, check=True, capture_output=True)


def run(root, *args, nodes=NODES):
    (root / 'nodes.txt').write_text('\n'.join(nodes) + '\n')
    return sc.main([*args, '--nodes', str(root / 'nodes.txt'), '--root', str(root)])


@pytest.fixture
def checkout(tmp_path):
    """Two areas (deploy: two cases, corpus: one), committed with a ceiling set to exactly their numbers."""
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'tests/test_config.py').write_text(CONFIG)
    (tmp_path / 'tests/test_ingest_x.py').write_text('def test_c():\n    pass\n')
    git(tmp_path, 'init', '-q', '-b', 'main')
    git(tmp_path, 'add', 'tests')
    git(tmp_path, 'commit', '-q', '-m', 'suite')
    assert run(tmp_path, 'set', '--commit', 'HEAD') == 0
    git(tmp_path, 'add', sc.CEILING)
    git(tmp_path, 'commit', '-q', '-m', 'ceiling')
    assert run(tmp_path, 'check') == 0
    return tmp_path


@pytest.mark.parametrize('kind', sc.KINDS)
def test_an_area_over_its_ceiling_fails_and_only_that_area_is_named(checkout, capsys, kind):
    nodes = NODES
    if kind == 'cases':
        nodes = [*NODES, 'tests/test_config.py::test_new']
    else:
        (checkout / 'tests/test_config.py').write_text(CONFIG + '# one more line\n')
    capsys.readouterr()
    assert run(checkout, 'check', nodes=nodes) == 1
    over = [line for line in capsys.readouterr().out.splitlines() if line.startswith('OVER THE CEILING')]
    assert len(over) == 1 and over[0].startswith('OVER THE CEILING: deploy holds') and f' {kind}, ' in over[0]


def test_a_line_above_the_suite_fails_and_names_the_command_that_lowers_it(checkout, capsys):
    capsys.readouterr()
    assert run(checkout, 'check', nodes=NODES[:2]) == 1
    above = [line for line in capsys.readouterr().out.splitlines() if line.startswith('ABOVE THE SUITE')]
    assert above == [('ABOVE THE SUITE: corpus ceiling is 1 cases, the suite holds 0 (-1): '
                      'run python scripts/suite_ceiling.py lower')]


def test_a_test_file_that_belongs_to_no_area_is_refused_by_name(checkout, capsys):
    (checkout / 'tests/test_zzunknown_thing.py').write_text('def test_d():\n    pass\n')
    git(checkout, 'add', 'tests')
    assert run(checkout, 'check') == 2
    assert 'no area for tests/test_zzunknown_thing.py' in capsys.readouterr().err


@pytest.mark.parametrize('tamper', [
    lambda text: text.replace('    "gap": {"cases": 0, "bytes": 0},\n', ''),
    lambda text: text.replace('    "eval": ', '    "deploy": {"cases": 9, "bytes": 9999},\n    "eval": '),
], ids=['an area without its line', 'a second line that the last-key rule would let win'])
def test_a_ceiling_loosened_other_than_by_its_number_line_is_refused(checkout, tamper):
    target = checkout / sc.CEILING
    text = target.read_text()
    assert tamper(text) != text
    target.write_text(tamper(text))
    assert run(checkout, 'check', nodes=[*NODES, 'tests/test_config.py::test_new']) == 2


def test_lower_takes_numbers_down_and_never_up(checkout):
    grown_and_shrunk = [NODES[0], NODES[2], 'tests/test_ingest_x.py::test_new']
    assert run(checkout, 'lower', nodes=grown_and_shrunk) == 1
    numbers, _ = sc.parse((checkout / sc.CEILING).read_text())
    assert (numbers['deploy']['cases'], numbers['corpus']['cases']) == (1, 1)
    assert run(checkout, 'check', nodes=grown_and_shrunk) == 1


GROWN = CONFIG + '''

import os

import pytest


@pytest.mark.parametrize('shell', ['bash', 'dash'] if os.environ.get('GITHUB_ACTIONS') == 'true' else ['bash'])
def test_new(shell):
    pass
'''


def test_the_summary_states_base_against_head_and_names_a_raised_line(checkout, capsys, monkeypatch):
    """Both trees are collected for real here, the base in a scratch worktree, and as GitHub collects them."""
    monkeypatch.setattr(tempfile, 'tempdir', str(checkout.parent))
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    (checkout / 'tests/test_config.py').write_text(GROWN)
    target = checkout / sc.CEILING
    raised = target.read_text().replace(f'"deploy": {{"cases": 2, "bytes": {len(CONFIG)}}}',
                                        f'"deploy": {{"cases": 4, "bytes": {len(GROWN)}}}')
    target.write_text(raised)
    capsys.readouterr()
    assert sc.main(['check', '--base', 'HEAD', '--summary', str(checkout / 'summary.md'), '--root', str(checkout)]) == 0
    out = capsys.readouterr().out
    grown = len(GROWN) - len(CONFIG)
    assert f'| deploy | 2 -> 4 (+2) | 4 | {len(CONFIG):,} -> {len(GROWN):,} ({grown:+,}) | {len(GROWN):,} |' in out
    assert 'CEILING RAISED: deploy cases 2 -> 4' in out and '| corpus | 1 -> 1 (+0) |' in out
    assert (checkout / 'summary.md').read_text() == out
    assert 'suite-ceiling-' not in subprocess.run(['git', 'worktree', 'list'], cwd=checkout, check=True,
                                                 capture_output=True, text=True).stdout
