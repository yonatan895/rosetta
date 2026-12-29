"""scripts/airgap/pipeline.sh orchestrator tests against hermetic stubs.

Stage order and refusals, the Task entry point, the documented release-gate
recipe, and gap release stage declarations.
"""

import base64
import json
import os
import re
import shutil
import subprocess
import sys

import pytest
import yaml
from scripts.airgap.operator_keys import OPERATOR_KEYS_BY_NAME

from tests.helpers_airgap import (
    D53595E_SHAPED_ENV,
    REPO,
    RETIRED_ENV_KEYS,
    FakeQdrant,
    connected_checkout,
    copy_chart,
    copy_gap_tools,
    gap_release_key,
    install_rendering_helm,
    installed_workspace,
    make_bin_tree,
    record_gap_promotion,
    release_identity,
    rendered_container,
    rendered_env,
    retired_keys_listed,
    set_openwebui_pin,
    system_path,
    write_client_stub,
    write_signed_manifest,
    write_stub,
)

IMAGE_SHA = "e" * 40
SITE = {"IMAGE_SHA": IMAGE_SHA, "INTERNAL_REGISTRY": "reg.internal:5000", "STORAGE_CLASS": "standard",
        "EMBED_MODEL": "embed-v1", "DENSE_DIM": "768", "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1"}
# The direct peer endpoints a replicated (6/3/2 preset) run needs: validation refuses it without.
PEERS = {"QDRANT_PEER_URLS": ",".join(f"http://qdrant-{n}.qdrant-headless:6333" for n in range(3))}
OPENWEBUI = {
    "OPENWEBUI_ENABLED": "true", "OPENWEBUI_SECRET": "owui-secrets", "OPENWEBUI_HOST": "docs.apps.example.internal",
    "OPENWEBUI_OIDC_PROVIDER_URL": "https://idp.example.internal/.well-known/openid-configuration",
    "OPENWEBUI_OIDC_CLIENT_ID": "docs-frontend", "OPENWEBUI_OIDC_ALLOWED_ROLES": "staff",
    "OPENWEBUI_OIDC_ADMIN_ROLES": "docs-admins", "OPENWEBUI_IDP_EGRESS_CIDRS": "10.20.0.0/24",
}
COMPLETE = "PIPELINE DRY-RUN COMPLETE: rendering passed; live acceptance NOT RUN"
PROBE = "probe -n mainframe-rag exec deploy/rag-agent -- python3 /app/scripts/probe_gateway.py --max-tokens "

STAGES = ("validate", "load", "deploy", "ingest", "smoke")

STUB_PIPE_TOOL = "#!/bin/sh\nexit 0\n"


@pytest.fixture
def pipe_tree(tmp_path):
    make_bin_tree(
        tmp_path,
        ["common.sh", "validate.sh", "load.sh", "deploy.sh", "ingest.sh", "smoke.sh", "pipeline.sh", "map_values.py"],
    )
    copy_chart(tmp_path)
    shutil.copy(REPO / "charts" / "qdrant-openshift.values.yaml", tmp_path / "charts")
    write_stub(tmp_path / "bin" / "skopeo", STUB_PIPE_TOOL)
    for name in ("kubectl", "oc"):
        write_client_stub(tmp_path / "bin" / name, STUB_PIPE_TOOL)
    install_rendering_helm(tmp_path)
    return tmp_path


def _run_pipeline(pipe_tree, *args, extra_env=None, script="pipeline.sh"):
    # An empty regular file (not /dev/null) keeps the env-only shape and ignores ./airgap.env.
    empty_env = pipe_tree / "empty.env"
    empty_env.write_text("")
    env = {
        **SITE,
        "PATH": system_path(pipe_tree / "bin"),
        "AIRGAP_DRYRUN": "1",
        "AIRGAP_ENV": str(empty_env),
        "NAMESPACE": "mainframe-rag",
        "OPENWEBUI_ENABLED": "false",  # default-on (ADR-0008): fixtures opt out explicitly
        # Explicit 1/1/1 non-HA profile; the production preset is tested elsewhere.
        "QDRANT_SHARD_NUMBER": "1",
        "QDRANT_REPLICATION_FACTOR": "1",
        "QDRANT_WRITE_CONSISTENCY_FACTOR": "1",
        "STAGE_LOG": str(pipe_tree / "stages.log"),
        **(extra_env or {}),
    }
    connected_checkout(env, set(extra_env or {}))
    return subprocess.run(["sh", str(pipe_tree / "scripts" / "airgap" / script), *args],
                          capture_output=True, text=True, env=env, cwd=pipe_tree, check=False)


def _stub_stages(pipe_tree, **bodies):
    """Each named stage only logs its name, then runs the body given for it."""
    for stage, body in bodies.items():
        write_stub(pipe_tree / "scripts" / "airgap" / f"{stage}.sh",
                   f'#!/bin/sh\necho {stage} >> "$STAGE_LOG"\n{body}')


def _run_stub_stages(pipe_tree, *args, probe="", **given):
    """A live run over stub stages: its result, and the stages and the gateway probe in their order. `given` holds
    settings, and by the name of a stage what it does."""
    _stub_stages(pipe_tree, **{stage: given.pop(stage, "") for stage in STAGES})
    write_client_stub(pipe_tree / "bin" / "custom-kc",
                      '#!/bin/sh\ncase "$*" in "get namespace "*|*" get job ingest "*) exit 0 ;; esac\n'
                      f'echo "probe $*" >> "$STAGE_LOG"\n{probe}')
    r = _run_pipeline(pipe_tree, *args, extra_env={"AIRGAP_DRYRUN": "0", "KC": "custom-kc", "CORPUS_PVC": "corpus", **given})
    return r, (pipe_tree / "stages.log").read_text().splitlines()


