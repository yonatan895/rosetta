"""Deterministic test selection for local verification."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from scripts import agent_models
from scripts import local_selection as ls

from tests.helpers_airgap import copy_repo_files

ROOT = Path(__file__).resolve().parents[1]

TREE = {
    'src/rosetta/__init__.py': '',
    'src/rosetta/core.py': 'VALUE = 1\n',
    'src/rosetta/api.py': 'from rosetta import core\n',
    'src/rosetta/rel/__init__.py': '',
    'src/rosetta/rel/mod.py': 'from .. import core\n',
    'src/rosetta/contracted.py': 'X = 1\n',
    'src/rosetta/orphan.py': 'Y = 1\n',
    'src/rosetta/static/app.js': '// asset\n',
    'src/rosetta/harnessed.py': 'Z = 1\n',
    'scripts/a.py': '',
    'scripts/a/__init__.py': '',
    'scripts/a/b.py': '',
    'scripts/x/foo.py': '',
    'scripts/runner.py': 'import rosetta.api\n',
    'scripts/tool.sh': 'true\n',
    'tests/__init__.py': '',
    'tests/conftest.py': '',
    'tests/helpers_run.py': 'RUNNER = "scripts/runner.py"\n',
    'tests/test_api.py': 'from rosetta.api import core\n',
    'tests/test_rel.py': 'import rosetta.rel.mod\n',
    'tests/test_runner.py': 'from tests import helpers_run\n',
    'tests/test_tool.py': 'SCRIPT = ("scripts", "tool.sh")\n',
    'tests/test_toolbox.py': 'NAMES = ("my_tool.sh", "tool.shx")\n',
    'tests/test_names.py': 'PATHS = ("see foo.py", "scripts.a.b", "scripts/a.py-x")\n',
    'tests/test_static.py': 'ASSET = "app.js"\n',
    'tests/test_other.py': '',
    'tests/test_ingest_publish.py': '',
    'tests/test_local_verify.py': 'HARNESS = ("src/rosetta/harnessed.py", "scripts/tool.sh")\n',  # never selected
    'docs/agent-workflow.md': (
        '<!-- context-map:start -->\n'
        '| Contract | Canonical owner | Boundaries to inspect | Evidence home |\n'
        '|---|---|---|---|\n'
        '| demo | [Owner](demo.md) | [Contracted](../src/rosetta/contracted.py) '
        '| [Other tests](../tests/test_other.py) |\n'
        '<!-- context-map:end -->\n'),
}


@pytest.fixture
def tree(tmp_path):
    for rel, text in TREE.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    return tmp_path


@pytest.mark.parametrize('changed, expected', [
    # Import closure through an importing module and a relative import, plus a
    # script that imports it and is run by path from a helper the test imports.
    (['src/rosetta/core.py'], ['tests/test_api.py', 'tests/test_rel.py', 'tests/test_runner.py']),
    (['scripts/tool.sh'], ['tests/test_tool.py']),  # basename; my_tool.sh and tool.shx are different files
    (['scripts/x/foo.py'], ['tests/test_names.py']),  # basename of a script inside a sentence
    (['scripts/a/b.py'], ['tests/test_names.py']),  # module name
    (['scripts/a.py'], ['tests/test_names.py']),  # path; what follows it is no word character
    (['src/rosetta/static/app.js'], ['tests/test_static.py']),
    (['src/rosetta/contracted.py'], ['tests/test_other.py']),  # context-map evidence
    (['tests/test_other.py'], ['tests/test_other.py']),
])
def test_each_rule_selects_exactly_the_exercising_tests(tree, changed, expected):
    selection = ls.select(changed, root=tree)
    assert (selection.tier, list(selection.tests), selection.unmapped) == ('T1', expected, ())
    assert selection.reasons == {test: tuple(changed) for test in expected}


def test_unmapped_guarded_change_is_reported_but_prose_and_deletions_are_not(tree):
    selection = ls.select(['src/rosetta/orphan.py', 'src/rosetta/gone.py', 'docs/notes.md'],
                          root=tree)
    assert selection.unmapped == ('src/rosetta/orphan.py',)
    assert selection.tests == ()


@pytest.mark.parametrize('broad', ['tests/conftest.py', 'pyproject.toml', 'requirements.dev.lock.txt',
                                   'taskfiles/quality.yml', 'scripts/tools/run-task.sh'])
def test_broad_change_escalates_to_t2_without_slow_modules(tree, broad):
    selection = ls.select([broad, 'scripts/tool.sh'], root=tree)
    assert selection.tier == 'T2' and selection.broad == (broad,)
    unit = {p for p in ls.all_unit_modules(tree)}
    assert set(selection.tests) == unit - {'tests/test_ingest_publish.py', 'tests/test_local_verify.py'}


def test_slow_module_runs_in_t2_when_the_change_selects_it(tree):
    selection = ls.select(['tests/conftest.py', 'tests/test_ingest_publish.py'], root=tree)
    assert 'tests/test_ingest_publish.py' in selection.tests


def test_selection_is_deterministic_and_sorted(tree):
    changed = ['src/rosetta/core.py', 'scripts/tool.sh', 'src/rosetta/contracted.py']
    first, second = ls.select(changed, root=tree), ls.select(list(reversed(changed)), root=tree)
    assert first == second
    assert list(first.tests) == sorted(first.tests)
    assert first.as_record()['reasons']['tests/test_api.py'] == ['src/rosetta/core.py']


def _graph(root: Path, *files: str) -> ls.Graph:
    """The graph of these files of the repository, read as they are; the whole tree takes seconds to parse."""
    copy_repo_files(root, 'docs/agent-workflow.md', *files)
    return ls.build_graph(root)


@pytest.mark.parametrize('changed, required', [
    ('scripts/kube_forward.py', ('tests/test_kube_forward.py', 'tests/test_taskfile_contracts.py')),
    ('src/rosetta/agent/answer.py', ('tests/test_agent_api.py', 'tests/test_eval_answers.py')),
])
def test_a_change_selects_its_owning_suites_as_they_are_written(tmp_path, changed, required):
    selection = ls.select([changed], graph=_graph(tmp_path, changed, *required))
    assert (selection.tier, selection.unmapped) == ('T1', ())
    assert set(required) <= set(selection.tests)


def test_harness_only_change_is_recorded_instead_of_selected(tree):
    changed = ('src/rosetta/harnessed.py', 'tests/test_local_verify.py')
    selection = ls.select(list(changed), root=tree)
    assert (selection.tests, selection.unmapped, selection.harness) == ((), (), changed)
    assert selection.as_record()['harness'] == list(changed)


@pytest.fixture(scope='module')
def models_graph(tmp_path_factory):
    """The models, their tests and what those import, and one product module with its suite."""
    models = [path.relative_to(ROOT).as_posix() for pattern in ('specs/*.py', 'specs_agent_*.py')
              for path in (ROOT / 'tests').glob(pattern)]
    return _graph(tmp_path_factory.mktemp('models'), 'src/rosetta/agent/app.py', 'tests/test_agent_api.py',
                  'tests/helpers_devkit_kit.py', *models)


@pytest.mark.parametrize('changed, reason', [
    (['images/devkit/bin/mfr-agent-workers'], 'reaches them'),  # a described tool, run by path
    (['tests/specs/checker.py'], 'reaches them'),
    (['pyproject.toml'], 'can affect every test'),
    (['src/rosetta/agent/app.py', 'images/devkit/bin/mfr-' + 'new-tool'], 'no test maps to images/devkit/bin/mfr-'),
    ([], 'are not known'),  # an unreadable diff reads as no change
    (['src/rosetta/agent/app.py', 'docs/agents-vm.md', 'README.md'], None),
])
def test_the_agents_vm_models_run_unless_every_changed_file_is_known_not_to_reach_them(models_graph, changed, reason):
    found = agent_models.reason_to_run(changed, graph=models_graph)
    assert found is None if reason is None else reason in (found or 'left out')


def test_models_left_out_are_reported_as_skipped_and_run_without_a_base(tmp_path, monkeypatch, capsys):
    ran = []
    monkeypatch.setattr(ls, 'build_graph', lambda root: ls.Graph({}, {}, {}, {}))
    monkeypatch.setattr(agent_models, 'run', lambda: ran.append(1) or 7)
    monkeypatch.setattr(agent_models, 'changed_paths', lambda base, cwd: ['README.md'])
    summary, output = tmp_path / 'summary', tmp_path / 'output'
    files = ['--summary', str(summary), '--output', str(output)]
    assert agent_models.main(['choose', '--base', 'HEAD^1', *files]) == 0
    assert output.read_text() == 'run=no\n' and summary.read_text().startswith('SKIPPED, not run: ')
    assert agent_models.main(['run', '--base', 'HEAD^1']) == 0 and not ran
    assert agent_models.main(['run', '--base', '']) == 7 and ran
    assert 'passed' not in capsys.readouterr().out
    # GitHub: only the word this script writes leaves the run step out, and only a pull request has a base.
    steps = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())['jobs']['agent-models']['steps']
    choose, run = (s for s in steps if 'agent_models.py' in s.get('run', ''))
    assert 'if' not in choose and run['if'] == "steps.agent_models.outputs.run != 'no'"
    assert choose['id'] == 'agent_models' and run['run'] == 'python scripts/agent_models.py run'
    assert choose['env'] == {'MODELS_BASE': "${{ github.event_name == 'pull_request' && 'HEAD^1' || '' }}"}
