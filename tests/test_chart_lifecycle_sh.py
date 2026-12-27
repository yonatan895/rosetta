"""Hermetic lifecycle rehearsal: A/A/B/failed-B/rollback/B/redeploy-A.

scripts/ci/chart_lifecycle.sh must prove the release sequence with structural guards, not Helm's exit
codes alone. Every guard is tripped here once, on a stand-in for helm and kubectl.
"""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers_airgap import MODEL_CONFIG_FILES, copy_repo_files, write_stub

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts/ci/chart_lifecycle.sh'

# helm and kubectl in one: a small file in $CLUSTER for each value, one record in calls for each call, and
# an applied-* file for each object. The environment names the fault.
CLUSTER = r"""#!/bin/sh
cd "$CLUSTER" || exit 64
printf '%s\037' "${0##*/}" "$@" '
' >> calls
value() { v=; [ ! -e "$1" ] || IFS= read -r v < "$1" || :; }
put() { printf '%s\n' "$2" > "$1"; }
if [ "${0##*/}" = helm ]; then
    value rev
    case "$1 $*" in
        lint*) ;;
        install*) put rev 1; put status deployed; put values a ;;
        upgrade*" images.agent.tag="*)
            [ "${BAD_IMAGE:-}" != serves ] || exit 0
            [ "${BAD_IMAGE:-}" = refused ] || put bad-image yes
            put status failed
            echo 'Error: timed out waiting for the condition' >&2
            exit 1 ;;
        upgrade*)
            put rev $((v + 1)); put status deployed
            case " $* " in *" $VALUES_B "*) put values b ;; *) put values a ;; esac ;;
        rollback*) put rev "$3"; put status deployed; put values a ;;
        status*) value rev; rev=$v; value status; printf '{"version": %s, "info": {"status": "%s"}}\n' "$rev" "$v" ;;
        'get get manifest '*)
            [ "${UNREADABLE:-}" != release ] || exit 1
            printf 'kind: Deployment\nmetadata:\n  name: rag-agent\n---\nkind: PersistentVolumeClaim\n'
            [ "${STATEFULSET:-}" != release ] || printf -- '---\nkind: StatefulSet\n' ;;
        *) exit 64 ;;
    esac
    exit
fi
namespace=
while [ "$1" = -n ]; do namespace=$2; shift 2; done
case "$*" in
    'create namespace '*) [ -z "${NAMESPACE_EXISTS:-}" ] || exit 1 ;;
    'create service externalname '*' --dry-run=client -o yaml') printf 'kind: Service\nmetadata:\n  name: %s\n' "$4" ;;
    'apply -f -') cat > "applied-$$" ;;
    'get secret '* | 'get configmap '*)
        printf 'kind: %s\nmetadata:\n  name: %s\n  namespace: %s\n' "$2" "$3" "$5"
        printf '  uid: u1\n  resourceVersion: "99"\n  creationTimestamp: "2026-01-01T00:00:00Z"\ndata:\n  k: dmFs\n' ;;
    'get pvc '*)
        [ "${UNREADABLE:-}" != pvc ] || exit 1
        value "reads-$namespace"; put "reads-$namespace" x
        # The claims of the namespace named here are others at every read after the first.
        [ -z "$v" ] || [ "${CLAIMS_CHANGE:-}" != "$namespace" ] || namespace=another
        echo "claim-of-$namespace" ;;
    'get sts '*) [ "${STATEFULSET:-}" != namespace ] || echo 'qdrant   1/1   1m' ;;
    'get deploy/rag-agent '*'.image}')
        [ -e bad-image ] && echo test/agent:@BAD_TAG@ || echo test/agent:good ;;
    'get deploy/rag-agent '*OTEL_DEPLOYMENT_ENVIRONMENT*)
        value values
        [ "$v-${B_SERVES:-yes}" != b-yes ] || printf %s "$B_MARKER" ;;
    'rollout status deploy/rag-agent '* | 'wait --for=condition=Available deploy/rag-agent '*) ;;
    'exec deploy/rag-agent -- python3 '*) [ -z "${SMOKE_FAILS:-}" ] || exit 1 ;;
    'delete '*) ;;
    *) exit 64 ;;
esac
""".replace('@BAD_TAG@', '0' * 40)


def calls(cluster):
    """[tool, argument, ...] for each call, in order."""
    log = cluster / 'calls'
    return [record.split('\x1f') for record in log.read_text().split('\x1f\n\x1f')[:-1]] if log.exists() else []