def test_pipeline_refusals_precede_every_stage(pipe_tree):
    """An unknown argument and an invalid probe budget both refuse before stage one."""
    for args, budget, said in ((["--skip-laod"], "16", "unknown argument: --skip-laod"),
                               ([], "0", "GATEWAY_PROBE_MAX_TOKENS must be"),
                               ([], "4097", "GATEWAY_PROBE_MAX_TOKENS must be"),
                               ([], "bad", "GATEWAY_PROBE_MAX_TOKENS must be")):
        r = _run_pipeline(pipe_tree, *args, extra_env={"GATEWAY_PROBE_MAX_TOKENS": budget})
        assert r.returncode != 0, budget
        assert said in r.stderr
        assert "STAGE" not in r.stdout


@pytest.mark.parametrize(("probe_exit", "skip_ingest", "budget"), [
    (0, False, "16"), (0, True, "512"), (1, False, "16"),
])
def test_pipeline_live_gateway_probe_gates_ingest(pipe_tree, probe_exit, skip_ingest, budget):
    """The gateway command runs between deploy and ingest with the selected cluster client. The ingest is a
    held one: the pipeline then says that nothing was published."""
    r, stages = _run_stub_stages(pipe_tree, *(["--skip-ingest"] if skip_ingest else []), probe=f"exit {probe_exit}\n",
                                 GATEWAY_PROBE_MAX_TOKENS=budget, INGEST_HOLD_BEFORE_SWITCH="true")
    assert stages[:4] == ["validate", "load", "deploy", PROBE + budget]
    if probe_exit:
        assert r.returncode != 0
        assert len(stages) == 4
    else:
        assert r.returncode == 0, r.stderr
        assert stages[4:] == (["smoke"] if skip_ingest else ["ingest", "smoke"])
        assert "PIPELINE STAGES COMPLETE" in r.stdout
        assert ("STAGE 4/5: CORPUS INGESTION (SKIPPED via --skip-ingest)" in r.stdout) is skip_ingest
        assert ("ingest NOT RUN" in r.stdout) is skip_ingest
        assert ("INGEST_HOLD_BEFORE_SWITCH=true: the run stopped before the switch" in r.stdout) is not skip_ingest
        # Without an ingest the smoke may have found nothing published: only its own report says so.
        assert ("smoke passed" in r.stdout) is not skip_ingest
        assert "Full application/release acceptance remains separate" in r.stdout
    assert "OPERATIONAL & ACCEPTED" not in r.stdout


def test_pipeline_without_corpus_pvc_awaits_ingest(pipe_tree):
    r, stages = _run_stub_stages(pipe_tree, "--skip-load", CORPUS_PVC="")
    assert r.returncode == 0, r.stderr
    assert "STAGE 2/5: IMAGE LOADING (SKIPPED via --skip-load)" in r.stdout
    assert "STAGE 4/5: CORPUS INGESTION (SKIPPED — CORPUS_PVC not set)" in r.stdout
    assert stages == ["validate", "deploy", PROBE + "16", "smoke"]


@pytest.mark.parametrize("failing", ["load", "deploy", "ingest", "smoke"])
def test_a_failed_stage_ends_the_pipeline_with_its_exit_code(pipe_tree, failing):
    """No stage follows it. The record of an earlier run makes no rules change of a failed deploy."""
    (pipe_tree / "dist").mkdir()
    (pipe_tree / "dist" / "stored-rules-changed").write_text("stale-record\n")
    r, stages = _run_stub_stages(pipe_tree, INGEST_REINGEST="true", INGEST_TIMEOUT="86400", **{failing: "exit 7\n"})
    order = ["validate", "load", "deploy", PROBE + "16", "ingest", "smoke"]
    assert (r.returncode, stages) == (7, order[:order.index(failing) + 1]), r.stderr
    assert "PIPELINE STAGES COMPLETE" not in r.stdout


def test_the_pipeline_deploys_nothing_while_another_change_runs(pipe_tree):
    r, stages = _run_stub_stages(pipe_tree, LOCK_HELD="airgap:ingest|ann|elsewhere|7|2026-01-02T03:04:05Z")
    assert (r.returncode, stages) == (1, ["validate", "load"])
    assert "E_CHANGE_RUNNING: airgap:ingest holds namespace mainframe-rag" in r.stderr


def test_the_dry_run_option_makes_every_stage_a_dry_run(pipe_tree):
    """Over an environment that says live. The gateway is not probed."""
    r, stages = _run_stub_stages(pipe_tree, "--dry-run", **dict.fromkeys(STAGES, '[ "$AIRGAP_DRYRUN" = 1 ]\n'))
    assert (r.returncode, stages) == (0, list(STAGES)), r.stderr
    assert COMPLETE in r.stdout


# --- Upgrade across an extraction-rules change: build first, then deploy -------------------

# deploy.sh's rules-change refusal (made before any cluster change): the record, then exit 1.
REFUSING_DEPLOY = """
[ ! -e refused-once ] || exit "${SECOND_DEPLOY_EXIT:-0}"
: > refused-once
mkdir -p dist
echo mainframe_manuals__genA > dist/stored-rules-changed
[ "$ROSETTA_BUILD_FIRST" = 1 ] || echo "FAIL: E_RULES_CHANGED: the live generation mainframe_manuals__genA" >&2
exit 1
"""


def _rules_change_pipeline(pipe_tree, *args, ingest="", **env):
    return _run_stub_stages(pipe_tree, *args, deploy=REFUSING_DEPLOY, ingest=ingest, **{"INGEST_REINGEST": "true", **env})


