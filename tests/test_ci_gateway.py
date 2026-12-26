"""CI gateway wiring: explicit model legs, authenticated routing, failure propagation."""

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import threading
import urllib.error
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx2
import pytest
import yaml

from rosetta.config import Settings
from rosetta.retrieve.filters import parse_query, query_kind
from rosetta.retrieve.rerank import HttpReranker, probe_reranker
from tests.helpers_airgap import (
    copy_chart,
    install_rendering_helm,
    make_bin_tree,
    rendered_env,
    system_path,
    write_stub,
)

ROOT = Path(__file__).resolve().parents[1]


def workflow_file():
    return yaml.load((ROOT / ".github/workflows/e2e.yml").read_text(), Loader=yaml.CSafeLoader)  # Long text: libyaml.


@pytest.fixture(scope="session")
def resident_kubectl():
    """A hosted runner's first kubectl exec reads a cold disk (seen over 30 s), past the
    checker's 30 s decode guard: read the binary through once, outside the guard."""
    kubectl = shutil.which("kubectl")
    if kubectl:
        with open(kubectl, "rb") as binary:
            while binary.read(1 << 20):
                pass
    return kubectl


URL = "https://test-gateway:4000/v1"
GATEWAY = {"GATEWAY_BASE_URL": URL, "GATEWAY_API_KEY_SECRET": "test-gateway-keys", "GATEWAY_API_KEY_SECRET_KEY": "api-key",
           "EMBED_MODEL": "mock-embed", "LLM_MODEL_REASONING": "mock-reasoning"}
CONSUMERS = {
    "agent": ("Deployment", "rag-agent", ("EMBED", "LLM", "RERANK"), {"EMBED_MODEL": "mock-embed", "LLM_MODEL_REASONING": "mock-reasoning"}),
    "ingest": ("Job", "ingest", ("EMBED", "CONTEXT_LLM"), {"EMBED_MODEL": "mock-embed", "CONTEXT_LLM_MODEL": ""}),
}


def check_arguments(tree, *extra):
    return ["--env-file", str(tree / "airgap.env"), "--agent-render", str(tree / "dist/agent-rendered.yaml"),
            "--ingest-render", str(tree / "dist/ingest-rendered.yaml"), "--diagnostics", str(tree / "diagnostics/gateway.json"),
            "--shared-url", URL, "--secret-name", "test-gateway-keys", "--secret-key", "api-key",
            "--embed-model", "mock-embed", "--reasoning-model", "mock-reasoning", "--context-model", "", *extra]


def reference(name="test-gateway-keys", key="api-key", **more):
    return {"valueFrom": {"secretKeyRef": {"name": name, "key": key, **more}}}


def consumer(container, **changed):
    """One render as far as the checker reads it, every value right but the `changed`: the entry's
    fields, or a list of entries (none, or two under one name)."""
    kind, name, legs, models = CONSUMERS[container]
    env = {f"{leg}_BASE_URL": {"value": URL} for leg in legs} | {f"{leg}_API_KEY": reference() for leg in legs}
    env |= {key: {"value": value} for key, value in models.items()} | changed
    return {"apiVersion": "batch/v1" if kind == "Job" else "apps/v1", "kind": kind, "metadata": {"name": name},
            "spec": {"template": {"spec": {"containers": [{"name": container, "env": [
                {"name": key, **entry} for key, held in env.items() for entry in (held if isinstance(held, list) else [held])]}]}}}}


@pytest.fixture
def gateway_check(tmp_path, resident_kubectl, monkeypatch, capsys):
    """Run the checker over hand-written files; give its FAIL lines and its diagnostics. Its exit code, both
    texts and the kept file always agree, and hold nothing that a value marked private carried."""
    monkeypatch.setenv("GOGC", "off")

    def check(agent, ingest, *extra, after_ingest="", **source):
        (tmp_path / "dist").mkdir(exist_ok=True)
        (tmp_path / "airgap.env").write_text("".join(f"{key}={value}\n" for key, value in {**GATEWAY, **source}.items()))
        (tmp_path / "dist/agent-rendered.yaml").write_text(yaml.safe_dump_all(agent))
        (tmp_path / "dist/ingest-rendered.yaml").write_text(yaml.safe_dump_all(ingest) + after_ingest)
        code = _load_script("check_gateway_rendering").main(check_arguments(tmp_path, *extra))
        out, err = capsys.readouterr()
        kept = (tmp_path / "diagnostics/gateway.json").read_text()
        failures = [line.removeprefix("FAIL: ") for line in err.splitlines()]
        assert (code, json.loads(kept)["errors"], json.loads(kept)["passed"]) == (int(bool(failures)), failures, not failures)
        assert "private-" not in out + err + kept
        return failures, kept

    return check


