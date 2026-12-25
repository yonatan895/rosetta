"""The devtools selection: catches the planted defects, labels reruns."""
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests.devtools import selection
from tests.helpers_airgap import copy_repo_files

ROOT = Path(__file__).resolve().parents[1]
PLANTED = {
    'default': ('src/rosetta/config.py', 'tests/test_config.py'),
    'tunable-registry': ('scripts/airgap/tunables.py', 'tests/test_tunables_registry.py'),
    'tunable-operator': ('scripts/airgap/tunables.py', 'tests/test_airgap_operator_config.py'),
    'chart-template': ('charts/rosetta/templates/agent-deployment.yaml', 'tests/test_helm_chart_contracts.py'),
    'fixture-script': ('tests/fixtures/planted/run.sh', 'tests/test_hygiene.py'),
    'conftest-whole-tree': ('tests/conftest.py', 'tests/test_config.py'),
}
LANE_DESELECTS = 'tests/test_qdrant_auth.py'


@pytest.fixture(scope='module')
def written(tmp_path_factory):
    """The index of the files below as they are written; the whole tree takes seconds to parse."""
    root = tmp_path_factory.mktemp('tree')
    copy_repo_files(root, 'pyproject.toml', 'docs/agent-workflow.md', 'tests/unit-durations.json', LANE_DESELECTS,
                    *(path for row in PLANTED.values() for path in row if (ROOT / path).exists()))
    return selection.build_index(root), selection.durations(root)


@pytest.mark.parametrize(('changed', 'expected'), PLANTED.values(), ids=PLANTED)
def test_a_planted_change_selects_the_test_that_guards_it(written, changed, expected):
    index, recorded = written
    ranked = selection.plan(index, [changed], recorded).ranked
    assert expected in {item.test for item in ranked}


def test_a_file_the_lane_deselects_is_marked_before_the_run_and_costs_no_minutes(written):
    index, recorded = written
    ranked = selection.plan(index, [LANE_DESELECTS], recorded).ranked
    item = next(r for r in ranked if r.test == LANE_DESELECTS)
    assert 'marker integration' in item.not_run
    assert item.seconds == 0


def _project(tmp_path: Path, files: dict[str, str], ini: str = '[pytest]\n') -> Path:
    project = tmp_path / 'project'
    project.mkdir()
    (project / 'pytest.ini').write_text(ini, encoding='utf-8')
    for name, text in files.items():
        (project / name).write_text(textwrap.dedent(text), encoding='utf-8')
    return project


PROJECT = {
    'test_real.py': """\
        import pytest

        @pytest.mark.parametrize('value', ['a b[c]'])
        def test_fails(value):
            assert value == 'other'
        """,
    'test_order.py': """\
        STATE = []

        def test_first():
            STATE.append(1)

        def test_needs_a_fresh_module():
            assert STATE == []
        """,
    'test_ok.py': """\
        def test_ok():
            pass
        """,
    'test_lane.py': """\
        import pytest

        pytestmark = pytest.mark.integration

        def test_needs_a_server():
            pass
        """,
    'test_skipped.py': """\
        import pytest

        pytest.skip('needs a thing', allow_module_level=True)

        def test_never():
            pass
        """,
    'test_inner_skip.py': """\
        import pytest

        def test_skips_in_its_body():
            pytest.skip('not here')
        """,
    'test_stop.py': """\
        def test_stop():
            raise KeyboardInterrupt
        """,
}

LANE_INI = "[pytest]\naddopts = -m 'not integration'\nmarkers =\n    integration: needs a server\n"