def test_a_rules_change_builds_the_new_generation_before_the_deploy(pipe_tree):
    r, stages = _rules_change_pipeline(pipe_tree)
    assert r.returncode == 0, r.stderr
    assert "FAIL" not in r.stdout + r.stderr, "a step of the plan is no failure"
    assert stages == ["validate", "load", "deploy", "ingest", "deploy", PROBE + "16", "smoke"]
    assert "CORPUS INGESTION FIRST (PVC: corpus)" in r.stdout
    assert ("retire_legacy.sh --rollback --confirm mainframe_manuals --to mainframe_manuals__genA, then"
            in r.stdout)
    assert "STAGE 4/5: CORPUS INGESTION (DONE before the deploy)" in r.stdout
    assert "Remove INGEST_REINGEST from airgap.env now: left on, the next ingest of a changed corpus is refused." in r.stdout
    assert "deployment, ingest and smoke passed" in r.stdout


def test_a_rules_change_without_the_operators_word_refuses_before_any_ingest(pipe_tree):
    """Everything the build needs is missing here; the refusal names each."""
    r, stages = _rules_change_pipeline(pipe_tree, "--skip-ingest", INGEST_REINGEST="false", CORPUS_PVC="",
                                       INGEST_TIMEOUT="3600")
    assert r.returncode != 0
    assert stages == ["validate", "load", "deploy"]
    assert "FAIL: E_RULES_CHANGED: the live generation" in r.stderr
    assert "E_RULES_CHANGED: the new generation must be built before this release is deployed" in r.stderr
    assert "Missing: INGEST_REINGEST=true; CORPUS_PVC; no --skip-ingest; INGEST_TIMEOUT=86400; set them" in r.stderr
    assert "the current release keeps answering" in r.stderr


def test_an_ingest_without_a_completed_job_skips_the_deploy_and_names_the_state(pipe_tree):
    r, stages = _rules_change_pipeline(pipe_tree, ingest="exit 124\n")
    assert r.returncode == 124
    assert stages == ["validate", "load", "deploy", "ingest"]
    assert "E_REEMBED_NOT_DEPLOYED" in r.stderr and "keeps answering" in r.stderr


def test_a_failed_deploy_after_the_switch_names_the_rerun_and_the_way_back(pipe_tree):
    r, stages = _rules_change_pipeline(pipe_tree, SECOND_DEPLOY_EXIT="1")
    assert r.returncode != 0
    assert stages == ["validate", "load", "deploy", "ingest", "deploy"]
    assert "E_DEPLOY_AFTER_SWITCH" in r.stderr
    assert "airgap:pipeline again with the same airgap.env" in r.stderr
    assert "--to mainframe_manuals__genA" in r.stderr


def test_a_held_build_ends_the_pipeline_before_the_switch_with_nothing_deployed(pipe_tree):
    r, stages = _rules_change_pipeline(pipe_tree, INGEST_HOLD_BEFORE_SWITCH="true")
    assert r.returncode == 0, r.stderr
    assert stages == ["validate", "load", "deploy", "ingest"]
    assert ("HELD before the switch: the new generation is built, sealed and verified; the alias still "
            "names mainframe_manuals__genA and the current release keeps answering. Nothing was deployed."
            in r.stdout)
    assert "remove INGEST_HOLD_BEFORE_SWITCH from airgap.env (keep INGEST_REINGEST=true)" in r.stdout
    assert "Remove INGEST_REINGEST from airgap.env now" not in r.stdout


# --- refusals of the real stages ----------------------------------------------------------------

def test_pipeline_dryrun_with_the_seven_openwebui_inputs_needs_the_ca_only_to_render(pipe_tree):
    """The dry-run render refuses with the Route-rendering message (a live deploy fetches the CA). Validation
    passes without the CA: the validate suite holds that."""
    _stub_stages(pipe_tree, validate="")
    shutil.copy(REPO / "images.txt", pipe_tree / "images.txt")
    set_openwebui_pin(pipe_tree, "sha256:" + "b" * 64)
    r = _run_pipeline(pipe_tree, "--skip-load", extra_env=OPENWEBUI)
    assert "STAGE 3/5" in r.stdout
    assert r.returncode != 0 and "needs ROUTE_DESTINATION_CA_FILE" in r.stderr


def test_pipeline_refuses_a_legacy_collection_at_validation_before_any_change(pipe_tree):
    # Validate reads the Secret keys and OpenObserve credentials before the stored layout;
    # Helm stays the fixture's rendering Helm, logging its verbs.
    recording = r"""#!/bin/sh
printf '%s\n' "$0 $*" >> "$TOOL_LOG"
case "$*" in
  *'get secret openobserve-credentials '*'jsonpath='*) printf '%s' VGVzdC1wYXNzMQ== ;;
  *'go-template='*) echo present ;;
  *'get statefulset/qdrant '*) echo statefulset.apps/qdrant ;;
  *'exec -i deploy/rag-agent -- python3 -c '*)
    while [ "$1" != "--" ]; do shift; done; shift
    exec env QDRANT_URL="$FAKE_QDRANT_URL" QDRANT_API_KEY="$FAKE_READ_KEY" "$@" ;;
esac
exit 0
"""
    for name in ("skopeo", "kubectl", "oc"):
        write_stub(pipe_tree / "bin" / name, recording)
    qdrant = FakeQdrant()
    log, helm_log = pipe_tree / "tool.log", pipe_tree / "helm.log"
    try:
        qdrant.add_collection("mainframe_manuals", [{"id": 1, "vector": {"dense": [0.0] * 4}}])
        r = _run_pipeline(pipe_tree, extra_env={
            "AIRGAP_DRYRUN": "0", "TOOL_LOG": str(log), "HELM_LOG": str(helm_log),
            "FAKE_QDRANT_URL": qdrant.url, "FAKE_READ_KEY": FakeQdrant.READ_KEY})
    finally:
        qdrant.close()
    assert r.returncode != 0
    assert "E_LEGACY_COLLECTION" in r.stderr
    assert "STAGE 2/5" not in r.stdout
    calls = log.read_text()
    assert "skopeo copy" not in calls and " upgrade " not in calls
    assert " apply " not in calls and " delete " not in calls and " create " not in calls
    helm_verbs = {line for line in helm_log.read_text().splitlines()
                  if line in ("version", "lint", "template", "upgrade", "install", "uninstall", "rollback")}
    assert helm_verbs <= {"version", "lint", "template"}, helm_verbs