@pytest.fixture()
def rehearse(tmp_path):
    """Runs the rehearsal once: the result, Helm's calls, kubectl's by verb, and the objects applied."""
    bindir, cluster, chart = tmp_path / 'bin', tmp_path / 'cluster', tmp_path / 'chart'
    for directory in (bindir, cluster, chart):
        directory.mkdir()
    for tool in ('helm', 'kubectl'):
        write_stub(bindir / tool, CLUSTER)
    for path in (chart / 'Chart.yaml', tmp_path / 'a.yaml', tmp_path / 'b.yaml'):
        path.write_text('')

    def run(**env):
        env = {'PATH': f'{bindir}{os.pathsep}{os.environ["PATH"]}', 'CLUSTER': str(cluster), 'VALUES_B': str(tmp_path / 'b.yaml'),
               'DATA_NS': 'data-plane', 'B_MARKER': 'lifecycle-B', **env}
        env = {name: value for name, value in env.items() if value is not None}
        result = subprocess.run(['sh', str(SCRIPT), 'chart-ns', str(chart), str(tmp_path / 'a.yaml'), str(tmp_path / 'b.yaml')],
                                env=env, text=True, capture_output=True, check=False, timeout=30)
        made = calls(cluster)
        verbs = {}
        for tool, *args in made:
            if tool == 'kubectl':
                verbs.setdefault(args[2] if args[0] == '-n' else args[0], []).append(args)
        return result, [args for tool, *args in made if tool == 'helm'], verbs, [p.read_text() for p in cluster.glob('applied-*')]
    return run


def _mutations(helm):
    return [args for args in helm if args[0] in ('install', 'upgrade', 'rollback')]


def _copies(applied):
    """The names of the objects copied into the chart's namespace, none with the identity of its source."""
    copies = [text for text in applied if '\n  namespace: chart-ns\n' in text]
    assert not re.search('uid:|resourceVersion:|creationTimestamp:', ''.join(copies))
    return sorted(re.findall(r'(?m)^  name: (\S+)$', ''.join(copies)))


def test_full_sequence_green(rehearse, tmp_path):
    """The whole sequence with all that a caller may add: a further values file, whose path stays one
    argument, and the bundled OpenObserve. Its pod and the agent's telemetry header read the operator's
    Secret, so the chart's namespace needs a copy or both pods stay in CreateContainerConfigError."""
    a, b, scale = str(tmp_path / 'a.yaml'), str(tmp_path / 'b.yaml'), tmp_path / 'scale values [kind].yaml'
    scale.write_text('')
    result, helm, kubectl, applied = rehearse(SCALE_VALUES=str(scale), OTEL_BUNDLED='1')
    assert result.returncode == 0, result.stderr
    assert 'chart lifecycle complete' in result.stdout
    # The step and its values files. The failing step is A with a tag that no registry has.
    steps = [args for args in helm if args[0] == 'lint'] + _mutations(helm)
    assert [(args[0], args[args.index('-f'):] if '-f' in args else []) for args in steps] == [
        (step, ['-f', values, '-f', str(scale)] if values else []) for step, values in (
            ('lint', a), ('install', a), ('upgrade', a), ('upgrade', b), ('upgrade', a), ('rollback', None), ('upgrade', b),
            ('upgrade', a))]
    assert [i for i, args in enumerate(steps) if '--set' in args] == [4]
    assert steps[4][steps[4].index('--set') + 1] == 'images.agent.tag=' + '0' * 40
    # Back to the revision that the install had.
    assert 'A installed at revision 1' in result.stdout and steps[5][1:3] == ['chart-lifecycle', '1']
    for args in steps[1:]:
        assert '--server-side=false' in args
        assert [arg for arg in args if re.fullmatch('--timeout=[0-9]+[smh]', arg)], args  # Helm needs a unit
    # After each of the seven steps: the guards, the agent's rollout and a search. After the failed one the rollout
    # cannot end, so its place is taken by the availability of the pods that still serve.
    assert len(kubectl['exec']) == 7 and all('smoke_search.py' in ' '.join(args) for args in kubectl['exec'])
    assert (len(kubectl['rollout']), len(kubectl['wait'])) == (6, 1)
    assert sum('sts' in args for args in kubectl['get']) == 7
    [delete] = kubectl['delete']
    assert delete[:3] == ['delete', 'namespace', 'chart-ns']
    assert {verb for verb, made in kubectl.items() for args in made if 'data-plane' in args} == {'get'}
    assert _copies(applied) == ['openobserve-credentials', 'qdrant-apikey', 'test-gateway-ca', 'test-gateway-keys']