def _label(tmp_path: Path, targets: list[str]) -> dict:
    project = _project(tmp_path, PROJECT, LANE_INI)
    env = {k: v for k, v in os.environ.items() if k != 'PYTEST_ADDOPTS'}
    env.update(PYTHONPATH=str(ROOT), PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
    command = [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
               '-p', 'tests.devtools.selection', f'--rootdir={project}']
    return selection.run_and_label(command, targets, cwd=project, env=env, work=tmp_path / 'work',
                                   echo=False)


def test_a_real_failure_and_an_order_dependent_one_get_separate_labels(tmp_path):
    result = _label(tmp_path, ['test_real.py', 'test_order.py', 'test_ok.py'])
    assert result['failed_again'] == ['test_real.py::test_fails[a b[c]]']
    assert result['passed_alone_unstable'] == ['test_order.py::test_needs_a_fresh_module']
    assert result['exit'] == 1


def test_only_unstable_failures_exit_three_never_zero(tmp_path):
    result = _label(tmp_path, ['test_order.py'])
    assert (result['exit'], result['failed_again']) == (3, [])


@pytest.mark.parametrize(('target', 'why'), [
    ('test_lane.py', 'all 1 tests deselected'),
    ('test_skipped.py', 'skipped as a whole: needs a thing'),
    ('test_inner_skip.py', 'all 1 tests skipped: not here'),
], ids=['all-deselected', 'skipped-whole', 'skipped-in-body'])
def test_a_selected_file_that_ran_no_test_is_named_and_never_green(tmp_path, target, why):
    result = _label(tmp_path, ['test_ok.py', target])
    assert result['exit'] == 4
    assert result['state'] == 'not run here'
    assert [(e['test'], e['why'].startswith(why)) for e in result['not_run_here']] == [(target, True)]


def test_an_interrupted_run_reads_interrupted_never_unstable(tmp_path):
    result = _label(tmp_path, ['test_order.py', 'test_stop.py', 'test_ok.py'])
    assert result['exit'] == 1
    assert (result['state'], result['passed_alone_unstable']) == ('interrupted', [])
    assert result['could_not_rerun'] == [{'test': 'test_order.py::test_needs_a_fresh_module',
                                          'why': 'the run was interrupted'}]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c',
                           'commit.gpgsign=false', '-c', 'core.hooksPath=/dev/null', *args], cwd=root,
                          capture_output=True, text=True, check=True).stdout.strip()


def _repository(root: Path, files: dict[str, str]) -> str:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding='utf-8')
    _git(root, 'init', '-q')
    _git(root, 'add', '-A')
    _git(root, 'commit', '-qm', 'base')
    return _git(root, 'rev-parse', 'HEAD')


def test_a_rename_gives_the_old_and_the_new_path(tmp_path):
    base = _repository(tmp_path, {'tests/helpers_thing.py': 'X = 1\n'})
    _git(tmp_path, 'mv', 'tests/helpers_thing.py', 'tests/helpers_renamed.py')
    _git(tmp_path, 'commit', '-qm', 'rename')
    _, changed = selection.changed_against(tmp_path, base)
    assert changed == ['tests/helpers_renamed.py', 'tests/helpers_thing.py']


def test_a_change_no_rule_maps_exits_non_zero(tmp_path, monkeypatch, capsys):
    tree = tmp_path / 'tree'
    tree.mkdir()
    base = _repository(tree, {'src/rosetta/lonely.py': 'Y = 2\n', 'tests/unit-durations.json': '{"ms": {}}',
                              'docs/agent-workflow.md': '<!-- context-map:start --><!-- context-map:end -->\n'})
    (tree / 'src/rosetta/lonely.py').write_text('Y = 3\n', encoding='utf-8')
    _git(tree, 'commit', '-qam', 'change')
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'state'))
    assert selection.main(['--base', base, '--budget', 'full'], root=tree) == 2
    assert 'no rule maps: src/rosetta/lonely.py' in capsys.readouterr().out.splitlines()


def test_a_run_started_with_sigint_ignored_is_refused(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(ROOT), XDG_STATE_HOME=str(tmp_path))
    proc = subprocess.run([sys.executable, '-m', 'tests.devtools.selection', '--run'], cwd=ROOT,
                          env=env, capture_output=True, text=True, timeout=60, check=False,
                          preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN))
    assert proc.returncode == 2
    assert proc.stdout.startswith('selection: refused: this process ignores SIGINT')