def test_pipeline_refuses_a_d53595e_shaped_env_before_stage_one(pipe_tree):
    _stub_stages(pipe_tree, validate="", load="", deploy="", ingest="", smoke="")
    env_file = pipe_tree / "d53595e.env"
    env_file.write_text(D53595E_SHAPED_ENV)
    r = _run_pipeline(pipe_tree, "--skip-load", extra_env={"AIRGAP_ENV": str(env_file)})
    assert r.returncode != 0, r.stdout
    assert sorted(retired_keys_listed(r.stderr)) == sorted(RETIRED_ENV_KEYS), r.stderr
    assert "sentinel-" not in r.stdout + r.stderr
    assert "STAGE" not in r.stdout
    assert not (pipe_tree / "stages.log").exists()


# --- the Task dry-run renders the default-on Open WebUI from the
# documented fake site inputs; the operator path keeps failing closed.

def _task_tree(pipe_tree):
    from tests.test_taskfile_contracts import find_task

    task = find_task()
    if task is None:
        if os.environ.get("TASK_CONTRACTS_REQUIRE_RUNNER") == "1":
            pytest.fail("pinned Task unavailable; the required lane must fail, not skip")
        pytest.skip("pinned Task not provisioned; see scripts/tools/install-task.sh")
    shutil.copy(REPO / "Taskfile.yml", pipe_tree / "Taskfile.yml")
    shutil.copytree(REPO / "taskfiles", pipe_tree / "taskfiles")
    shutil.copy(REPO / "images.txt", pipe_tree / "images.txt")
    shutil.copy(REPO / "scripts/airgap/collection-policy.env", pipe_tree / "scripts/airgap")
    return task


def _run_task(pipe_tree, task, *args, extra_env=None):
    env = {"PATH": system_path(pipe_tree / "bin", os.path.dirname(task)),
           "HOME": str(pipe_tree), "STAGE_LOG": str(pipe_tree / "stages.log"), **(extra_env or {})}
    return subprocess.run([task, "--taskfile", str(pipe_tree / "Taskfile.yml"), "--dir", str(pipe_tree), *args],
                          capture_output=True, text=True, env=env, cwd=pipe_tree, check=False, timeout=300)


def _in_order(output, *said):
    places = [output.find(text) for text in said]
    assert -1 not in places and places == sorted(places), list(zip(said, places, strict=True))


def _subset(expected, actual, path="openwebui"):
    """Every value the fixture sets reaches the mapped release values."""
    if isinstance(expected, dict):
        for key, value in expected.items():
            assert isinstance(actual, dict) and key in actual, f"{path}.{key} missing"
            _subset(value, actual[key], f"{path}.{key}")
    else:
        assert actual == expected, path


ROUTE_CA = REPO / "charts/rosetta/ci/openwebui-route-ca.pem"
OPENWEBUI_OBJECTS = {("Deployment", "rag-openwebui"), ("Route", "rag-openwebui")}


def _rendered_release(pipe_tree):
    """The release values and the rendered manifest that the deploy stage kept."""
    dist = pipe_tree / "dist"
    return yaml.safe_load((dist / "rosetta-release-values.yaml").read_text()), (dist / "agent-rendered.yaml").read_text()


def _objects(rendered):
    return {(doc["kind"], doc["metadata"]["name"]) for doc in yaml.safe_load_all(rendered) if doc}


def test_task_dryrun_renders_open_webui_from_the_site_fixture(pipe_tree):
    task = _task_tree(pipe_tree)
    # An ambient opt-out (as a CI job environment sets) does not mask the default-on path.
    r = _run_task(pipe_tree, task, "airgap:dryrun", extra_env={"OPENWEBUI_ENABLED": "false"})
    assert r.returncode == 0, r.stdout + r.stderr
    # With what the load and the gateway probe would do.
    _in_order(r.stdout, "STAGE 1/5: PRE-FLIGHT VALIDATION", "STAGE 2/5: IMAGE LOADING & INTEGRITY",
              "Loaded 5 images into registry.example.internal/rosetta (dry-run)", "STAGE 3/5: STACK DEPLOYMENT",
              "exec deploy/rag-agent -- python3 /app/scripts/probe_gateway.py",
              "STAGE 4/5: CORPUS INGESTION (PVC: corpus-pvc)", "STAGE 5/5: SMOKE VERIFICATION", COMPLETE)
    fixture = yaml.safe_load((REPO / "charts/rosetta/ci/openwebui-site-values.yaml").read_text())
    values, release = _rendered_release(pipe_tree)
    assert values["openwebui"]["enabled"] is True
    _subset(fixture["openwebui"], values["openwebui"])
    assert values["route"]["destinationCA"] == fixture["route"]["destinationCA"] == ROUTE_CA.read_text()
    assert _objects(release) >= OPENWEBUI_OBJECTS