def test_preexisting_namespace_is_kept(rehearse):
    """Also the sequence with nothing added: no OpenObserve Secret is read, no further values file is passed."""
    result, helm, kubectl, applied = rehearse(NAMESPACE_EXISTS='1', OTEL_BUNDLED='0')
    assert result.returncode == 0, result.stderr
    assert 'delete' not in kubectl
    assert not [args for args in kubectl['get'] if 'openobserve-credentials' in args]
    assert _copies(applied) == ['qdrant-apikey', 'test-gateway-ca', 'test-gateway-keys']
    assert {args.count('-f') for args in _mutations(helm) if args[0] != 'rollback'} == {1}


@pytest.mark.parametrize(('env', 'steps', 'needle'), [
    pytest.param({'UNREADABLE': 'pvc'}, 0, '', id='claims-unreadable'),
    pytest.param({'CLAIMS_CHANGE': 'chart-ns'}, 1, 'chart-namespace PVC identities changed', id='chart-claims-changed'),
    pytest.param({'CLAIMS_CHANGE': 'data-plane'}, 1, 'data-plane PVC identities changed', id='data-claims-changed'),
    pytest.param({'STATEFULSET': 'namespace'}, 1, 'chart namespace owns a StatefulSet', id='statefulset'),
    pytest.param({'STATEFULSET': 'release'}, 1, 'release manifest owns a StatefulSet', id='statefulset-in-the-release'),
    pytest.param({'UNREADABLE': 'release'}, 1, 'release manifest owns a StatefulSet', id='release-unreadable'),
    pytest.param({'SMOKE_FAILS': '1'}, 1, '', id='search-fails'),
    pytest.param({'B_SERVES': 'no'}, 3, 'serving B expected', id='b-not-serving'),
    pytest.param({'BAD_IMAGE': 'serves'}, 4, 'fault injection unexpectedly succeeded', id='fault-succeeds'),
    pytest.param({'BAD_IMAGE': 'refused'}, 4, 'fault image was not admitted', id='fault-not-admitted'),
])
def test_guards_trip(rehearse, env, steps, needle):
    """Each ends the rehearsal at the first step that shows it, and the namespace stays for the diagnosis."""
    result, helm, kubectl, _ = rehearse(**env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert needle in result.stderr and 'failure diagnostics (namespace chart-ns kept)' in result.stderr
    assert (len(_mutations(helm)), 'delete' in kubectl) == (steps, False)
    assert 'chart lifecycle complete' not in result.stdout


def test_missing_data_ns_fails_closed(rehearse):
    result, helm, kubectl, _ = rehearse(DATA_NS=None)
    assert result.returncode == 1
    assert 'DATA_NS is required' in result.stderr
    assert (helm, kubectl) == ([], {})


def test_published_bundle_entry_uses_resolved_operator_values(tmp_path):
    import yaml

    root = tmp_path / 'verified source'
    for relative in ('scripts/ci', 'scripts/airgap'):
        (root / relative).mkdir(parents=True)
    copy_repo_files(root, 'scripts/ci/rehearse_chart.sh', 'scripts/airgap/common.sh', 'scripts/airgap/map_values.py',
                    'scripts/airgap/env_file.py', *MODEL_CONFIG_FILES)
    (root / 'airgap.env').write_text(
        'INTERNAL_REGISTRY=registry.test/team\nNAMESPACE=file-namespace\n'
        'IMAGE_SHA=' + 'a' * 40 + '\n'
        'STORAGE_CLASS=local-path\nEMBED_MODEL=mock-embed\nOPENWEBUI_ENABLED=false\n'
        'EMBED_MODEL_REVISION="revision with spaces | and pipes"\n'
        'DENSE_DIM=1024\nEMBED_BASE_URL=https://test-gateway:4000/v1\n'
        'CORPUS_PVC=corpus\nPULL_SECRET=rehearsal-pull\n'
    )
    (root / 'scripts/ci/chart_lifecycle.sh').write_text(
        '#!/bin/sh\nset -eu\n'
        'test "$DATA_NS" = cli-namespace\n'
        'test "$PULL_SECRET_SRC" = rehearsal-pull\n'
        'test "$B_MARKER" = chart-lifecycle-B\n'
        'test "$*" = "cli-namespace-chart charts/rosetta dist/chart-lifecycle-a.yaml dist/chart-lifecycle-b.yaml"\n'
        'touch lifecycle-invoked\n'
    )
    (root / 'scripts/ci/chart_options.py').write_text(
        'import sys\nprint(*sys.argv[1:], file=open("options", "w"))\n')
    bindir, cluster = tmp_path / 'bin', tmp_path / 'cluster'
    bindir.mkdir()
    cluster.mkdir()
    write_stub(bindir / 'kubectl', CLUSTER)
    result = subprocess.run(
        ['sh', str(root / 'scripts/ci/rehearse_chart.sh')],
        env={'PATH': str(bindir) + os.pathsep + os.environ['PATH'], 'NAMESPACE': 'cli-namespace',
             'CLUSTER': str(cluster)},
        text=True, capture_output=True, check=False, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert (root / 'lifecycle-invoked').exists()
    assert (root / 'options').read_text() == 'admit cli-namespace-options\n'
    # The rehearsal's agent, in its own namespace, is admitted to Qdrant for the rehearsal only.
    admit, remove = calls(cluster)
    [applied] = cluster.glob('applied-*')
    policy = yaml.safe_load(applied.read_text())
    assert admit[:4] == ['kubectl', '-n', 'cli-namespace', 'apply']
    assert remove[:6] == ['kubectl', '-n', 'cli-namespace', 'delete', 'networkpolicy', policy['metadata']['name']]
    assert policy['spec']['ingress'] == [{
        'from': [{'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'cli-namespace-chart'}},
                  'podSelector': {'matchLabels': {'app': 'rag-agent'}}}],
        'ports': [{'protocol': 'TCP', 'port': 6333}]}]
    a, b = [yaml.safe_load((root / f'dist/chart-lifecycle-{suffix}.yaml').read_text())
            for suffix in ('a', 'b')]
    assert a['ingest']['enabled'] is False
    assert a['models']['embedding']['revision'] == 'revision with spaces | and pipes'
    assert a['pullSecret']['name'] == 'rehearsal-pull'
    assert a['tracing']['deploymentEnvironment'] == 'chart-lifecycle-A'
    assert b['tracing']['deploymentEnvironment'] == 'chart-lifecycle-B'
    a['tracing']['deploymentEnvironment'] = b['tracing']['deploymentEnvironment']
    assert a == b


def test_option_sets_reach_all_but_a_planted_option(tmp_path, monkeypatch):
    """Every branch of the chart is reached by a set of options, a planted one is found, and so are a kind that
    no set renders and a volume claim with two sizes. It renders the whole chart twelve times, for six sets with
    and without marks, and takes more than 5 seconds: one render serves all three refusals, so the first does
    not end it here."""
    for name in ('charts', 'scripts'):
        shutil.copytree(ROOT / name, tmp_path / name)
    for name in ('deploy', 'src', 'images.txt'):
        (tmp_path / name).symlink_to(ROOT / name)
    templates = tmp_path / 'charts/rosetta/templates'
    # No mark may turn any object on.
    (templates / '_planted.tpl').write_text('''{{- if .Values.x }}
- --two
{{- end }}
{{- define "extra" }}{{ .Values.x | default "" }}{{ end }}
{{- define "text" }}{{ if .Values.openwebui.enabled }}{{ include "extra" . }}{{ end }}{{ end }}
{{- define "block" }}{{ if .Values.networkPolicy.allowedNamespaces }}{{ indent 0 "" }}{{ end }}{{ end }}
''')
    planted = '''{{- with include "text" . }}
apiVersion: v1
kind: Secret
metadata:
  name: planted
  {{- . | nindent 2 }}
{{- end }}
'''
    (templates / 'planted.yaml').write_text(planted)
    (templates / 'marked.yaml').write_text(planted.replace('text', 'block'))
    limits = tmp_path / 'scripts/ci/chart-options/limits-options.yaml'
    before = limits.read_text()
    limits.write_text(before.replace('openobserve:\n', 'openobserve:\n  storage_size: 20Gi\n'))
    assert limits.read_text() != before
    spec = importlib.util.spec_from_file_location('planted_chart_options', tmp_path / 'scripts/ci/chart_options.py')
    tool = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, tool)
    spec.loader.exec_module(tool)
    refused = []
    monkeypatch.setattr(tool, 'fail', refused.append)
    tool.rendered_sets('chart-options')
    parts, *others = refused
    assert parts.splitlines()[1:] == [
        '  Secret/planted (rosetta/templates/marked.yaml; option set 3-no-live-source) changes with the marks in',
        '  _planted.tpl:1:1 {{- if .Values.x }}',
        '  planted.yaml:1:1 {{- with include "text" . }}', '  rosetta/templates/planted.yaml']
    assert others == ['kinds in the templates that no option set renders: Secret',
                      'a volume claim needs one size in all option sets:\n  openobserve-data: 10Gi, 20Gi']


def test_option_sets_that_are_missing_fail_the_command(tmp_path):
    """The command itself, on the one refusal that needs no render."""
    copy_repo_files(tmp_path, 'scripts/ci/chart_options.py')
    result = subprocess.run([sys.executable, str(tmp_path / 'scripts/ci/chart_options.py'), 'coverage'],
                            text=True, stderr=subprocess.PIPE, check=False)
    assert (result.returncode, result.stderr) == (1, 'chart-options: FAIL: no option set in scripts/ci/chart-options\n')
