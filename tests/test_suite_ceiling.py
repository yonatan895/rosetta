"""The limits on what tests and documents may cost (scripts/suite_ceiling.py), on a small committed checkout."""
import base64
import json
import subprocess

import pytest
from scripts import suite_ceiling as sc

KNOWN = {f'tests/test_a.py::test_{n}': 1000 for n in range(5)}


@pytest.fixture
def checkout(tmp_path):
    """Five known tests of a second each, as many bytes of tests as of code, and half as many of documents."""
    for path, text in {'src/a.py': 'a' * 1000, 'scripts/b.sh': 'b' * 1000, 'docs/c.md': 'c' * 1000, 'docs/release-notes.md': 'n' * 9000, 'tests/test_a.py': 't' * 2000,
                       sc.RECORD: json.dumps({'schema_version': 1, 'default_ms': 5, 'ms': KNOWN}),
                       sc.CEILING: '{"seconds": 5, "test_percent": 100, "doc_percent": 50}'}.items():
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_text(text)
    for args in (['init', '-q'], ['add', '.'], ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '-m', 'x']):
        subprocess.run(['git', *args], cwd=tmp_path, check=True, capture_output=True)
    return tmp_path


def junit(root, seconds):
    cases = ''.join(f'<testcase time="{time}"><properties><property name="native_nodeid" '
                    f'value="{base64.b64encode(node.encode()).decode()}"/></properties></testcase>' for node, time in seconds.items())
    (root / 'evidence-unit-1-attempt-1').mkdir()
    (path := root / 'evidence-unit-1-attempt-1/tests.xml').write_text(f'<testsuite>{cases}</testsuite>')
    return path


def run(root, capsys, *args):
    code = sc.main([*map(str, args), '--root', str(root)])
    return code, ''.join(capsys.readouterr())


def test_more_seconds_or_more_test_code_than_allowed_fails_and_a_raise_is_named(checkout, capsys):
    assert run(checkout, capsys, 'check', '--base', 'HEAD') == (
        0, ('recorded seconds: 5 of at most 5\nbytes of test code per 100 bytes of code: 100 of at most 100\n'
            'bytes of documents per 100 bytes of code: 50 of at most 50\n'))
    (checkout / 'tests/test_a.py').write_text('t' * 2001)
    code, said = run(checkout, capsys, 'check')
    assert code == 1 and 'OVER THE CEILING: 101 bytes of test code' in said and 'recorded seconds, at most' not in said
    (checkout / 'docs/c.md').write_text('c' * 1001)
    assert 'OVER THE CEILING: 51 bytes of documents' in run(checkout, capsys, 'check')[1]
    (checkout / sc.CEILING).write_text('{"seconds": 4, "test_percent": 101, "doc_percent": 50}')
    code, said = run(checkout, capsys, 'check', '--base', 'HEAD')
    assert code == 1 and 'OVER THE CEILING: 5 recorded seconds, at most 4' in said and '100 -> 101: the maintainer decides' in said


def test_a_cut_of_documents_lowers_its_number_without_a_run(checkout, capsys):
    (checkout / 'docs/c.md').write_text('c' * 600)
    assert run(checkout, capsys, 'refresh')[0] == 0
    assert json.loads((checkout / sc.CEILING).read_text()) == {'seconds': 5, 'test_percent': 100, 'doc_percent': 30}
    assert json.loads((checkout / sc.RECORD).read_text())['ms'] == KNOWN


def test_new_slow_tests_are_refused_by_name_and_a_slow_runner_is_not(checkout, capsys):
    """The runner is three times as slow: 45 s of a new test are 15 s of the record."""
    slow = dict.fromkeys(KNOWN, 3)
    assert run(checkout, capsys, 'check', '--junit', junit(checkout, slow | {'tests/test_b.py::test_new': 45}))[0] == 0
    path = checkout / 'evidence-unit-1-attempt-1/tests.xml'
    path.write_text(path.read_text().replace('"45"', '"135"'))
    code, said = run(checkout, capsys, 'check', '--junit', path)
    assert code == 1 and 'NEW AND SLOW' in said and '45.0 s  tests/test_b.py::test_new' in said and 'test_a.py' not in said


def test_refresh_keeps_the_scale_of_the_record_and_only_lowers_the_ceiling(checkout, capsys):
    # A runner half as fast; one test was made cheaper, and one is slower by no more than chance.
    ran = dict.fromkeys(KNOWN, 2) | {'tests/test_a.py::test_4': 0.4, 'tests/test_a.py::test_3': 2.8}
    junit(checkout, ran)
    code, said = run(checkout, capsys, 'refresh', checkout)
    assert code == 0 and '2.00 times as slow' in said
    assert json.loads((checkout / sc.RECORD).read_text())['ms'] == KNOWN | {'tests/test_a.py::test_4': 200}
    assert json.loads((checkout / sc.CEILING).read_text()) == {'seconds': 5, 'test_percent': 100, 'doc_percent': 50}
    (checkout / sc.CEILING).write_text('{"seconds": 3, "test_percent": 200, "doc_percent": 90}')
    code, said = run(checkout, capsys, 'refresh', checkout)
    assert code == 1 and 'OVER THE CEILING: 5 recorded seconds, at most 3' in said
    assert json.loads((checkout / sc.CEILING).read_text()) == {'seconds': 3, 'test_percent': 100, 'doc_percent': 50}


@pytest.mark.parametrize('text', ['', '{"seconds": 5, "test_percent": 100}', '{"seconds": 5, "test_percent": 100, "doc_percent": true}',
                                  '{"seconds": 5, "test_percent": 100, "doc_percent": 50, "x": 1}'])
def test_a_ceiling_of_another_form_stops_the_check(checkout, capsys, text):
    (checkout / sc.CEILING).write_text(text)
    assert run(checkout, capsys, 'check')[0] == 2