@pytest.mark.parametrize("stage", ["preview", "live-deploy"])
def test_operator_path_without_site_inputs_still_refuses_with_the_opt_out(pipe_tree, stage):
    task = _task_tree(pipe_tree)
    helm_log = pipe_tree / "helm.log"
    (pipe_tree / "empty.env").write_text("")
    operator = {**SITE, **PEERS, "AIRGAP_ENV": str(pipe_tree / "empty.env"), "HELM_LOG": str(helm_log)}
    if stage == "preview":
        r = _run_task(pipe_tree, task, "airgap:pipeline", "AIRGAP_DRYRUN=1", extra_env=operator)
    else:
        # A live deploy reads the namespace service CA first (read-only); answer it
        # so the run reaches the site-input check that this test is about.
        write_stub(pipe_tree / "bin" / "kubectl", "#!/bin/sh\ncase \"$*\" in *openshift-service-ca.crt*)\n"
                   "printf -- '-----BEGIN CERTIFICATE-----\\nX\\n-----END CERTIFICATE-----\\n' ;; esac\nexit 0\n")
        # A plain tree, not a signed release: the connected opt-out,
        # carried through Task as ambient environment.
        r = _run_task(pipe_tree, task, "airgap:deploy", extra_env=connected_checkout(operator))
    assert r.returncode != 0
    assert "Open WebUI is enabled by default (ADR-0008) but required inputs are missing" in r.stderr
    assert "opt out with OPENWEBUI_ENABLED=false" in r.stderr
    assert "STAGE 3/5" not in r.stdout
    assert not helm_log.exists() or "upgrade" not in helm_log.read_text().split()


DOC = (REPO / "docs/release-verification.md").read_text()


def _documented(pattern, flags=re.DOTALL):
    """The part of docs/release-verification.md that this pattern's group finds."""
    found = re.search(pattern, DOC, flags)
    assert found, f"the release gate's document no longer has {pattern}"
    return found.group(1)


def _release_gate_recipe(pipe_tree):
    """The disposable-Kind release gate as documented, with the document's shell variables bound to throwaway values:
    its airgap.env and what the operator's shell exports."""
    state = pipe_tree / "kind-state"
    state.mkdir()
    (state / "qdrant-sizing.yaml").write_text(_documented(r"`\$KIND_STATE/qdrant-sizing\.yaml`.*?```yaml\n(.*?)```"))
    (state / "ingest-sizing.json").write_text(_documented(r"`\$KIND_STATE/ingest-sizing\.json`:\n\n```json\n(.*?)```"))
    text = _documented(r'cat > "\$KIND_STATE/airgap\.env" <<EOF\n(.*?)\nEOF\n')
    for variable, value in {"$KIND_NAMESPACE": "rag-kind-gate", "$IMAGE_SHA": IMAGE_SHA, "$KIND_STATE": str(state)}.items():
        text = text.replace(variable, value)
    (state / "airgap.env").write_text(text + "\n")
    shell = _documented(r"in a clean operator shell.*?```sh\n(.*?)```")
    return state / "airgap.env", dict(re.findall(r"^export (\w+)=(\S+)$", shell, re.MULTILINE))


def _release_gate_owui_site_env(state):
    """The documented Open WebUI site-key block, run as written; returns its private state directory."""
    setup = _documented(r'^(export APP_NS=.*\nOWUI=".*")$', re.MULTILINE)
    block = _documented(r"Append the `OPENWEBUI_\*` site keys.*?```sh\n(.*?)```")
    r = subprocess.run(["sh", "-ec", setup + "\n" + block], cwd=REPO, capture_output=True, text=True, check=False,
                       env={"PATH": system_path(), "KIND_STATE": str(state), "KIND_NAME": "rag-live-release",
                            "KIND_NAMESPACE": "rag-kind-gate"})
    assert r.returncode == 0, r.stderr
    owui_state = state / "owui-acceptance"
    # `$OWUI prepare` writes the test IdP's CA here before the first deploy reads it.
    (owui_state / "pki").mkdir(parents=True)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-days", "1", "-subj", "/CN=gate test CA", "-keyout", str(owui_state / "pki" / "ca.key"),
                    "-out", str(owui_state / "pki" / "ca.crt")], capture_output=True, check=True)
    return owui_state


def test_release_gate_kind_recipe_runs_as_documented(pipe_tree):
    """Nothing added: it carries the test IdP's site keys and the process-env CI_REHEARSAL=1 its Kind sizing
    overlay needs (the deploy suite holds the refusal without it)."""
    from tests.test_airgap_ingest_sh import PATCHING_KUBECTL

    task = _task_tree(pipe_tree)
    # The ingest stage applies the documented sizing patch client-side.
    for name in ("kubectl", "oc"):
        write_stub(pipe_tree / "bin" / name, PATCHING_KUBECTL)
    airgap_env, exports = _release_gate_recipe(pipe_tree)
    assert exports.get("CI_REHEARSAL") == "1"
    owui_state = _release_gate_owui_site_env(airgap_env.parent)
    assert "OPENWEBUI_ENABLED=false" not in airgap_env.read_text()
    # A live deploy reads the namespace service CA `$OWUI prepare` created; a dry run takes the fixture.
    r = _run_task(pipe_tree, task, "airgap:pipeline", "AIRGAP_DRYRUN=1", extra_env={
        "AIRGAP_ENV": str(airgap_env), **exports, "ROUTE_DESTINATION_CA_FILE": str(ROUTE_CA)})
    assert r.returncode == 0, r.stdout + r.stderr
    assert COMPLETE in r.stdout
    values, release = _rendered_release(pipe_tree)
    assert values["openwebui"]["enabled"] is True
    assert values["openwebui"]["host"] == "owui.localhost"
    assert values["openwebui"]["oidc"]["caBundle"] == (owui_state / "pki" / "ca.crt").read_text()
    assert _objects(release) >= OPENWEBUI_OBJECTS
    assert values["openobserve"]["runAsId"] == 10001, "OpenObserve is not root"
    # The real models serve 4096 tokens, so the recipe carries the local lane's budget pins: exactly those with
    # an operator path (prompt-size pins have none). They reach the agent container's environment.
    pins = dict(re.findall(r"\$\{([A-Z_]+):=([^}]+)\}", (REPO / "scripts/local_lane_budget.sh").read_text()))
    carried = {key: value for key, value in pins.items() if key in OPERATOR_KEYS_BY_NAME}
    assert (len(pins), len(carried)) == (12, 7) and "LLM_REASONING_EFFORTS" in carried
    recipe = dict(line.split("=", 1) for line in airgap_env.read_text().splitlines() if "=" in line)
    assert {key: value for key, value in recipe.items() if key in pins} == carried
    agent = rendered_env(release, "agent")
    assert {key: agent.get(key) for key in carried} == carried
    # The one-peer lab gets 1/1/1 over the 6/3/2 preset, and the documented sizing patch reached the Job.
    job = (pipe_tree / "dist/ingest-rendered.yaml").read_text()
    ingest = rendered_env(job, "ingest")
    for key in ("QDRANT_SHARD_NUMBER", "QDRANT_REPLICATION_FACTOR", "QDRANT_WRITE_CONSISTENCY_FACTOR"):
        assert ingest[key] == "1", key
    assert rendered_container(job, "ingest")["resources"]["limits"] == {"cpu": "2", "memory": "2Gi"}