def test_the_pipelines_renders_pass_the_gateway_check_also_after_a_local_patch(tmp_path, resident_kubectl, capsys):
    context_model = "context alias | : /v2"  # only quotes keep it one text, in the shell and in YAML
    make_bin_tree(tmp_path, ["common.sh", "validate.sh", "deploy.sh", "ingest.sh",
                            "smoke.sh", "pipeline.sh", "map_values.py"])
    copy_chart(tmp_path)
    shutil.copy(ROOT / "charts/qdrant-openshift.values.yaml", tmp_path / "charts")
    shutil.copy(ROOT / "images.txt", tmp_path / "images.txt")
    for name in ("skopeo", "kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, "#!/bin/sh\nexit 0\n")
    install_rendering_helm(tmp_path)
    example = [line for line in (ROOT / "airgap.env.example").read_text().splitlines()
               if not line.startswith(("EMBED_BASE_URL=", "LLM_BASE_URL="))]
    (tmp_path / "airgap.env").write_text("\n".join([*example, *(f"{key}={value}" for key, value in {
        **GATEWAY, "INTERNAL_REGISTRY": "registry.example/test", "NAMESPACE": "gateway-test", "IMAGE_SHA": "a" * 40,
        "STORAGE_CLASS": "standard", "CORPUS_PVC": "corpus", "DENSE_DIM": "1024", "EMBED_MODEL_REVISION": "mock-embed@ci",
        "QDRANT_SHARD_NUMBER": "1", "QDRANT_REPLICATION_FACTOR": "1", "QDRANT_WRITE_CONSISTENCY_FACTOR": "1",
        "OPENWEBUI_ENABLED": "false",  # default-on (ADR-0008): this file opts out explicitly
        "CONTEXTUAL_EMBED_ENABLED": "true", "CONTEXT_LLM_MODEL": shlex.quote(context_model)}.items())]) + "\n")
    pipeline = subprocess.run(["sh", "scripts/airgap/pipeline.sh", "--skip-load"], cwd=tmp_path,
                              env={"PATH": system_path(tmp_path / "bin"), "AIRGAP_DRYRUN": "1"},
                              capture_output=True, text=True, check=False)
    assert pipeline.returncode == 0, pipeline.stdout + pipeline.stderr
    path = tmp_path / "dist/ingest-rendered.yaml"
    rendered = path.read_text()
    env = rendered_env(rendered, "ingest")
    assert (env["CONTEXT_LLM_MODEL"], env["CONTEXTUAL_EMBED_ENABLED"], env["CONTEXT_LLM_BASE_URL"]) == (context_model, "true", URL)
    assert URL in (tmp_path / "dist/rosetta-release-values.yaml").read_text()
    # The rehearsal's own patch writes the Secret key without its quotes; the Job means the same.
    patched = subprocess.run(["kubectl", "patch", "--local", "-f", str(path),
                              "-p", '{"metadata":{"labels":{"rehearsal":"true"}}}', "-o", "yaml"],
                             capture_output=True, text=True, check=False)
    assert patched.returncode == 0, patched.stderr
    assert 'key: "api-key"' in rendered and 'key: "api-key"' in (tmp_path / "dist/agent-rendered.yaml").read_text()
    assert 'key: "api-key"' not in patched.stdout and "key: api-key" in patched.stdout
    assert yaml.safe_load(rendered)["spec"] == yaml.safe_load(patched.stdout)["spec"]
    path.write_text(patched.stdout)
    # As the workflow starts it, then once more with the alias the file does not hold.
    result = subprocess.run([sys.executable, str(ROOT / "scripts/ci/check_gateway_rendering.py"),
                             *check_arguments(tmp_path, "--context-model", context_model)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    diagnostic = json.loads((tmp_path / "diagnostics/gateway.json").read_text())
    assert diagnostic["passed"] is True and len(diagnostic["consumers"]) == 5
    assert _load_script("check_gateway_rendering").main(check_arguments(tmp_path)) == 1
    assert capsys.readouterr().err.splitlines() == [
        "FAIL: operator configuration CONTEXT_LLM_MODEL: selected value differs from expected mode",
        "FAIL: Job/ingest container ingest env CONTEXT_LLM_MODEL: model alias differs"]


def test_gateway_check_names_each_wrong_value_by_its_consumer(gateway_check):
    wrong_url = "https://user:private-password@wrong-host/private-path?key=private-token#private-fragment"
    elsewhere = reference(name="private-secret", key="alias")
    failures, kept = gateway_check(
        [consumer("agent", EMBED_API_KEY=reference(key="embed-api-key"), LLM_BASE_URL={"value": wrong_url},
                  LLM_API_KEY=reference(name="private-key+in/place=of-a-name"), RERANK_BASE_URL={"value": URL, **elsewhere},
                  RERANK_API_KEY={"value": "private-key", **reference()}, EMBED_MODEL={"value": "mock-embed", **elsewhere},
                  LLM_MODEL_REASONING={"value": "private-model"})],
        [consumer("ingest", EMBED_API_KEY=reference(optional=True), CONTEXT_LLM_BASE_URL={"value": wrong_url},
                  CONTEXT_LLM_API_KEY={"value": "private-key"}, EMBED_MODEL=[{"value": "mock-embed"}] * 2, CONTEXT_LLM_MODEL=[])],
        CONTEXT_LLM_MODEL="private-model")
    url, secret, model = ("resolved URL differs from expected precedence", "required Secret name/key reference differs",
                          "model alias differs")
    assert failures == [
        "operator configuration CONTEXT_LLM_MODEL: selected value differs from expected mode",
        *(f"Deployment/rag-agent container agent env {said}" for said in (
            f"EMBED_API_KEY: {secret}", f"LLM_BASE_URL: {url}", f"LLM_API_KEY: {secret}", f"RERANK_BASE_URL: {url}",
            f"RERANK_API_KEY: {secret}", f"EMBED_MODEL: {model}", f"LLM_MODEL_REASONING: {model}")),
        *(f"Job/ingest container ingest env {said}" for said in (
            f"EMBED_API_KEY: {secret}", f"CONTEXT_LLM_BASE_URL: {url}", f"CONTEXT_LLM_API_KEY: {secret}",
            "EMBED_MODEL: expected exactly one entry", f"EMBED_MODEL: {model}",
            "CONTEXT_LLM_MODEL: expected exactly one entry", f"CONTEXT_LLM_MODEL: {model}"))]
    assert "wrong-host" in kept


def test_gateway_check_requires_exact_consumer_identity(gateway_check):
    agent, ingest = consumer("agent"), consumer("ingest")
    agent["spec"]["template"]["spec"]["containers"][0]["name"] = ingest["metadata"]["name"] = "other"
    assert gateway_check([agent], [ingest])[0] == [
        "Deployment/rag-agent container agent: expected exactly one container",
        "Job/ingest container ingest: expected exactly one resource"]


def test_gateway_check_rejects_placeholders_with_attribution(gateway_check):
    assert gateway_check([consumer("agent")], [consumer("ingest")], after_ingest="# __UNRESOLVED_GATEWAY__\n")[0] == [
        "ingest render: unresolved placeholder"]


def test_gateway_check_refuses_a_missing_input(tmp_path, capsys):
    assert _load_script("check_gateway_rendering").main(check_arguments(tmp_path)) == 1
    assert "FAIL: rendering inputs: unavailable" in capsys.readouterr().err


def test_gateway_check_names_a_stalled_decoder_apart_from_malformed_input(gateway_check, monkeypatch):
    def stalled(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output="private-key-sentinel")

    monkeypatch.setattr(subprocess, "run", stalled)
    assert gateway_check([consumer("agent")], [consumer("ingest")])[0] == ["agent render: kubectl decode exceeded its 30 s bound"]


def test_gateway_check_retains_leg_overrides_and_legacy_secret_keys(gateway_check):
    own = "https://reasoning-override/v1"
    files = ([consumer("agent", LLM_BASE_URL={"value": own}, EMBED_API_KEY=reference(key="embed-api-key"),
                       LLM_API_KEY=reference(key="llm-api-key"), RERANK_API_KEY=reference(key="rerank-api-key"),
                       UNRELATED={"value": "private-sentinel"}),
              {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "unrelated"}, "stringData": {"api-key": "private-data"}}],
             [consumer("ingest", EMBED_API_KEY=reference(key="embed-api-key"),
                       CONTEXT_LLM_API_KEY=reference(key="context-llm-api-key"))])
    source = {"LLM_BASE_URL": own, "GATEWAY_API_KEY_SECRET_KEY": ""}
    assert gateway_check(*files, "--llm-url", own, "--secret-key", "", **source)[0] == []
    assert "operator configuration LLM_BASE_URL: selected value differs from expected mode" in gateway_check(*files, **source)[0]


def test_workflow_has_no_duplicate_mapping_keys():
    # safe_load silently keeps the last duplicate; GitHub rejects the entire
    # workflow before creating any job/check. Inspect the YAML nodes instead.
    def visit(node):
        if isinstance(node, yaml.MappingNode):
            keys = [key.value for key, _ in node.value]
            assert len(keys) == len(set(keys)), f'duplicate keys at line {node.start_mark.line + 1}'
            for _, value in node.value:
                visit(value)
        elif isinstance(node, yaml.SequenceNode):
            for value in node.value:
                visit(value)
    visit(yaml.compose((ROOT / '.github/workflows/e2e.yml').read_text(), Loader=yaml.CSafeLoader))


FAULT_KUBECTL = r'''#!/bin/sh
# The cluster in two files: every call, and what the model stand-in was last told. In shell, for one lane starts it 30 times.
cd "$FAKE_STATE" && echo "$*" >> calls
all="$* " failing= expected=
read -r fault < fault
case "$all" in
*" set env "*) echo "${all#*vllm-mock }" > fault; exit 0 ;;
*" rollout "*) exit 0 ;;
*deploy/test-gateway*)
    [ "$PROBE_MODE" = state-not-ready ] || { echo 'MOCK STATE READY'; exit 0; }
    echo 'state did not converge'; exit 1 ;;
esac
case "$fault $all" in *upstream*|*malformed*|*truncated*|*dimension*|*5000*|*" env "*) failing=yes ;; esac
case "$all" in *" --expect-failure "*) expected=yes ;; esac
case "$all" in
*" - "*)
    [ "$failing" = "$expected" ] || { echo 'APPLICATION CONTRACT FAILED'; exit 1; }
    echo 'APPLICATION CONTRACT PASSED'; exit 0 ;;
esac
case "$failing $PROBE_MODE" in
'yes expected-failure'|'yes state-not-ready') echo 'GATEWAY PROBE FAILED'; exit 1 ;;
'yes unrelated-failure') echo 'pod disappeared'; exit 1 ;;
esac
echo 'GATEWAY PROBE PASSED'
'''


@pytest.mark.parametrize('fault_case,bad_probe', [
    *[(case, 'expected-failure') for case in (
        'all', 'chat-upstream', 'chat-malformed', 'chat-truncated',
        'embed-upstream', 'embed-malformed', 'embed-dimension', 'auth')],
    ('all', 'false-success'), ('all', 'unrelated-failure'), ('all', 'state-not-ready'),
    ('auth', 'false-success'),
])
def test_fault_lane_requires_contract_failure_and_recovery(tmp_path, bad_probe, fault_case):
    log = tmp_path / 'calls'
    write_stub(tmp_path / 'kubectl', FAULT_KUBECTL)
    (tmp_path / 'fault').touch()
    result = subprocess.run(['sh', str(ROOT / 'scripts/ci/gateway_faults.sh'), 'test', fault_case],
        env={**os.environ, 'PATH': str(tmp_path)+':'+os.environ['PATH'], 'FAKE_STATE': str(tmp_path), 'PROBE_MODE': bad_probe},
        capture_output=True, text=True, check=False)
    assert (result.returncode == 0) == (bad_probe == 'expected-failure'), result.stderr
    lines = log.read_text().splitlines()
    assert any('MOCK_CHAT_FAULT=healthy MOCK_EMBED_FAULT=healthy MOCK_TTFT_MS=0' in line for line in lines)
    if not result.returncode:
        mutations = [line for line in lines if 'set env deploy/vllm-mock' in line
                     and 'MOCK_CHAT_FAULT=healthy MOCK_EMBED_FAULT=healthy MOCK_TTFT_MS=0' not in line]
        expected = {
            'chat-upstream': 'MOCK_CHAT_FAULT=upstream MOCK_EMBED_FAULT=healthy MOCK_TTFT_MS=0',
            'chat-malformed': 'MOCK_CHAT_FAULT=malformed MOCK_EMBED_FAULT=healthy MOCK_TTFT_MS=0',
            'chat-truncated': 'MOCK_CHAT_FAULT=truncated MOCK_EMBED_FAULT=healthy MOCK_TTFT_MS=0',
            'embed-upstream': 'MOCK_CHAT_FAULT=healthy MOCK_EMBED_FAULT=upstream MOCK_TTFT_MS=0',
            'embed-malformed': 'MOCK_CHAT_FAULT=healthy MOCK_EMBED_FAULT=malformed MOCK_TTFT_MS=0',
            'embed-dimension': 'MOCK_CHAT_FAULT=healthy MOCK_EMBED_FAULT=dimension MOCK_TTFT_MS=0',
            'auth': 'MOCK_CHAT_FAULT=healthy MOCK_EMBED_FAULT=healthy MOCK_TTFT_MS=5000',
        }
        required = list(expected.values()) if fault_case == 'all' else [expected[fault_case]]
        assert [line.split('deploy/vllm-mock ', 1)[1] for line in mutations] == required
        credentials = [line for line in lines if 'exec deploy/rag-agent' in line and ' env ' in line]
        assert len(credentials) == (4 if fault_case in ('all', 'auth') else 0)
        assert 'GATEWAY PROBE PASSED' in result.stdout
        assert 'APPLICATION CONTRACT PASSED' in result.stdout
        assert lines[-1] == '-n test exec -i deploy/rag-agent -- python3 -'
        if fault_case == 'all':
            assert sum('exec deploy/rag-agent' in line for line in lines) >= 17


def test_fault_lane_refuses_a_case_it_does_not_know(tmp_path):
    write_stub(tmp_path / 'kubectl', FAULT_KUBECTL)
    (tmp_path / 'fault').touch()
    result = subprocess.run(['sh', str(ROOT / 'scripts/ci/gateway_faults.sh'), 'test', 'chat-truncate'],
        env={'PATH': system_path(tmp_path), 'FAKE_STATE': str(tmp_path)}, capture_output=True, text=True, check=False)
    assert result.returncode == 2, result.stdout


def test_parallel_build_join_preserves_failure_and_sha_bound_inputs(tmp_path):
    jobs = workflow_file()['jobs']
    assert jobs['build-inputs']['needs'] == 'select'
    assert jobs['build-inputs']['strategy']['matrix'] == {'artifact': ['wheelhouse', 'bm25-weights']}
    assert jobs['images']['needs'] == ['select', 'build-inputs']
    assert jobs['images']['strategy']['matrix'] == {'role': ['ingest', 'agent']}
    for name in ('build-inputs', 'images'):
        assert jobs[name]['strategy']['fail-fast'] is False
        assert 'max-parallel' not in jobs[name]['strategy']
    steps = jobs['images']['steps']
    downloads = [step['with']['name'] for step in steps if 'download-artifact@' in step.get('uses', '')]
    assert downloads == [f'build-{artifact}-${{{{ github.sha }}}}'
                         for artifact in ('wheelhouse', 'bm25-weights')]
    upload = next(step['with'] for step in jobs['build-inputs']['steps'] if 'upload-artifact@' in step.get('uses', ''))
    assert upload['name'] == 'build-${{ matrix.artifact }}-${{ github.sha }}'
    assert upload['overwrite'] is True
    assert upload['include-hidden-files'] is True
    assert all('run-id' not in step['with'] and 'repository' not in step['with']
               for step in steps if 'download-artifact@' in step.get('uses', ''))
    build = jobs['build']
    assert build['needs'] == ['select', 'build-inputs', 'images']
    assert build['if'].startswith('always() &&')
    guard = build['steps'][0]
    for field in ('SELECT_RESULT', 'INPUTS_RESULT', 'IMAGES_RESULT'):
        for result in ('success', 'failure', 'cancelled', 'skipped', ''):
            env = {key: 'success' for key in ('SELECT_RESULT', 'INPUTS_RESULT', 'IMAGES_RESULT')}
            env[field] = result
            process = subprocess.run(['sh', '-eu', '-c', guard['run']], env=env, check=False)
            assert (process.returncode == 0) == (result == 'success')
    push = next(step for step in steps if step.get('name') == 'Push to GHCR')
    assert "github.event_name == 'workflow_dispatch'" in push['if']
    assert "github.event_name == 'push' && github.ref == 'refs/heads/main'" in push['if']
    assert 'pull_request' not in push['if']
    refs = next(step['run'] for step in build['steps'] if step.get('id') == 'refs')
    output = tmp_path / 'outputs'
    subprocess.run(['sh', '-eu', '-c', refs],
                   env={'GITHUB_OUTPUT': str(output), 'GITHUB_REPOSITORY_OWNER': 'MixedOwner',
                        'GITHUB_SHA': 'a' * 40}, check=True)
    assert output.read_text().splitlines() == [
        'sha=' + 'a' * 40, 'ingest=ghcr.io/mixedowner/rosetta-ingest:' + 'a' * 40,
        'agent=ghcr.io/mixedowner/rosetta-agent:' + 'a' * 40]


def test_installer_artifact_corruption_stops_before_installation(tmp_path):
    workflow = workflow_file()
    installers = [step['run'] for job in workflow['jobs'].values() for step in job['steps']
                  if step.get('name', '').startswith(('Install checksum-pinned', 'Install pinned kubectl', 'Install pinned kind'))]
    assert installers
    # Exercise the actual shell gates with corrupt downloaded bytes. The curl
    # function avoids the network; sudo records any unsafe attempt to install.
    harness = r"""curl() {
        while [ "$#" -gt 0 ]; do
            if [ "$1" = -o ]; then shift; printf corrupt > "$1"; return 0; fi
            shift
        done
        return 1
    }
    sudo() { touch "$RUNNER_TEMP/install-attempt"; return 0; }
    """
    for index, installer in enumerate(installers):
        directory = tmp_path / str(index)
        directory.mkdir()
        result = subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', harness + installer],
            env={**os.environ, 'RUNNER_TEMP': str(directory)}, capture_output=True, text=True, check=False)
        assert result.returncode != 0
        assert 'FAILED' in result.stdout + result.stderr
        assert not (directory / 'install-attempt').exists()




# --- rerank stand-in: the REAL HttpReranker and probe_reranker over loopback HTTP, so a
# stand-in wire shape the product client cannot read fails here, before a Kind run.

def _start_rerank_mock(tag, fault="healthy"):

    saved = os.environ.get("MOCK_RERANK_FAULT")
    os.environ["MOCK_RERANK_FAULT"] = fault
    try:
        spec = importlib.util.spec_from_file_location(f"mock_vllm_rerank_{tag}", ROOT / "scripts/mock_vllm.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        if saved is None:
            os.environ.pop("MOCK_RERANK_FAULT", None)
        else:
            os.environ["MOCK_RERANK_FAULT"] = saved
    server = ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.fixture
def rerank_mock():
    started = []

    def start(fault="healthy"):
        server, url = _start_rerank_mock(len(started), fault)
        started.append(server)
        return url

    yield start
    for server in started:
        server.shutdown()
        server.server_close()


def _mock_stats(url):

    return httpx2.get(url + "/stats", timeout=5).json()


def _rerank_settings(url, order):

    return Settings(rerank_base_url=url + "/v1", rerank_model="mock-rerank",
                    rerank_endpoint_order=order, rerank_batch_size=32, _env_file=None)


@pytest.mark.parametrize("order", ["score_first", "rerank_first"])
def test_rerank_stand_in_reverses_candidates_on_either_leg_and_counts_one_call(rerank_mock, order):


    url = rerank_mock()
    reranker = HttpReranker(_rerank_settings(url, order), client=httpx2.Client())
    scores = reranker.score("how do operators reissue a rejected command", ["a", "b", "c", "d"])
    # The stand-in's only opinion: later candidates score higher, so reranking
    # exactly reverses the order it was handed. It says nothing about relevance.
    assert scores == sorted(scores) and len(set(scores)) == 4
    used, unused = ("score", "rerank") if order == "score_first" else ("rerank", "score")
    stats = _mock_stats(url)
    assert stats[used] == {"search": 1, "probe": 0}
    assert stats[unused] == {"search": 0, "probe": 0}


def test_rerank_stand_in_separates_the_readiness_probe_from_search_calls(rerank_mock):


    url = rerank_mock()
    reranker = HttpReranker(_rerank_settings(url, "score_first"), client=httpx2.Client())
    assert probe_reranker(reranker) is None
    assert _mock_stats(url)["score"] == {"search": 0, "probe": 1}
    reranker.score("probe", ["probe", "other"])  # a real batch that merely starts like the probe
    assert _mock_stats(url)["score"] == {"search": 1, "probe": 1}


def test_rerank_stand_in_score_route_unavailable_is_served_by_the_other_leg(rerank_mock):


    healthy, faulted = rerank_mock(), rerank_mock("score_unavailable")
    texts = ["a", "b", "c"]
    expected = HttpReranker(_rerank_settings(healthy, "rerank_first"), client=httpx2.Client()).score("q", texts)
    got = HttpReranker(_rerank_settings(faulted, "score_first"), client=httpx2.Client()).score("q", texts)
    assert got == expected
    stats = _mock_stats(faulted)
    assert stats["score"] == {"search": 1, "probe": 0} and stats["rerank"] == {"search": 1, "probe": 0}
    assert _mock_stats(faulted).get("rerank_fault") == "score_unavailable"


def test_rerank_stand_in_unavailable_exhausts_both_legs_without_echoing_the_request(rerank_mock):


    url = rerank_mock("unavailable")
    reranker = HttpReranker(_rerank_settings(url, "score_first"), client=httpx2.Client())
    with pytest.raises(httpx2.HTTPStatusError) as exc:
        reranker.score("secret-looking-query", ["passage-body"])
    assert exc.value.response.status_code == 503
    assert "secret-looking-query" not in exc.value.response.text
    assert "passage-body" not in exc.value.response.text
    stats = _mock_stats(url)
    assert stats["score"]["search"] == 1 and stats["rerank"]["search"] == 1



# --- rerank rehearsal scripts, against scripted stand-ins: a script bug fails before a Kind run.

def _load_script(name):

    spec = importlib.util.spec_from_file_location("rerank_" + name, ROOT / "scripts/ci" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _observation(order_ids, scores, *, rerank=True, kind="nl"):
    return {"query": "q", "scope": {"product": "z/OS", "version": "V9R9"}, "query_kind": kind,
            "hits": [{"chunk_id": cid, "score": fused, "rerank_score": (rr if rerank else None),
                      "doc_id": "d", "page_label": "1"}
                     for cid, (fused, rr) in zip(order_ids, scores, strict=True)]}


# Fusion order c1 > c2 > c3 > c4; the stand-in scores position i of n as (i+1)/n.
FUSED = [(0.9, 0.25), (0.7, 0.5), (0.5, 0.75), (0.3, 1.0)]


def _off_on():
    off = _observation(["c1", "c2", "c3", "c4"], [(f, None) for f, _ in FUSED], rerank=False)
    on = _observation(["c4", "c3", "c2", "c1"], list(reversed(FUSED)))
    return on, off


def test_rerank_compare_accepts_exactly_the_stand_in_reversal():
    checks = _load_script("rerank_checks")
    on, off = _off_on()
    checks.compare(on, off)


@pytest.mark.parametrize("mutate,message", [
    (lambda on, off: off["hits"][0].update(rerank_score=0.5), "rerank off but hits carry"),
    (lambda on, off: on["hits"][0].update(rerank_score=None), "no rerank_score"),
    (lambda on, off: on["hits"].reverse(), "same order"),
    (lambda on, off: on["hits"][0].update(rerank_score=0.99), "positional scores"),
    (lambda on, off: [on["hits"].__delitem__(slice(1, None)), off["hits"].__delitem__(slice(1, None))], "need 2"),
    (lambda on, off: on.update(query_kind="identifier"), "bypasses rerank"),
    (lambda on, off: on["hits"][0].update(chunk_id="x9"), "different candidate sets"),
    (lambda on, off: on.update(scope={"product": "other"}), "not the same scoped query"),
])
def test_rerank_compare_refuses_each_false_proof(mutate, message):

    checks = _load_script("rerank_checks")
    on, off = _off_on()
    mutate(on, off)
    with pytest.raises(checks.CheckFailed) as exc:
        checks.compare(on, off)
    assert re.search(message, str(exc.value))


def test_rerank_compare_refuses_an_unchanged_order_even_with_stand_in_scores():
    checks = _load_script("rerank_checks")
    on, off = _off_on()
    # Scores that do not invert the fusion order (rank-aligned) cannot be explained by the stand-in.
    on["hits"] = [dict(hit, rerank_score=rr) for hit, rr in zip(off["hits"], [0.25, 0.5, 0.75, 1.0], strict=True)]
    with pytest.raises(checks.CheckFailed, match="invert|same order"):
        checks.compare(on, off)


def test_rerank_delta_and_same_order_checks(tmp_path):
    checks = _load_script("rerank_checks")
    before = {"score": {"search": 3, "probe": 9}, "rerank": {"search": 0, "probe": 2}}
    after = {"score": {"search": 4, "probe": 12}, "rerank": {"search": 0, "probe": 2}}
    checks.delta(before, after, ["score.search=1", "rerank.search=0"])
    with pytest.raises(checks.CheckFailed, match="expected 0 request"):
        checks.delta(before, after, ["score.search=0"])
    on, _ = _off_on()
    checks.same_order(on, json.loads(json.dumps(on)))
    other = json.loads(json.dumps(on))
    other["hits"][0]["rerank_score"] = 0.123
    with pytest.raises(checks.CheckFailed, match="fallback leg"):
        checks.same_order(on, other)
    # The CLI prints a fixed verdict and exits non-zero, never a traceback or contents.
    path = tmp_path / "o.json"
    path.write_text(json.dumps({"unexpected": 1}))
    assert checks.main(["compare", str(path), str(path)]) == 1


class _RerankStack:
    """Scripted application + gateway for rerank_contracts.py. `down` turns the
    rerank routes off the way the unavailable stand-in does."""

    KEY, LLM, EMBED = "sk-rerank-leg", "sk-llm-leg", "sk-embed-leg"

    def __init__(self):

        self.down = False
        self.accept_wrong_key = False
        self.leak = False
        self.absent = False
        self.unreachable = False
        self.echo = ""
        self.requests = []
        self._client = httpx2.Client
        self.transport = httpx2.MockTransport(self.handle)

    def handle(self, request):

        self.requests.append((request.method, str(request.url)))
        path = request.url.path
        auth = request.headers.get("authorization", "")
        if request.url.host == "test-gateway":
            if self.unreachable:
                raise httpx2.ConnectError("no connection for " + auth)
            if auth == "Bearer " + self.KEY or (self.accept_wrong_key and auth == "Bearer sk-wrong"):
                key = {"/v1/score": "data", "/v1/rerank": "results"}[path]
                return httpx2.Response(200, json={key: [{"index": 0}, {"index": 1}]})
            body = {"error": "denied " + (self.KEY if self.leak else "")}
            return httpx2.Response(404 if self.absent else 403 if auth == "Bearer " + self.LLM else 401, json=body)
        echo = {"detail": "mock injected failure"} if path == self.echo else {}
        if path == "/healthz":
            if self.down:
                return httpx2.Response(200, json={"status": "ok", "rerank": False, **echo})
            return httpx2.Response(200, json={"status": "ok", "rerank": True})
        if path == "/v1/search":
            payload = json.loads(request.content)
            scored = not payload["query"].isupper() and not self.down and "IEA500I" not in payload["query"]
            hits = [{"chunk_id": f"c{i}", "score": 1 - i / 10, "rerank_score": (i + 1) / 3 if scored else None,
                     "doc_id": "d", "page_label": str(i), "product": "z/OS", "version": "V9R9"} for i in range(3)]
            mark = {"rerank_failed": True} if self.down and payload["query"].islower() else {}
            return httpx2.Response(200, json={"query_kind": "nl", "hits": hits, **mark, **echo})
        return httpx2.Response(404)

    def install(self, monkeypatch, module):

        monkeypatch.setattr(httpx2, "Client",
                            lambda **kw: self._client(transport=self.transport, **kw))
        monkeypatch.setattr(module.time, "sleep", lambda _s: None)
        for name, value in (("RERANK_BASE_URL", "https://test-gateway:4000/v1"), ("RERANK_MODEL", "mock-rerank"),
                            ("RERANK_API_KEY", self.KEY), ("LLM_API_KEY", self.LLM), ("EMBED_API_KEY", self.EMBED)):
            monkeypatch.setenv(name, value)


def test_rerank_contracts_gateway_auth_passes_and_prints_no_key(monkeypatch, capsys):
    module = _load_script("rerank_contracts")
    stack = _RerankStack()
    stack.install(monkeypatch, module)
    assert module.main(["gateway-auth"]) == 0
    out = capsys.readouterr().out
    assert out.count("PASS:") == 8
    for secret in (stack.KEY, stack.LLM, stack.EMBED):
        assert secret not in out


@pytest.mark.parametrize("fault,label", [
    ("accept_wrong_key", "wrong key refused"), ("leak", "echoes a key"),
    ("absent", "wrong key refused"),  # no such route is no refusal of a key
    ("unreachable", "ConnectError"),  # by its name: its text has the key
])
def test_rerank_contracts_gateway_auth_fails_on_each_gateway_fault(monkeypatch, capsys, fault, label):
    module = _load_script("rerank_contracts")
    stack = _RerankStack()
    setattr(stack, fault, True)
    stack.install(monkeypatch, module)
    assert module.main(["gateway-auth"]) == 1
    out = capsys.readouterr().out
    assert "RERANK CONTRACT FAILED: gateway-auth" in out and label in out and stack.KEY not in out


@pytest.mark.parametrize("env", [
    {"RERANK_API_KEY": "sk-unused-rerank-disabled"}, {"RERANK_API_KEY": _RerankStack.LLM},
])
def test_rerank_contracts_refuses_a_placeholder_or_shared_rerank_key(monkeypatch, capsys, env):
    module = _load_script("rerank_contracts")
    stack = _RerankStack()
    stack.install(monkeypatch, module)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert module.main(["gateway-auth"]) == 1
    assert "rerank key wiring" in capsys.readouterr().out


def test_rerank_contracts_degraded_asserts_the_mark_bypass_and_ready(monkeypatch, capsys):
    module = _load_script("rerank_contracts")
    stack = _RerankStack()
    stack.install(monkeypatch, module)
    stack.down = True
    assert module.main(["degraded", "--scope-json", '{"product": "z/OS", "version": "V9R9"}']) == 0
    assert capsys.readouterr().out.count("PASS:") == 3
    # A stack that does not say so is not the degraded contract.
    stack.down = False
    assert module.main(["degraded", "--scope-json", "{}"]) == 1


@pytest.mark.parametrize("path", ["/v1/search", "/healthz"])
def test_rerank_contracts_degraded_refuses_an_answer_with_the_upstreams_text(monkeypatch, capsys, path):
    module = _load_script("rerank_contracts")
    stack = _RerankStack()
    stack.install(monkeypatch, module)
    stack.down, stack.echo = True, path
    assert module.main(["degraded", "--scope-json", "{}"]) == 1
    assert "echoes upstream text" in capsys.readouterr().out


def test_rerank_contracts_search_observation_carries_scores_not_text(monkeypatch, capsys):
    module = _load_script("rerank_contracts")
    stack = _RerankStack()
    stack.install(monkeypatch, module)
    assert module.main(["discover-scope"]) == 0
    scope = capsys.readouterr().out
    assert json.loads(scope) == {"product": "z/OS", "version": "V9R9"}
    assert module.main(["search", "--scope-json", scope]) == 0
    observed = json.loads(capsys.readouterr().out)
    assert observed["query_kind"] == "nl" and observed["scope"] == json.loads(scope)
    assert {key for hit in observed["hits"] for key in hit} == {
        "chunk_id", "score", "rerank_score", "doc_id", "page_label"}
    # The rehearsal query must stay lowercase natural language: an identifier-shaped
    # query would be bypassed by rerank and prove nothing.
    assert query_kind(parse_query(module.QUERY)) == "nl"
    assert query_kind(parse_query(module.IDENTIFIER_QUERY)) == "identifier"



def test_rerank_lane_is_the_only_lane_that_enables_rerank(tmp_path):
    """The operator airgap.env step is the only source of a lane's RERANK_* values."""
    workflow = workflow_file()
    job = workflow["jobs"]["kind-live-rehearsal"]
    lanes = job["strategy"]["matrix"]["lane"]
    assert "rerank" in lanes and not any(lane.startswith("gateway-") for lane in lanes if lane == "rerank")
    step = next(s for s in job["steps"] if s.get("name", "").startswith("Operator airgap.env"))
    for lane in lanes:
        root = tmp_path / lane
        (root / "gapbox/qdrant-pdf-rag").mkdir(parents=True)
        (root / "gapbox/qdrant-pdf-rag/airgap.env").write_text(
            (ROOT / "airgap.env.example").read_text())
        script = step["run"].replace("${{ matrix.lane }}", lane)
        script = script.replace("${{ env.SHA }}", "a" * 40)
        result = subprocess.run(["bash", "-e", "-c", textwrap.dedent(script)], cwd=root, capture_output=True,
                                text=True, check=False,
                                env={**os.environ, "SHA": "a" * 40, "IMAGE_SHA": "a" * 40,
                                     "GITHUB_ENV": str(root / "github_env")})
        assert result.returncode == 0, (lane, result.stderr)
        values = {}
        for line in (root / "gapbox/qdrant-pdf-rag/airgap.env").read_text().splitlines():
            name, sep, value = line.partition("=")
            if sep and not name.startswith("#"):
                values[name] = value  # last assignment wins, as when the file is sourced
        if lane == "rerank":
            assert values["RERANK_ENABLED"] == "true"
            assert values["RERANK_BASE_URL"] == "https://test-gateway:4000/v1"
            assert values["RERANK_MODEL"] == "mock-rerank"
            assert values["GATEWAY_API_KEY_SECRET"] == "test-gateway-keys"
            assert "GATEWAY_API_KEY_SECRET_KEY" not in values  # per-leg keys: rerank-api-key is used
        else:
            assert values["RERANK_ENABLED"] == "false", lane
            assert "RERANK_BASE_URL" not in values and "RERANK_MODEL" not in values, lane


def test_rerank_rehearsal_step_runs_only_in_its_lane_behind_the_egress_gate():
    job = workflow_file()["jobs"]["kind-live-rehearsal"]
    steps = [s for s in job["steps"] if "rerank_rehearsal.sh" in s.get("run", "")]
    assert len(steps) == 1
    assert steps[0]["if"] == "matrix.lane == 'rerank'"
    assert steps[0]["shell"] == "sh rehearsal-infra/scripts/ci/egress_gate.sh run bash -e {0}"
    names = [s.get("name") for s in job["steps"]]
    assert names.index(steps[0]["name"]) > names.index("Close the network boundary (block public egress, prove it)")


def test_gap_rehearsal_is_one_non_gating_lane_whose_steps_no_other_lane_runs():
    workflow = workflow_file()
    job = workflow["jobs"]["kind-live-rehearsal"]
    assert job["strategy"]["matrix"]["lane"].count("gap-rehearsal") == 1
    # Only that lane may fail without failing the workflow, until a green run is recorded.
    assert job["continue-on-error"] == "${{ matrix.lane == 'gap-rehearsal' }}"

    def of_lane(step):
        text = json.dumps(step)
        return any(mark in text for mark in ("gap_rehearsal.sh", "gap-rehearsal", "gap-factory-inputs", "gap-python"))

    steps = [s for s in job["steps"] if of_lane(s)]
    assert [s.get("if") for s in steps] == ["matrix.lane == 'gap-rehearsal'"] * 7 + [
        "always() && matrix.lane == 'gap-rehearsal'"]
    python, wheelhouse, bm25, base_images, prepare, rehearse, differential, evidence = steps
    names = [s.get("name") for s in job["steps"]]
    boundary = names.index("Close the network boundary (block public egress, prove it)")
    pipeline = names.index("airgap-pipeline LIVE (deploy, ingest, smoke; registry pre-loaded)")
    order = [job["steps"].index(s) for s in steps]
    # What the factory build fetches arrives before the boundary; the release steps follow the
    # installed release's own pipeline.
    assert order == sorted(order) and order[3] < boundary < pipeline < order[4]
    assert base_images["run"].count("docker pull") == 1 and "images/Containerfile.$role" in base_images["run"]
    for role in ("agent", "ingest"):
        froms = [line.split()[1] for line in (ROOT / f"images/Containerfile.{role}").read_text().splitlines()
                 if line.startswith("FROM ")]
        assert len(froms) == 1 and "@sha256:" in froms[0], role

    # The release steps run behind the boundary; the factory build is no operator step and
    # reaches the docker daemon, which the gate cannot see, so it is not passed off as gated.
    gate = "sh rehearsal-infra/scripts/ci/egress_gate.sh run bash -e {0}"
    assert (prepare["shell"], rehearse["shell"]) == (gate, gate) and "shell" not in differential
    lane = "sh gapbox/qdrant-pdf-rag/scripts/ci/gap_rehearsal.sh"
    state = '"$RUNNER_TEMP/gap-rehearsal"'
    assert " ".join(prepare["run"].replace("\\\n", " ").split()).endswith(
        f'{lane} prepare gapbox/qdrant-pdf-rag "gapbox/qdrant-pdf-rag-${{SHA}}.tar" {state}')
    assert " ".join(rehearse["run"].replace("\\\n", " ").split()).endswith(
        f'{lane} rehearse gapbox/qdrant-pdf-rag {state} "${{NS}}-gap"')
    assert " ".join(differential["run"].replace("\\\n", " ").split()).endswith(
        f'{lane} differential {state} gap-factory-inputs "$GAP_PYTHON"')
    # No step declares the rehearsal for the script: the script declares it after its control.
    for step in steps:
        assert "GAP_REHEARSAL_" not in json.dumps(step) and "GAP_PROMOTE_IDENTITY" not in json.dumps(step)

    # The build inputs are the images job's, and its interpreter stays off the other steps' PATH.
    images = workflow["jobs"]["images"]["steps"]
    factory_python = next(s for s in images if "setup-python" in s.get("uses", ""))
    assert (python["uses"], python["with"]["python-version"]) == (
        factory_python["uses"], factory_python["with"]["python-version"])
    assert python["with"]["update-environment"] is False and python["id"] == "gap-python"
    assert differential["env"] == {"GAP_PYTHON": "${{ steps.gap-python.outputs.python-path }}"}
    for step, kind in ((wheelhouse, "wheelhouse"), (bm25, "bm25-weights")):
        source = next(s for s in images if s.get("with", {}).get("path") == f"bundles/{kind}")
        assert (step["uses"], step["with"]["name"]) == (source["uses"], source["with"]["name"])
        assert step["with"]["path"] == f"gap-factory-inputs/{kind}"

    # Only the evidence directory is retained: the key and the Secret copies are elsewhere.
    assert evidence["run"].split("\n")[1].strip() == (
        'cp -r "$RUNNER_TEMP/gap-rehearsal/evidence/." diagnostics/gap-rehearsal/ 2>/dev/null || true')


def test_test_gateway_serves_the_rerank_stand_in_on_both_wire_legs():
    documents = list(yaml.safe_load_all((ROOT / "scripts/ci/test-gateway.yaml").read_text()))
    config = yaml.safe_load(next(d for d in documents if d["kind"] == "ConfigMap")["data"]["config.yaml"])
    model = next(m for m in config["model_list"] if m["model_name"] == "mock-rerank")
    assert model["litellm_params"]["model"] == "hosted_vllm/mock-rerank"
    assert model["litellm_params"]["api_base"] == "http://vllm-mock:8000/v1"
    routes = {p["path"]: p for p in config["general_settings"]["pass_through_endpoints"]}
    assert routes["/v1/score"]["target"] == "http://vllm-mock:8000/v1/score"
    assert routes["/v1/score"]["methods"] == ["POST"]
    # The pass-through guard reapplies the key's model scope to this route too.
    assert "scoped_passthrough.guard" in config["litellm_settings"]["callbacks"]


def _minting(monkeypatch, codes):
    """mint_gateway_keys beside a gateway that answers these keys with these errors; gives the scopes of the keys it made."""
    mint = _load_script("mint_gateway_keys")
    generated = []

    def call(path, key, payload=None, *, timeout=30):
        if key in codes:
            raise urllib.error.HTTPError(path, codes[key], "denied", None, None)
        if path == "/key/generate":
            generated.append(payload["models"])
            return {"key": f"sk-minted-{len(generated)}"}
        return {}

    monkeypatch.setenv("GATEWAY_MASTER_KEY", "sk-master")
    monkeypatch.setattr(mint, "call", call)
    monkeypatch.setattr(mint, "wait_for_service", lambda _master: None)
    return mint, generated


@pytest.mark.parametrize("codes", [{"sk-wrong": 401}, {"": 401}, {"": 401, "sk-wrong": 500}],
                         ids=["no-key-let-in", "wrong-key-let-in", "wrong-key-breaks-it"])
def test_no_keys_are_minted_at_a_gateway_that_does_not_refuse_a_key(capsys, monkeypatch, codes):
    mint, _ = _minting(monkeypatch, codes)
    with pytest.raises((RuntimeError, urllib.error.HTTPError)):
        mint.main()
    assert capsys.readouterr().out == ""


def test_minted_rerank_key_is_a_real_key_scoped_to_the_rerank_model_alone(capsys, monkeypatch):
    mint, generated = _minting(monkeypatch, {"": 401, "sk-wrong": 401})
    mint.main()
    keys = json.loads(capsys.readouterr().out)
    assert generated.count(["mock-rerank"]) == 1
    rerank = keys["rerank-api-key"]
    assert rerank.startswith("sk-minted-") and "unused" not in rerank
    assert rerank not in {v for name, v in keys.items() if name != "rerank-api-key"}
    # The shared key keeps its two-model scope: the rerank rehearsal is per-leg.
    assert ["mock-reasoning", "mock-embed"] in generated


FAKE_RERANK_KUBECTL = r'''#!/bin/sh
# The cluster in files: every call, what the stand-in was told and has counted, and the two answers of a search.
cd "$FAKE_STATE" && echo "$*" >> calls
all="$*" fault=healthy rerank=on score=0 reranks=0
[ ! -f state ] || . ./state
mode=${all#* - }; mode=${mode%% *}
case "$all" in
*MOCK_RERANK_FAULT=*) fault=${all##*=} ;;
*RERANK_ENABLED=false) rerank=off ;;
*deploy/test-gateway*" - stats")
    echo "{\"score\": {\"search\": $score, \"probe\": 7}, \"rerank\": {\"search\": $reranks, \"probe\": 0}}" ;;
*deploy/rag-agent*" - "*)
    [ "$mode" != "$FAIL_MODE" ] || { echo "RERANK CONTRACT FAILED: $mode"; exit 1; }
    case "$mode" in
    gateway-auth) score=$((score + 1 + ${REFUSED_CALLS:-0})) reranks=$((reranks + 1)) ;;
    discover-scope) echo '{"product": "z/OS", "version": "V9R9"}' ;;
    search)
        [ "$rerank$OFF_CALLS" = off ] || score=$((score + 1))
        case "$rerank $fault" in 'on healthy'|off*) ;; *) reranks=$((reranks + 1)) ;; esac
        cat "$rerank.json" ;;
    esac ;;
esac
echo "fault=$fault rerank=$rerank score=$score reranks=$reranks" > state
'''


def run_rerank_rehearsal(tmp_path, *, fail_mode="", off_calls="", refused_calls=""):
    write_stub(tmp_path / "kubectl", FAKE_RERANK_KUBECTL)
    for name, observed in zip(("on", "off"), _off_on(), strict=True):
        (tmp_path / f"{name}.json").write_text(json.dumps(observed))
    result = subprocess.run(["sh", str(ROOT / "scripts/ci/rerank_rehearsal.sh"), "ns"],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "FAKE_STATE": str(tmp_path),
             "FAIL_MODE": fail_mode, "OFF_CALLS": off_calls, "REFUSED_CALLS": refused_calls},
        capture_output=True, text=True, check=False)
    calls = (tmp_path / "calls").read_text().splitlines()
    return result, calls


def test_rerank_rehearsal_sequence_checks_every_claim_and_restores_the_stand_in(tmp_path):
    result, calls = run_rerank_rehearsal(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RERANK REHEARSAL PASSED" in result.stdout
    faults = [c.rsplit("MOCK_RERANK_FAULT=", 1)[1] for c in calls if "MOCK_RERANK_FAULT=" in c]
    assert faults == ["score_unavailable", "unavailable", "healthy", "healthy"]
    agent_modes = [c.split(" - ", 1)[1].split()[0] for c in calls if "exec -i deploy/rag-agent" in c]
    assert agent_modes == ["ready", "gateway-auth", "discover-scope", "search", "search", "degraded",
                           "recovered", "off", "search"]
    # Rerank is switched off only after every rerank-on observation was taken.
    off = next(i for i, c in enumerate(calls) if "RERANK_ENABLED=false" in c)
    assert next(c for c in calls[off:] if "exec -i deploy/rag-agent" in c).endswith("- off")
    assert not any("sk-" in c for c in calls)


@pytest.mark.parametrize("fail_mode", ["gateway-auth", "degraded", "recovered", "off"])
def test_rerank_rehearsal_fails_on_a_failed_contract_and_still_restores_the_stand_in(tmp_path, fail_mode):
    result, calls = run_rerank_rehearsal(tmp_path, fail_mode=fail_mode)
    assert result.returncode != 0 and "RERANK REHEARSAL PASSED" not in result.stdout
    assert [c for c in calls if "MOCK_RERANK_FAULT=" in c][-1].endswith("MOCK_RERANK_FAULT=healthy")


def test_rerank_rehearsal_fails_when_rerank_off_would_still_call_the_stand_in(tmp_path):
    result, _ = run_rerank_rehearsal(tmp_path, off_calls="yes")
    assert result.returncode != 0
    assert "RERANK CHECK FAILED: delta: score.search: expected 0 request(s), stand-in saw 1" in result.stdout


def test_rerank_rehearsal_fails_when_a_refused_request_reached_the_stand_in(tmp_path):
    result, _ = run_rerank_rehearsal(tmp_path, refused_calls="1")
    assert result.returncode != 0
    assert "RERANK CHECK FAILED: delta: score.search: expected 1 request(s), stand-in saw 2" in result.stdout