def _operator_lane():
    job = yaml.safe_load((REPO / ".github/workflows/e2e.yml").read_text())["jobs"]["kind-live-rehearsal"]
    return job, [s for s in job["steps"] if s.get("if") == "matrix.lane == 'openwebui-operator'"]


def test_release_gate_open_webui_pass_is_the_ci_operator_lane_with_real_models():
    """The lab's Open WebUI steps are kind-openwebui-operator's: same subcommands and order
    (aside from the steps that need the mock model or the mock z/OS bridge: `paced`, and the
    lane's closing tool-research turns under the slow model, menu of models and goal), same deploy-log
    assertions, same flag edits."""
    _job, steps = _operator_lane()
    ci = "\n".join(s["run"] for s in steps)
    ci_order = re.findall(r"(?:acceptance\.sh operator|\$OWUI) ([a-z-]+)", ci)
    mock_only = ("paced", "tools-prepare", "tools-env", "paced-tools", "menu-file", "menu", "goals-prepare", "goals-file", "goals")
    assert all(ci_order.count(c) == 1 for c in mock_only)
    assert ci_order[-8:] == list(mock_only[1:]), "the tool-research turns, the menu and the goal close the lane"
    doc_order = re.findall(r"^(?:SKOPEO_NATIVE=0 )?\$OWUI ([a-z-]+)", DOC, re.MULTILINE)
    assert doc_order == [c for c in ci_order if c not in mock_only]
    assert re.search(r'^OWUI="sh scripts/openwebui/acceptance\.sh operator"$', DOC, re.MULTILINE)
    mirrored = "\n".join(s["run"] for s in steps if "$OWUI menu" not in s["run"] and "$OWUI goals" not in s["run"])
    for marker in re.findall(r"grep -q '([^']+)'", mirrored):
        assert f"grep -q '{marker}'" in DOC, marker
    for flag in re.findall(r"sed -i '(s\|\^OPENWEBUI_ENABLED=[^']+)'", ci):
        assert f"sed -i '{flag}' \"$AIRGAP_ENV\"" in DOC, flag
    # The lab's runs are read like CI's: the deploy logs the greps read are the ones tee writes.
    for log in ("pipeline-first-pass", "deploy-second-pass", "deploy-off", "deploy-on"):
        assert f'| tee "$OWUI_STATE/logs/{log}.log"' in DOC, log


def test_release_gate_kind_cluster_matches_the_operator_lane(tmp_path):
    """The documented cluster config, executed, serves the alpha admission API the UID stand-in
    needs, as the operator lane's does, on the lane's own node image and tool pins."""
    job, _steps = _operator_lane()
    code = _documented(r"python3 - <<'PY'\n(import json, os\nfrom pathlib import Path\nroot = .*?)\nPY\n")
    r = subprocess.run([sys.executable, "-"], input=code, text=True, capture_output=True, check=False,
                       env={"KIND_STATE": str(tmp_path), "PATH": system_path()})
    assert r.returncode == 0, r.stderr
    lab = json.loads((tmp_path / "kind-config.json").read_text())
    create = next(s for s in job["steps"] if s.get("name") == "Start authenticated TLS registry + Kind")
    ci_code = create["run"].split("<<'PY_KIND'\n", 1)[1].split("\nPY_KIND", 1)[0]
    subprocess.run([sys.executable, "-", str(tmp_path / "ci.json"), "/trust", "openwebui-operator"],
                   input=ci_code, text=True, check=True)
    ci = json.loads((tmp_path / "ci.json").read_text())
    for key in ("featureGates", "runtimeConfig"):
        assert lab[key] == ci[key], key
    assert [n["role"] for n in lab["nodes"]] == [n["role"] for n in ci["nodes"]] == ["control-plane"]
    node = re.search(r'--image "(kindest/node:[^"]+)"', create["run"]).group(1)
    assert DOC.count(f"--image {node}") == 1 and f"`{node}`" in DOC
    workflow = (REPO / ".github/workflows/e2e.yml").read_text()
    kind = re.search(r"KIND_VERSION=v([0-9.]+)", workflow).group(1)
    kubectl = re.search(r"KUBECTL_VERSION=v([0-9.]+)", workflow).group(1)
    assert f"Kind {kind}, kubectl {kubectl}, Helm 4.3.0" in " ".join(DOC.split())
    # The pinned Skopeo the document pulls for `$OWUI images` is the image its registry adapter runs.
    pin = re.search(r"^SKOPEO_IMAGE=(\S+)$", (REPO / "scripts/openwebui/pins.txt").read_text(), re.MULTILINE).group(1)
    assert pin in DOC


def test_release_gate_kind_recipe_creates_a_valid_openobserve_secret(tmp_path):
    """A live deploy refuses without the four-key openobserve-credentials Secret or with a
    weak root password; the documented block, run as written, produces one that passes."""
    created = tmp_path / "created"
    created.mkdir()
    write_stub(tmp_path / "kubectl", r"""#!/bin/sh
# create secret: the values as files, and beside them what was called.
for arg; do
  case $arg in --from-file=*) pair=${arg#--from-file=}; cp "${pair#*=}" "$CREATED/${pair%%=*}" ;; esac
done
printf '%s' "$*" > "$CREATED.call"
""")
    r = subprocess.run(["sh", "-ec", _documented(r"create its\ncredentials Secret too.*?```sh\n(.*?)```")],
                       capture_output=True, text=True, check=False,
                       env={"PATH": system_path(tmp_path), "KIND_STATE": str(tmp_path),
                            "KIND_NAMESPACE": "rag-kind-gate", "CREATED": str(created)})
    assert r.returncode == 0, r.stderr
    called = (tmp_path / "created.call").read_text()
    assert called.startswith("-n rag-kind-gate create secret generic openobserve-credentials ")
    data = {path.name: path.read_text() for path in created.iterdir()}
    assert sorted(data) == ["metrics-auth", "otlp-headers", "root-user-email", "root-user-password"]
    assert all(data.values())
    # deploy.sh's rule: 8-128 characters with lower, upper, digit and special.
    password = data["root-user-password"]
    assert 8 <= len(password) <= 128
    for cls in ("[a-z]", "[A-Z]", "[0-9]", "[^A-Za-z0-9]"):
        assert re.search(cls, password), cls
    token = base64.b64encode(f"{data['root-user-email']}:{password}".encode()).decode()
    assert data["otlp-headers"] == f"Authorization=Basic {token}"
    assert data["metrics-auth"] == f"Basic {token}"
    # Values never reach output.
    assert password not in r.stdout + r.stderr


# --- a gap release stage, declared for the whole pipeline ----------------------------------------


@pytest.fixture
def gap_pipeline(pipe_tree):
    """The dry-run pipeline from a gap release's workspace, through Task: run(namespace, more airgap.env lines,
    environment). Only deploy and ingest, the stages whose guard a dry run asks, are real. Its identity is run.identity."""
    task = _task_tree(pipe_tree)
    copy_gap_tools(pipe_tree)
    _stub_stages(pipe_tree, validate="", load="", smoke="")
    write_stub(pipe_tree / "bin" / "kubectl",
               "#!/bin/sh\n[ \"$*\" = 'config current-context' ] && echo rehearsal-ctx\nexit 0\n")
    write_signed_manifest(pipe_tree / "dist", f"sha: {IMAGE_SHA}\n", origin="gap", key=gap_release_key())
    operator = {**SITE, **PEERS, "OPENWEBUI_ENABLED": "false", "CORPUS_PVC": "corpus-pvc", "AIRGAP_DRYRUN": "1"}
    registry = operator.pop("INTERNAL_REGISTRY")  # the file names the workspace's target

    def run(namespace, declared="", **env):
        (pipe_tree / "airgap.env").write_text(f"NAMESPACE='{namespace}'\nINTERNAL_REGISTRY='{registry}'\n{declared}")
        return _run_task(pipe_tree, task, "airgap:pipeline", extra_env={**operator, **env})

    run.identity = release_identity(pipe_tree / "dist")
    return run


def test_task_pipeline_ignores_a_gap_stage_exported_from_airgap_env(pipe_tree, gap_pipeline):
    """Stage declarations come from the process environment only. The file holds the shell line of a promotion, and a
    rehearsal against a decoy "installed" workspace that does not name the live namespace, so that the rehearsal
    guard alone would pass."""
    decoy = installed_workspace(pipe_tree, "NAMESPACE='rosetta-old'\nINTERNAL_REGISTRY='reg.old'\n")
    r = gap_pipeline("rosetta-prod", f"export GAP_PROMOTE_IDENTITY='{gap_pipeline.identity}'\n"
                     f"export GAP_REHEARSAL_INSTALLED_WORKSPACE='{decoy}'\nexport GAP_REHEARSAL_KUBE_CONTEXT='rehearsal-ctx'\n")
    assert r.returncode != 0, r.stdout + r.stderr
    assert "this checkout is a gap release (origin: gap): it runs only as a declared" in r.stderr, r.stderr
    assert "Gap release promotion" not in r.stdout and "Gap release rehearsal" not in r.stdout
    assert "-n rosetta-prod" not in r.stdout and "STAGE 4/5" not in r.stdout


def test_task_pipeline_operator_rehearsal_wins_over_a_promotion_exported_from_airgap_env(pipe_tree, gap_pipeline):
    """Runbook step 7: the GAP_REHEARSAL_* exports reach deploy and ingest through Task, and the rehearsal's
    airgap.env does not leak into the installed workspace. The file's export is ignored, not merged: no 'both
    declared' refusal; its identity reaches no stage."""
    # A space in the declared path survives the restore and the re-export.
    installed = installed_workspace(pipe_tree / "live workspace", "NAMESPACE='rosetta-prod'\nINTERNAL_REGISTRY='reg.live'\n")
    r = gap_pipeline("rosetta-reh", f"export GAP_PROMOTE_IDENTITY='{gap_pipeline.identity}'\n",
                     GAP_REHEARSAL_INSTALLED_WORKSPACE=str(installed), GAP_REHEARSAL_KUBE_CONTEXT="rehearsal-ctx")
    assert r.returncode == 0, r.stdout + r.stderr
    guarded = "==> Gap release rehearsal: namespace=rosetta-reh registry=reg.internal:5000 context=rehearsal-ctx"
    assert r.stdout.count(guarded) == 2, r.stdout  # deploy and ingest
    assert "declares both" not in r.stderr and "Gap release promotion" not in r.stdout
    assert "-n rosetta-prod" not in r.stdout


def test_task_pipeline_runs_a_recorded_promotion_without_the_export(pipe_tree, gap_pipeline):
    record_gap_promotion(pipe_tree, gap_pipeline.identity, "rosetta-prod", SITE["INTERNAL_REGISTRY"])
    r = gap_pipeline("rosetta-prod")
    assert r.returncode == 0, r.stdout + r.stderr
    recorded = (f"==> Gap release promotion: release identity {gap_pipeline.identity} (recorded at promotion in "
                "dist/gap-promotion.txt)")
    assert r.stdout.count(recorded) == 2, r.stdout  # deploy and ingest


# --- One models file through every stage -------------------------------------------------------

def _site_with_every_mode(pipe_tree) -> dict[str, str]:
    shutil.copy(REPO / "images.txt", pipe_tree / "images.txt")
    set_openwebui_pin(pipe_tree, "sha256:" + "b" * 64)
    ca = pipe_tree / "service-ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\nU0VSVklDRS1DQQ==\n-----END CERTIFICATE-----\n")
    return {
        **OPENWEBUI, "ROUTE_DESTINATION_CA_FILE": str(ca), "CORPUS_PVC": "test-corpus",
        "LLM_BASE_URL": "http://gateway:4000/v1",
        "RESEARCH_MODE_ENABLED": "true", "TOOL_RESEARCH_ENABLED": "true",
        "TOOL_RESEARCH_TOOLS": "dataset_read,manuals_search", "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe",
        "ZOS_READ_ENABLED": "true", "ZOS_READ_SECRET": "zos-read", "ZOS_TOOL_GROUPS": "zos-readers,docs-admins",
        "ZOS_READ_AUDIT_SECRET": "zos-audit", "ZOS_BRIDGE_TOKEN_SECRET": "zos-bridge",
        "ZOS_READ_PIPE_SECRET": "zos-pipe", "ZOS_READ_DATASET_ALLOWLIST": "SYS1.PARMLIB(IEASYS00)",
        "ZOS_FTP_HOST": "192.0.2.44", "ZOS_FTP_PASSIVE_PORTS": "50000-50100", "ZOS_FTP_TRANSPORT_MODE": "plain",
        "ZOS_FTP_PLAIN_ACCEPTED": "true", "SITE_EVAL_ENABLED": "true",
    }


def _write_models_file(pipe_tree) -> dict[str, str]:
    """models.yaml sets every field for two served models and a disabled one, tools included. Returns its key."""
    from tests.test_cross_process_contracts import _models_yaml
    from tests.test_served_models import model

    document = yaml.safe_load(_models_yaml(1, 0, 2))
    assert set(model(1)) == {name for name, key in OPERATOR_KEYS_BY_NAME.items() if key.model_field}
    document["models"]["m2"].update(enabled=False, description="Not served now")
    document["levels"] = {"high": {"model": "m0"}}
    document["models"]["m0"]["tools"] = ["dataset_read", "manuals_search"]
    (pipe_tree / "models.yaml").write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return {"LLM_MODELS_FILE": "models.yaml"}


def test_every_stage_runs_to_its_end_with_a_models_file(pipe_tree):
    """Through Task, which exports every operator key: a stage then inherits the settings that the pipeline took from
    the file, and reads the file itself. The other launchers read it with the same lines of common.sh."""
    task = _task_tree(pipe_tree)
    site = {**SITE, **PEERS, **_site_with_every_mode(pipe_tree), **_write_models_file(pipe_tree),
            "OPENWEBUI_IDP_CA_FILE": str(REPO / "scripts/ci/chart-options/ca.pem")}
    r = _run_task(pipe_tree, task, "--silent", "airgap:pipeline", "AIRGAP_DRYRUN=1", extra_env=site)
    assert r.returncode == 0, r.stderr
    _in_order(r.stdout, "SUCCESS: Pre-flight validation passed (dry-run mode).", "Loaded 5 images into",
              "rendered manifest kept at dist/agent-rendered.yaml", "rendered manifest kept at dist/ingest-rendered.yaml",
              "/app/scripts/trace_arrival.py", COMPLETE)
    # Nothing is said about the file: neither a refusal nor a warning.
    assert not [line for line in r.stderr.splitlines() if not line.startswith("Notice: ")], r.stderr


@pytest.mark.parametrize(("stage", "arguments"), [("ingest", ()), ("generations", ("list",))],
                         ids=["ingest-ends", "generations-ends"])
def test_a_stage_gets_as_far_with_a_models_file_as_without_it(pipe_tree, stage, arguments):
    """These two switch parts of the site off for their own render: no rule about the file may read that as the
    site's choice. Without the file the first model's settings are ordinary keys; the Job is the same."""
    from scripts.airgap.tunables import TUNABLES

    from tests.test_served_models import model

    make_bin_tree(pipe_tree, ["common.sh", f"{stage}.sh"])
    site = _site_with_every_mode(pipe_tree)
    file_only = {entry.name for entry in TUNABLES if entry.models_only}
    first = {key: value for key, value in model(1).items() if key not in file_only}
    rendered = pipe_tree / "dist" / f"{stage}-rendered.yaml"

    def run(models):
        r = _run_pipeline(pipe_tree, *arguments, extra_env={**site, **models}, script=f"{stage}.sh")
        assert f"rendered manifest kept at dist/{stage}-rendered.yaml" in r.stdout, r.stderr
        job = rendered.read_text()
        rendered.unlink()
        return r.returncode, r.stderr, job

    without = run(first)
    assert run(_write_models_file(pipe_tree)) == without
