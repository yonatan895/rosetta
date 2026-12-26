"""scripts/airgap/validate.sh pre-flight validation tests, against hermetic stubs."""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from tests.helpers_airgap import (
    D53595E_SHAPED_ENV,
    REPO,
    RETIRED_ENV_KEYS,
    RETIRED_ENV_VALUES,
    STUB_TOOL,
    UI_ENABLED_RETIRED_LINE,
    FakeQdrant,
    connected_checkout,
    copy_chart,
    install_rendering_helm,
    make_bin_tree,
    operator_lane_tool_env,
    retired_keys_listed,
    run_sh,
    symlink_tools,
    system_path,
    write_signed_manifest,
    write_stub,
)

IMAGE_SHA = "b" * 40

SPLUNK_GOOD_BEARER = "Ab0_-" * 7  # 35 characters of the allowed set
GITLAB_GOOD_TOKEN = "glpat-Gt4_" * 4
GROUP_STATEMENT = "Gs5_-" * 7
ZOS_GOOD_TOKEN = "Zq7_-" * 7
ZOS_GOOD_PIPE = "Pq4-_" * 8
TOOLS_GOOD_ENTRY = "Te9_-" * 8  # the tool-research entry's own secret
TOOLS_GOOD_AGENT = "Sa7_-" * 8  # the agent's own bearer at a gateway
# The values the namespace's Secrets hold, "<Secret>/<data key>". Every other key of a Secret is present, with nothing to read.
_HELD = {
    "openobserve-credentials/root-user-email": "ops@example.test", "openobserve-credentials/root-user-password": "Test-pass1",
    "rag-group-statement/statement-key": GROUP_STATEMENT, "splunk-gw/bearer-secret": SPLUNK_GOOD_BEARER,
    "gitlab-gw/bearer-secret": SPLUNK_GOOD_BEARER, "gitlab-gw/gitlab-token": GITLAB_GOOD_TOKEN,
    "zos-bridge/bridge-token": ZOS_GOOD_TOKEN, "zos-pipe/pipe-secret": ZOS_GOOD_PIPE,
    "tools-pipe/pipe-secret": TOOLS_GOOD_ENTRY, "tools-splunk/agent-secret": TOOLS_GOOD_AGENT,
    "tools-gitlab/agent-secret": TOOLS_GOOD_AGENT,
}
SERVICE_CA = "-----BEGIN CERTIFICATE-----\nU0VSVklDRS1DQQ==\n-----END CERTIFICATE-----"
# A healthy OpenShift namespace. TOOL_LOG gets every call; a call that holds a line of FAILS_ON fails with FAILS_WITH;
# no Secret has the data key MISSING_KEY.
KUBECTL = f"""#!/bin/sh
call="$*"
printf '%s\\n' "$call" >> "${{TOOL_LOG:-/dev/null}}"
while IFS= read -r on; do
  [ -n "$on" ] || continue
  case "$call" in *"$on"*) printf '%s\\n' "$FAILS_WITH" >&2; exit 1 ;; esac
done <<EOT
${{FAILS_ON:-}}
EOT
secret=${{call#*"get secret "}}
secret=${{secret%% *}}
case "$call" in
  'api-resources -o name') echo routes.route.openshift.io ;;
  *'get routes.route.openshift.io '*) echo '{{"kind":"List","items":[]}}' ;;
  *'get configmap openshift-service-ca.crt'*) printf '%s\\n' '{SERVICE_CA}' ;;
  *'get secret rag-agent-oauth-cookie '*) [ "${{COOKIE_PRESENT:-}}" != 1 ] || echo secret/rag-agent-oauth-cookie ;;
  *'get deployment.apps/rag-agent '*) printf '%s' "${{LIVE_AGENT_SECRETS:-}}" ;;
  *'get pods '*'secret.secretName'*) printf '%s' "${{LIVE_POD_SECRETS:-}}" ;;
  *'get secret '*'range .data'*) for value in "$HELD/$secret"/*; do [ ! -f "$value" ] || {{ cat "$value"; echo; }}; done ;;
  *'get secret '*'go-template='*) case "$call" in *"\\"${{MISSING_KEY:-@none@}}\\""*) ;; *) echo present ;; esac ;;
  *'get secret '*'jsonpath='*) key=${{call#*".data['"}}; cat "$HELD/$secret/${{key%%"'"*}}" 2>/dev/null ;;
  *'get statefulset/qdrant '*) [ -z "${{FAKE_QDRANT_URL:-}}" ] || echo statefulset.apps/qdrant ;;
  *'exec -i deploy/rag-agent -- python3 -c '*)
    while [ "$1" != "--" ]; do shift; done; shift
    exec env QDRANT_URL="$FAKE_QDRANT_URL" QDRANT_API_KEY="$FAKE_READ_KEY" "$@" ;;
esac
exit 0
"""


def _hold(tree, values):
    """Put values into Secrets: "<Secret>/<data key>" -> text or bytes."""
    for name, value in values.items():
        path = tree / "held" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64encode(value if isinstance(value, bytes) else value.encode()))


def _validate_tree(root):
    make_bin_tree(root, ["common.sh", "validate.sh"])
    copy_chart(root)
    shutil.copy(REPO / "charts" / "qdrant-openshift.values.yaml", root / "charts")
    shutil.copy(REPO / "images.txt", root / "images.txt")
    for name in ("skopeo", "helm", "oc"):
        write_stub(root / "bin" / name, STUB_TOOL)
    write_stub(root / "bin" / "kubectl", KUBECTL)
    # validate renders the application release with the pinned Helm.
    install_rendering_helm(root)
    _hold(root, _HELD)
    return root


@pytest.fixture
def tree(tmp_path):
    return _validate_tree(tmp_path)


NOT_FOUND = 'Error from server (NotFound): objects "x" not found'
FORBIDDEN = "Error from server (Forbidden): the object is forbidden: User cannot get resource"


def _fails(*calls, text=NOT_FOUND):
    return {"FAILS_ON": "\n".join(calls), "FAILS_WITH": text}


def _run(tree, extra_env=None, script="validate.sh"):
    env = {
        "PATH": system_path(tree / 'bin'),
        "HELD": str(tree / "held"),
        "AIRGAP_DRYRUN": "1",
        # An empty regular file (not /dev/null, not case.env) ignores repo ./airgap.env.
        "AIRGAP_ENV": _write_empty_env_file(tree),
        "IMAGE_SHA": IMAGE_SHA,
        "INTERNAL_REGISTRY": "reg.internal:5000",
        "NAMESPACE": "mainframe-rag",
        "STORAGE_CLASS": "standard",
        "EMBED_MODEL": "ibm-granite/granite-embedding-125m-english",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "OPENWEBUI_ENABLED": "false",  # default-on (ADR-0008): fixtures opt out explicitly
        # Explicit single-node 1/1/1 profile; the production preset has its own test.
        "QDRANT_SHARD_NUMBER": "1",
        "QDRANT_REPLICATION_FACTOR": "1",
        "QDRANT_WRITE_CONSISTENCY_FACTOR": "1",
    }
    if extra_env:
        for k, v in extra_env.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    connected_checkout(env, set(extra_env or {}))
    return run_sh(tree / "scripts" / "airgap" / script, env, tree)


# validate.sh is flat: its stages follow each other under their headings. What one stage decides is tested on
# the script's own lines of that stage, after its lines that resolve the settings and without the Python starts
# of the other stages. The runs of the whole script show that it gets there.
_STAGES = {
    "summary": ('echo "    INTERNAL_REGISTRY: ', 'echo "==> 2. '),
    "manifest": ('echo "==> 3. ', "# Image pin checks"),
    "image pins": ("# Image pin checks", "require_qdrant_values_file\n"),
    "key roles": ("AGENT_TEMPLATE=", "# airgap:deploy's read-only preflight"),
    "cluster": ("# Sets PROBE to", 'echo "==> 4b. '),
    "cookie": ('echo "==> 4b. ', 'echo "==> 4c. '),
    "cluster type": ('echo "==> 5. ', 'echo ""\necho "SUCCESS: Pre-flight validation passed cleanly'),
}


def _stage(tree, env, *stages, first=""):
    """The named stages; FIRST holds shell lines to run before them (alone, they are the whole test)."""
    text = (tree / "scripts" / "airgap" / "validate.sh").read_text()
    sourced = text[:text.index("enforce_product_rules\n")]
    settings = re.findall(r"(?m)^resolve_(?!observability\n).*\n", text[:text.index('echo "==> 2. ')])
    lines = [text[text.index(start):text.index(end)] for start, end in (_STAGES[name] for name in stages)]
    (tree / "scripts" / "airgap" / "part.sh").write_text("".join([sourced, *settings, "KC=kubectl\n", first, *lines]))
    return _run(tree, env, script="part.sh")


def _summary(tree, env, first=""):
    return _stage(tree, env, "summary", first=first + "resolve_observability\n")


def _live_stage(tree, env, *stages, first=""):
    return _stage(tree, {"AIRGAP_DRYRUN": "0", **env}, *stages, first=first)


def _dry_then_live(tree, env, live_env):
    """One dry and one live run of the whole script, and what each asked the cluster and Helm."""
    for name in ("skopeo", "oc"):
        write_stub(tree / "bin" / name, RECORDING_TOOL)
    scratch, calls, helm = tree / "tmp", tree / "tool.log", tree / "helm.log"
    scratch.mkdir()
    runs = {}
    for name, extra in (("dry", {}), ("live", {"AIRGAP_DRYRUN": "0", **live_env})):
        for log in (calls, helm):
            log.write_text("")
        done = _run(tree, {**env, "TOOL_LOG": str(calls), "HELM_LOG": str(helm), "TMPDIR": str(scratch), **extra})
        assert done.returncode == 0, (name, done.stderr)
        runs[name] = SimpleNamespace(out=done.stdout, err=done.stderr, calls=calls.read_text().splitlines(),
                                     helm=helm.read_text().splitlines(), left=[*scratch.iterdir(), *tree.glob("dist")])
    return SimpleNamespace(tree=tree, **runs)


# Every optional part's Secrets, named while the part is off.
_NAMED_WHILE_OFF = {
    "FEEDBACK_SECRET": "fb-secret", "SPLUNK_GATEWAY_SECRET": "splunk-gw", "GITLAB_GATEWAY_SECRET": "gitlab-gw",
    "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit",
    "TOOL_RESEARCH_AUDIT_SECRET_KEY": "tag-key",
}


@pytest.fixture(scope="module")
def plain(tmp_path_factory):
    """The default configuration; live, the Secrets of the parts that are off are named. Its tests only read."""
    return _dry_then_live(_validate_tree(tmp_path_factory.mktemp("plain")), {}, _NAMED_WHILE_OFF)


@pytest.fixture(scope="module")
def everything(tmp_path_factory):
    """Every optional part on; live, by a namespace admin, who may read nothing cluster-wide. Its tests only read."""
    tree = _validate_tree(tmp_path_factory.mktemp("everything"))
    return _dry_then_live(tree, {
        **_splunk_on(tree, indexes=("idx_a",)), **_gitlab_on(tree), **_ZOS_ON, **_TOOLS_ON,
        "TOOL_RESEARCH_SPLUNK_SMF30": ("index=idx_a,sourcetype=st:a,retention_days=30,job=F2,step=F2,procstep=F2,program=F2,"
                                       "completion=F2,abend=F2,subtype=F2"),
        "FEEDBACK_ENABLED": "true", "FEEDBACK_SECRET": "fb-secret",
        "GATEWAY_API_KEY_SECRET_KEY": "shared-key", "TOOL_RESEARCH_TOOLS": "dataset_read,manuals_search,read_file,read_job_log",
        "TOOL_RESEARCH_SPLUNK_SECRET": "tools-splunk", "TOOL_RESEARCH_GITLAB_SECRET": "tools-gitlab",
        "METRICS_ENABLED": "true", "RESEARCH_MODE_ENABLED": "true", "RERANK_ENDPOINT_ORDER": "rerank_first",
        # Two more spellings of the one boolean parser (model_config.parse_strict_bool).
        "CONTEXTUAL_EMBED_ENABLED": "YES", "LLM_STREAM": "no",
        "CONTEXT_LLM_BASE_URL": "http://llm:8000/v1", "CONTEXT_LLM_MODEL": "m",
    }, _fails("cluster-info", "get storageclass", "get scc", "get namespace", text=FORBIDDEN))


def test_validate_clean_exits_zero(plain):
    """Dry, nothing reaches the cluster or the registry: deploy's release is rendered and linted here, in a
    directory that is gone afterwards; dist/ is never created, live neither."""
    out = plain.dry.out
    assert "SUCCESS: Pre-flight validation passed (dry-run mode)." in out
    assert "Collection policy: S=1 RF=1 W=1" in out
    assert "Tracing:           ON (bundled OpenObserve)" in out
    assert "Trace backend:     OpenObserve (bundled)" in out
    assert "jaeger" not in out.lower()
    assert "EMBED_MODEL_REVISION: rev-1" in out
    assert "Qdrant key separation verified (agent read-only, ingest write)" in out
    assert "airgap:deploy preflight: render and static checks" in out
    assert plain.dry.calls == []
    verbs = {line for line in plain.dry.helm if line in ("version", "lint", "template", "upgrade", "install", "uninstall", "rollback")}
    assert verbs == {"version", "lint", "template"}
    assert plain.dry.left == plain.live.left == []
    assert "SUCCESS: Pre-flight validation passed cleanly." in plain.live.out
    assert "OpenShift cluster detected" in plain.live.out
    assert "fresh install" in plain.live.out


def test_validate_says_of_each_optional_part_that_it_is_off_and_reads_no_secret_of_it(plain):
    for run in (plain.dry, plain.live):
        for line in ("Feedback service:  off (FEEDBACK_ENABLED=false)", "Splunk gateway:    off (SPLUNK_GATEWAY_ENABLED=false)",
                     "GitLab gateway:    off (GITLAB_GATEWAY_ENABLED=false)", "z/OS reads:        off (ZOS_READ_ENABLED=false)"):
            assert line in run.out
        assert "Tool research:" not in run.out and "Open WebUI pin" not in run.out
    read = {call.split("get secret ")[1].split()[0] for call in plain.live.calls if "get secret " in call}
    assert read == {"openobserve-credentials", "rag-agent-oauth-cookie", "-l"}, "by name, and Helm's own by label"


RECORDING_TOOL = "#!/bin/sh\nprintf '%s\\n' \"$0 $*\" >> \"$TOOL_LOG\"\nexit 0\n"


@pytest.mark.parametrize(("value", "dry"), [
    ("true", 1), ("TRUE", 1), ("yes", 1), ("Yes", 1),
    ("false", 0),  # the false word; every live test here runs with 0
    ("no", 0),     # the no word
])
def test_each_dryrun_spelling_means_a_dry_run_or_a_live_one(tree, value, dry):
    r = _stage(tree, {"AIRGAP_DRYRUN": value}, first='echo "$AIRGAP_DRYRUN"\n')
    assert (r.returncode, r.stdout) == (0, f"{dry}\n"), r.stderr


@pytest.mark.parametrize("value", [
    " 1",     # a leading blank
    "1 ",     # a trailing blank (a trim before the match passes every other case)
    "1\n",    # a trailing newline
    "on",     # a word outside the accepted list
    "y",      # a one-letter form of an accepted word
    "maybe",  # another word outside the list (an added alternative passes the other cases)
    "tru",    # a prefix of an accepted word
])
def test_unknown_dryrun_values_are_refused_before_any_stage(tree, value):
    for name in ("skopeo", "helm", "kubectl", "oc"):
        write_stub(tree / "bin" / name, RECORDING_TOOL)
    log = tree / "tool.log"
    r = _run(tree, {"AIRGAP_DRYRUN": value, "TOOL_LOG": str(log)})
    assert r.returncode != 0
    assert "AIRGAP_DRYRUN must be" in r.stderr
    assert not log.exists(), "a refused flag must not run any stage"


# Each case is the only validate-level test of its own fixed refusal; mapper rows with a
# test_map_values.py owner are not repeated here.
@pytest.mark.parametrize("extra_env,exit_code,messages", [
    pytest.param({'QDRANT_REPLICATION_FACTOR': None}, 1, ('collection distribution policy is incomplete', 'QDRANT_REPLICATION_FACTOR'),
                 id='validate_partial_policy_fails_closed'),
    pytest.param({'QDRANT_SHARD_NUMBER': '6', 'QDRANT_REPLICATION_FACTOR': '2', 'QDRANT_WRITE_CONSISTENCY_FACTOR': '3'}, 1, ('exceeds',),
                 id='validate_write_above_replication_fails_closed'),
    pytest.param({'OTEL_EXPORTER_OTLP_ENDPOINT': 'jaeger:4318'}, None, ('must be http(s) or off',),
                 id='validate_tracing_bad_endpoint_fails_closed'),
    pytest.param({'INTERNAL_REGISTRY': None, 'STORAGE_CLASS': None, 'EMBED_MODEL_REVISION': None}, None, ('INTERNAL_REGISTRY', 'STORAGE_CLASS', 'EMBED_MODEL_REVISION', 'required variables unset'),
                 id='validate_lists_all_missing_vars_at_once'),
    pytest.param({'INTERNAL_REGISTRY': None, 'REGISTRY_INTERNAL': 'old.example:5000'}, None, ('REGISTRY_INTERNAL (retired in 547d04d)', 'set INTERNAL_REGISTRY'),
                 id='validate_removed_registry_alias_is_refused'),
    pytest.param({'STORAGE_CLASS': 'nfs-client'}, None, ('looks like NFS',),
                 id='validate_nfs_storage_refused'),
    pytest.param({'DENSE_DIM': 'not-a-number'}, None, ('DENSE_DIM must be a positive integer',),
                 id='validate_dense_dim_non_integer_refused'),
    pytest.param({'DENSE_DIM': '0'}, None, ('DENSE_DIM must be greater than 0',),
                 id='validate_dense_dim_zero_refused'),
    pytest.param({'EMBED_MODEL_REVISION': '   '}, None, ('EMBED_MODEL_REVISION must be a non-blank',),
                 id='validate_whitespace_embed_revision_fails'),
    pytest.param({'RERANK_ENDPOINT_ORDER': 'bogus'}, None, ('RERANK_ENDPOINT_ORDER must be score_first or rerank_first',),
                 id='validate_rerank_endpoint_order_bad_value_refused'),
    pytest.param({'EMBED_BASE_URL': 'ftp://vllm:8000'}, None, ('EMBED_BASE_URL must begin with http:// or https://',),
                 id='validate_embed_url_bad_scheme_refused'),
    pytest.param({'GATEWAY_API_KEY_SECRET': 'Bad_Name!'}, None, ('GATEWAY_API_KEY_SECRET must be a DNS-subdomain name',),
                 id='validate_gateway_secret_bad_name_fails_closed'),
    pytest.param({'GATEWAY_BASE_URL': 'sample-api/v1'}, None, ('GATEWAY_BASE_URL must begin with http:// or https://',),
                 id='shared_gateway_invalid_url_refuses'),
    pytest.param({'CALLER_MODEL_KEYS_ENABLED': 'true', 'LLM_MODEL_REASONING': 'm', 'GATEWAY_BASE_URL': 'http://sample-api/v1'}, None,
                 ('CALLER_MODEL_KEYS_ENABLED=true needs an https:// LLM_BASE_URL (or GATEWAY_BASE_URL)',),
                 id='callers_model_keys_refuse_a_plain_shared_gateway'),
    pytest.param({'AGENT_ROUTE': 'maybe'}, None, ('AGENT_ROUTE (retired in ',),
                 id='validate_retired_route_key_refused_even_in_dryrun'),
    pytest.param({'AGENT_NETWORK_POLICY': 'maybe'}, None, ('AGENT_NETWORK_POLICY must be true/false',),
                 id='validate_network_policy_invalid_boolean_refused'),
    pytest.param({'AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES': 'ok, spaced'}, None,
                 ('AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES must be comma-separated namespace names',),
                 id='validate_network_policy_namespace_list_strict'),
    pytest.param({'FEEDBACK_ENABLED': 'true', 'FEEDBACK_SECRET': 'fb', 'AGENT_NETWORK_POLICY': 'false'}, None,
                 ('FEEDBACK_ENABLED=true requires AGENT_NETWORK_POLICY to be enabled',),
                 id='validate_feedback_needs_the_network_policy'),
    pytest.param({'FEEDBACK_ENABLED': 'true', 'FEEDBACK_SECRET': 'fb', 'FEEDBACK_RETENTION_DAYS': '0'}, None,
                 ('FEEDBACK_RETENTION_DAYS must be an integer from 1 to 3650',),
                 id='validate_feedback_retention_bounds'),
    pytest.param({'FEEDBACK_ENABLED': 'true', 'FEEDBACK_SECRET': 'fb', 'FEEDBACK_STORAGE_SIZE': 'big'}, None,
                 ('FEEDBACK_STORAGE_SIZE must be a quantity',),
                 id='validate_feedback_storage_quantity'),
    pytest.param({'FEEDBACK_ENABLED': 'true', 'FEEDBACK_SECRET': 'Bad_Name!'}, None,
                 ('FEEDBACK_SECRET must be a DNS-subdomain',),
                 id='validate_feedback_secret_name_fails_closed'),
])
def test_invalid_configuration_fails_closed(tree, extra_env, exit_code, messages):
    result = _run(tree, extra_env)
    assert result.returncode != 0 if exit_code is None else result.returncode == exit_code, result.stderr
    for message in messages:
        assert message in result.stderr


@pytest.mark.parametrize(("template", "downgrade", "needle"), [
    ("_agent-env.tpl", False, "read-only-api-key"),
    # Ingest owns corpus mutation, so read-only must fail too.
    ("ingest-job.yaml", True, "to api-key"),
    ("ingest-job.yaml", False, "read-only"),
], ids=["agent-write-key", "ingest-readonly", "ingest-copresent-readonly"])
def test_validate_qdrant_key_role_fails_closed(tree, template, downgrade, needle):
    overlay = tree / "charts/rosetta/templates" / template
    text = overlay.read_text()
    if downgrade:
        lines = ["key: read-only-api-key" if line.strip() == "key: api-key" else line
                 for line in text.splitlines()]
        overlay.write_text("\n".join(lines) + "\n")
    elif template == "_agent-env.tpl":
        overlay.write_text(text.replace("key: read-only-api-key", "key: api-key"))
    else:
        anchor = "key: api-key\n"
        assert anchor in text
        overlay.write_text(text.replace(anchor, anchor + (
            "            - name: QDRANT_READ_API_KEY\n"
            "              valueFrom:\n"
            "                secretKeyRef:\n"
            "                  key: read-only-api-key\n"
            "                  name: __QDRANT_RELEASE__-apikey\n")))
    r = _stage(tree, {}, "key roles")
    assert r.returncode != 0
    assert needle in r.stderr


@pytest.mark.parametrize(("endpoint", "line"), [
    ("off", "Trace backend:     not deployed"),
    ("http://collector.platform:4318", "Tracing:           ON (http://collector.platform:4318)"),
], ids=["off", "collector"])
def test_validate_tracing_off_deploys_no_trace_backend_and_explicit_collector_passes_through(tree, endpoint, line):
    r = _summary(tree, {"OTEL_EXPORTER_OTLP_ENDPOINT": endpoint})
    assert r.returncode == 0, r.stderr
    assert line in r.stdout


def test_validate_optional_model_url_bad_scheme_refused(tree):
    r = _run(tree, {"LLM_BASE_URL": "gateway.internal:4000/v1"})
    assert r.returncode != 0
    assert "LLM_BASE_URL must begin with http:// or https://" in r.stderr


def test_validate_missing_skopeo_fails(tree):
    os.remove(tree / "bin" / "skopeo")
    symlink_tools(tree, ("sh", "dirname", "awk", "sed", "head", "ls", "python3"))
    r = _run(tree, {"PATH": str(tree / "bin")})
    assert r.returncode != 0
    assert "skopeo is required" in r.stderr


POISON_ENV_FILE = """\
INTERNAL_REGISTRY=wrong.invalid:5000
NAMESPACE=file-ns
STORAGE_CLASS=nfs-client
EMBED_MODEL=file-model
EMBED_MODEL_REVISION=file-rev-should-lose
DENSE_DIM=not-a-number
EMBED_BASE_URL=ftp://file-vllm:8000
GATEWAY_API_KEY_SECRET=file-secret-should-lose
"""

VALID_ENV_FILE = """\
INTERNAL_REGISTRY=reg.internal:5000
NAMESPACE=mainframe-rag
STORAGE_CLASS=standard
EMBED_MODEL=ibm-granite/granite-embedding-125m-english
EMBED_MODEL_REVISION=file-rev-1
DENSE_DIM=768
EMBED_BASE_URL=http://vllm:8000/v1
"""


def _write_env_file(tree, content):
    p = tree / "case.env"
    p.write_text(content)
    return str(p)


def _write_empty_env_file(tree):
    p = tree / "empty.env"
    p.write_text("")
    return str(p)


def test_explicit_env_beats_env_file(tree):
    # The file's NFS class, non-http URL and non-integer dim would each fail, so exit 0 proves
    # the environment won those keys; the secret name and revision are valid either way, so
    # their winners are pinned by echo. It wins over the file's settings preset too.
    r = _run(
        tree,
        {
            "AIRGAP_ENV": _write_env_file(tree, POISON_ENV_FILE + "SETTINGS_PRESET=recommended\n"),
            "GATEWAY_API_KEY_SECRET": "explicit-secret",
            "ANSWER_NEAR_TOKENS": "3000",
        },
    )
    assert r.returncode == 0, r.stderr
    assert "SUCCESS: Pre-flight validation passed (dry-run mode)." in r.stdout
    assert "GATEWAY_API_KEY_SECRET: explicit-secret" in r.stdout
    assert "\n    Preset recommended: 5 keys, 1 overridden (ANSWER_NEAR_TOKENS)\n" in r.stdout
    assert "file-secret-should-lose" not in r.stdout
    assert "file-rev-should-lose" not in r.stdout


def test_env_file_feeds_unset_and_empty_vars_from_path_with_spaces(tree):
    # Empty is unset everywhere (${VAR:-} idiom), so the file feeds those keys
    # too; the selected path contains spaces.
    spaced = tree / "my env" / "poc file.env"
    spaced.parent.mkdir(parents=True, exist_ok=True)
    spaced.write_text(VALID_ENV_FILE)
    keys = [line.split("=")[0] for line in VALID_ENV_FILE.splitlines()]
    r = _stage(tree, {**dict.fromkeys(keys), "AIRGAP_ENV": str(spaced), "INTERNAL_REGISTRY": ""},
               first="".join(f'echo "{key}=${key}"\n' for key in keys))
    assert (r.returncode, r.stdout) == (0, VALID_ENV_FILE), r.stderr


RECORD_STUB = "#!/bin/sh\necho \"$0\" >> \"$STUB_SENTINEL\"\nexit 0\n"


def _run_with_recording_stubs(tree, extra_env):
    """Replace tool stubs with sentinel-recording ones: any external command
    (registry/Helm/cluster mutation vector) leaves a trace to assert against."""
    sentinel = tree / "stub-calls.log"
    if sentinel.exists():
        sentinel.unlink()
    for name in ("skopeo", "helm", "kubectl", "oc"):
        write_stub(tree / "bin" / name, RECORD_STUB)
    env = {"STUB_SENTINEL": str(sentinel)}
    env.update(extra_env)
    r = _run(tree, env)
    calls = sentinel.read_text().split() if sentinel.exists() else []
    return r, calls


def test_missing_explicit_env_file_fails_before_any_tool(tree):
    # A typo'd selection must fail even when every other
    # required variable is valid — never silently become env-only.
    missing = str(tree / "poc-478-missing.env")
    assert not os.path.exists(missing)
    r, calls = _run_with_recording_stubs(tree, {"AIRGAP_ENV": missing})
    assert r.returncode != 0, r.stdout
    assert f"AIRGAP_ENV selects '{missing}'" in r.stderr
    assert "not a readable regular file" in r.stderr
    assert calls == [], f"loader refusal must precede every external command: {calls}"
    # The diagnostic names the path only — no config values leak.
    assert "reg.internal:5000" not in r.stderr


def test_taskfiles_do_not_load_airgap_env():
    # A Taskfile `dotenv:` loading airgap.env would override explicit caller values with
    # stale file values; scripts source the file themselves (common.sh OPERATOR_ENV_KEYS).
    taskfiles = [REPO / "Taskfile.yml", *sorted((REPO / "taskfiles").glob("*.yml"))]
    assert len(taskfiles) >= 7, [p.name for p in taskfiles]
    offenders = [p for p in taskfiles
                 if any("dotenv" in ln
                        for ln in p.read_text(encoding="utf-8").splitlines()
                        if not ln.lstrip().startswith("#"))]
    assert offenders == [], (
        "no Taskfile may load operator configuration via dotenv: "
        f"{[p.name for p in offenders]}"
    )


# ------------------------------------------------------- gateway keys (LiteLLM)


def test_validate_refuses_plaintext_gateway_key_in_env_file(tree):
    # Every per-leg key name is refused; a key in the env file would travel on
    # sneakernet media instead of the cluster Secret reference.
    for var in ("LLM_API_KEY", "EMBED_API_KEY", "RERANK_API_KEY", "CONTEXT_LLM_API_KEY"):
        r = _run(tree, {"AIRGAP_ENV": _write_env_file(tree, f"{var}=sk-plaintext-must-die\n")})
        assert r.returncode != 0, var
        assert "plaintext gateway virtual key" in r.stderr, var
        assert "sk-plaintext-must-die" not in r.stdout + r.stderr


@pytest.mark.parametrize("line", [
    "export LLM_API_KEY=sk-plaintext-must-die",
    "readonly LLM_API_KEY=sk-plaintext-must-die",
    "declare -x LLM_API_KEY=sk-plaintext-must-die",
    "typeset -x LLM_API_KEY=sk-plaintext-must-die",
    "export -- LLM_API_KEY=sk-plaintext-must-die",
    "X=1; export LLM_API_KEY=sk-plaintext-must-die",
    "export OTHER=1 LLM_API_KEY=sk-plaintext-must-die",
    "export LLM_API_KEY='sk-plaintext-must-die'",
    "eval 'LLM_API_KEY=sk-plaintext-must-die'",
], ids=["export", "readonly", "declare", "typeset", "dashdash", "chained", "multi", "quoted", "eval"])
def test_validate_refuses_plaintext_gateway_key_under_any_shell_syntax(tree, line):
    """Whatever else is wrong with the line, the refusal says first that a key stands in the file."""
    r = _run(tree, {"AIRGAP_ENV": _write_env_file(tree, f"{line}\n")})
    assert r.returncode != 0
    assert "plaintext gateway virtual key" in r.stderr
    assert "sk-plaintext-must-die" not in r.stdout + r.stderr


def test_validate_allows_empty_and_commented_gateway_keys(tree):
    r = _stage(tree, {"AIRGAP_ENV": _write_env_file(tree, "LLM_API_KEY=\n#EMBED_API_KEY=sk-commented\n")}, first="refuse_unknown_keys\n")
    assert r.returncode == 0, r.stderr


def test_validate_pull_secret_bad_name_fails_closed(tree):
    # Same gate as the gateway secret name: sed-active chars (&, |) would
    # silently rewrite the manifest via wire_pull_secret / Helm --set.
    r = _run(tree, {"PULL_SECRET": "a&b"})
    assert r.returncode != 0
    assert "PULL_SECRET must be a DNS-subdomain name" in r.stderr


@pytest.mark.parametrize(("fails", "needle"), [
    ("get secret", "Secret 'gateway-api-keys' not found"),
    # deploy reads the Secret's keys before it creates anything, so a
    # missing namespace is refused here too.
    ("get namespace", "does not exist: airgap:deploy reads Secret 'gateway-api-keys' there"),
], ids=["secret-missing", "namespace-missing"])
def test_validate_live_refuses_a_gateway_secret_that_is_not_there(tree, fails, needle):
    r = _live_stage(tree, {"GATEWAY_API_KEY_SECRET": "gateway-api-keys", **_fails(fails)}, "cluster")
    assert r.returncode == 1
    assert needle in r.stderr


def _git_checkout(tree, manifest_sha):
    """Make the tree a git checkout at a HEAD other than the packed manifest (the
    IMAGE_SHA-only bypass shape); returns the checkout HEAD."""
    import subprocess

    subprocess.run(["git", "init", "-b", "main"], cwd=tree, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tree, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tree, check=True)
    subprocess.run(["git", "add", "."], cwd=tree, check=True)
    subprocess.run(["git", "commit", "-m", "stale checkout"], cwd=tree, check=True, capture_output=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tree, text=True).strip()
    assert head != manifest_sha
    dist = tree / "dist"
    dist.mkdir(exist_ok=True)
    write_signed_manifest(dist, f"sha: {manifest_sha}\n")
    return head


def test_validate_live_refuses_image_sha_only_bypass(tree):
    """HEAD=A, dist/MANIFEST from B, IMAGE_SHA=B: fail before any mutation; the operator
    setting alone never establishes which code executes."""
    _git_checkout(tree, IMAGE_SHA)
    r = _live_stage(tree, {}, "manifest")
    assert r.returncode != 0
    assert "executing checkout HEAD" in r.stderr
    assert "overriding IMAGE_SHA alone" in r.stderr


def test_validate_live_matching_checkout_passes_manifest_section(tree):
    import subprocess

    dist = tree / "dist"
    dist.mkdir(exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=tree, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tree, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tree, check=True)
    subprocess.run(["git", "add", "."], cwd=tree, check=True)
    subprocess.run(["git", "commit", "-m", "approved checkout"], cwd=tree, check=True, capture_output=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tree, text=True).strip()
    # A packed MANIFEST binds the vendored chart bytes (deploy's preflight).
    chart_sha = hashlib.sha256(next((tree / "charts").glob("qdrant-*.tgz")).read_bytes()).hexdigest()
    write_signed_manifest(dist, f"sha: {head}\nchart_sha256: {chart_sha}\n")
    r = _run(tree, {"AIRGAP_DRYRUN": "0", "IMAGE_SHA": head})
    assert r.returncode == 0, r.stderr
    assert "Verified matching MANIFEST" in r.stdout
    assert "verified against packed MANIFEST" in r.stdout


@pytest.mark.parametrize(("manifest", "shown"), [
    (f"sha: {IMAGE_SHA}\n", None),
    (f"sha: {IMAGE_SHA} x\n", ""),
    (f"sha:  {IMAGE_SHA}\n", ""),
    (f"sha: {IMAGE_SHA}\nnote\n", ""),
    (f"sha: {IMAGE_SHA}\nnote: a\x0cjunk\n", ""),
    ("sha: " + "c" * 40 + "\n", "c" * 40),
], ids=["as-written", "sha-then-a-word", "sha-two-spaces", "line-without-separator", "value-form-feed-then-text",
        "another-commit"])
def test_validate_preview_reads_the_packed_sha_through_the_release_reader(tree, manifest, shown):
    """The dry-run compares IMAGE_SHA with the packed sha: a MANIFEST the reader refuses names none."""
    (tree / "dist").mkdir(exist_ok=True)
    (tree / "dist" / "MANIFEST.txt").write_text(manifest)
    r = _stage(tree, {}, "manifest")
    if shown is None:
        assert r.returncode == 0, r.stderr
        assert f"    Verified matching MANIFEST at dist/MANIFEST.txt ({IMAGE_SHA})\n" in r.stdout
    else:
        assert r.returncode == 1
        assert r.stderr.endswith(f"FAIL: IMAGE_SHA={IMAGE_SHA} does not match packed MANIFEST sha ({shown})\n")


# The connected opt-out: accepted only with CI_REHEARSAL=1.
_OPT_OUT = {"AIRGAP_UNVERIFIED_CHECKOUT": "1", "CI_REHEARSAL": "1"}

# Fixed refusal messages of the verified-release guard, whole.
_NO_MANIFEST = ("FAIL: checkout is not a verified signed release (no packed MANIFEST) — run from the "
                "checkout that bootstrap.sh creates from the signed bundle, with SNEAKERNET_TRUSTED_PUB set; "
                "only a connected developer or CI lane may set AIRGAP_UNVERIFIED_CHECKOUT=1 with "
                "CI_REHEARSAL=1 instead\n")
_NO_ANCHOR = ("FAIL: no release trust anchor is configured for the bundle's origin (upstream) — set "
              "SNEAKERNET_TRUSTED_PUB to the upstream release signing public key obtained out of band "
              "(docs/release-verification.md); trust on first use never establishes a release\n")
_OPT_OUT_REFUSED = ("FAIL: AIRGAP_UNVERIFIED_CHECKOUT=1 is refused without CI_REHEARSAL=1 in the process "
                    "environment — the unverified-checkout opt-out is for connected development and the "
                    "connected CI and Kind lanes only, never the air gap; run from a verified signed release "
                    "instead\n")
_UNREADABLE_ANCHOR = ("FAIL: release trust anchor SNEAKERNET_TRUSTED_PUB is not a readable file — point it "
                      "at the release signing public key obtained out of band (docs/release-verification.md)\n")
_BAD_SIGNATURE = ("FAIL: SHA256SUMS signature verification failed for the packed MANIFEST — do not trust "
                  "this bundle; rerun bootstrap.sh from the signed bundle\n")
_FOREIGN_KEY = ("FAIL: bundle pubkey does not match SNEAKERNET_TRUSTED_PUB, the release trust anchor for "
                "the bundle's origin (upstream) — untrusted bundle; use the signed release bundle or fix the "
                "anchor\n")
_HEAD_DIFFERS = ("FAIL: executing checkout HEAD does not match the packed MANIFEST sha — run from the approved "
                 "bundle checkout (git rev-parse HEAD and the MANIFEST sha: line must agree); overriding "
                 "IMAGE_SHA alone never changes which code executes\n")
_TRACKED_CHANGE = ("FAIL: executing checkout has tracked changes against the packed MANIFEST sha — restore "
                   "them (git diff HEAD lists them; operator settings belong in the untracked airgap.env) "
                   "before running a release\n")
_HIDDEN_CHANGE = ("FAIL: executing checkout hides tracked files from change detection (assume-unchanged, "
                  "skip-worktree or sparse checkout) — clear the flags (git update-index "
                  "--no-assume-unchanged / --no-skip-worktree; git ls-files -v marks them) before running "
                  "a release\n")


def _guard_probe(tree):
    probe = tree / "scripts" / "airgap" / "probe-guard.sh"
    probe.write_text(
        '#!/bin/sh\n. "$(dirname -- "$0")/common.sh"\n'
        "MANIFEST=\"$GUARD_MANIFEST\"\n"
        "check_checkout_sha\n"
    )
    return probe


def _guard_run(tree, manifest_rel, extra_env=None):
    """Run the real guard. The release trust anchor is configured
    unless the caller overrides it; a None value removes a key."""
    import subprocess

    from tests.helpers_airgap import release_anchor

    env = {"PATH": system_path(), "GUARD_MANIFEST": manifest_rel,
           "SNEAKERNET_TRUSTED_PUB": str(release_anchor())}
    for key, value in (extra_env or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return subprocess.run(
        ["sh", str(_guard_probe(tree))], capture_output=True, text=True,
        env=env, cwd=tree, check=False,
    )


def _guard_tree(tree, *, commit=False):
    """A tree that runs the real common.sh guard against dist/MANIFEST.txt."""
    (tree / "scripts" / "airgap").mkdir(parents=True, exist_ok=True)
    for name in ("common.sh", "env_file.py", "release_facts.py"):  # the guard asks the release reader
        shutil.copy(REPO / "scripts" / "airgap" / name, tree / "scripts" / "airgap" / name)
    (tree / "dist").mkdir(exist_ok=True)
    write_signed_manifest(tree / "dist", f"sha: {IMAGE_SHA}\n")
    if commit:
        (tree / "marker.txt").write_text("stale\n")
        _git(tree, "init", "-b", "main")
        _git(tree, "config", "user.name", "Test")
        _git(tree, "config", "user.email", "test@example.com")
        _git(tree, "add", ".")
        _git(tree, "commit", "-m", "stale")
    return tree


def test_checkout_guard_dryrun_keeps_the_notice_with_a_mismatched_checkout(tree, third_key):
    """Preview applies nothing, so dry-run stays notice-only where nothing of a release holds: another commit, an
    edited and a hidden file, a foreign signature, no readable anchor, an opt-out that the real run refuses."""
    _guard_tree(tree, commit=True)
    (tree / "marker.txt").write_text("edited\n")
    _git(tree, "update-index", "--assume-unchanged", "scripts/airgap/common.sh")
    write_signed_manifest(tree / "dist", f"sha: {IMAGE_SHA}\n", key=third_key)
    r = _guard_run(tree, "dist/MANIFEST.txt", {"AIRGAP_DRYRUN": "1", "AIRGAP_UNVERIFIED_CHECKOUT": "1",
                                               "SNEAKERNET_TRUSTED_PUB": str(tree / "none.pub")})
    assert r.returncode == 0, r.stderr
    assert r.stderr == "Notice: dry-run — checkout not release-verified\n"
    # Connected development (no reachable MANIFEST, no bundle evidence) needs
    # the explicit opt-out; the plain run is refused.
    shutil.rmtree(tree / "dist")
    assert _guard_run(tree, "dist/MANIFEST.txt").returncode != 0
    dev = _guard_run(tree, "dist/MANIFEST.txt", _OPT_OUT)
    assert dev.returncode == 0
    assert "not release-verified" in dev.stderr


def test_checkout_guard_refuses_unresolved_checkout_when_manifest_is_packed(tree):
    """A packed MANIFEST claims a release: an unresolvable checkout (no .git, no usable git)
    must not run live just because IMAGE_SHA names the packed SHA. Dry-run stays notice-only."""
    _guard_tree(tree)
    r = _guard_run(tree, "dist/MANIFEST.txt")
    assert r.returncode != 0
    assert "cannot be resolved" in r.stderr
    assert "overriding IMAGE_SHA alone" in r.stderr
    dry = _guard_run(tree, "dist/MANIFEST.txt", {"AIRGAP_DRYRUN": "1"})
    assert dry.returncode == 0
    assert "not release-verified" in dry.stderr


def test_checkout_guard_refuses_release_evidence_without_manifest(tree):
    """dist/SHA256SUMS is bundle evidence: removing MANIFEST.txt and overriding IMAGE_SHA must
    not downgrade to the connected notice. Without evidence the notice needs the opt-out,
    which never waives evidence."""
    (tree / "scripts" / "airgap").mkdir(parents=True, exist_ok=True)
    for name in ("common.sh", "env_file.py", "release_facts.py"):  # the guard asks the release reader
        shutil.copy(REPO / "scripts" / "airgap" / name, tree / "scripts" / "airgap" / name)
    (tree / "dist").mkdir(exist_ok=True)
    dev = _guard_run(tree, "dist/MANIFEST.txt", _OPT_OUT)
    assert dev.returncode == 0 and "not release-verified" in dev.stderr
    (tree / "dist" / "SHA256SUMS").write_text("")
    for extra in (None, _OPT_OUT):
        r = _guard_run(tree, "dist/MANIFEST.txt", extra)
        assert r.returncode != 0
        assert "bundle evidence" in r.stderr
    dry = _guard_run(tree, "dist/MANIFEST.txt", {"AIRGAP_DRYRUN": "1"})
    assert dry.returncode == 0


def _git(cwd, *args):
    import subprocess

    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _make_approved(root):
    """A real git checkout whose HEAD equals the packed MANIFEST sha, with
    tracked executable and chart content and a signed MANIFEST in dist/."""
    (root / "scripts" / "airgap").mkdir(parents=True)
    for name in ("common.sh", "env_file.py", "release_facts.py"):  # the guard asks the release reader
        shutil.copy(REPO / "scripts" / "airgap" / name, root / "scripts" / "airgap" / name)
    (root / "charts").mkdir()
    (root / "charts" / "values.yaml").write_text("replicas: 1\n")
    (root / "Taskfile.yml").write_text("version: '3'\n")
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "approved release")
    write_signed_manifest(root / "dist", f"sha: {_git(root, 'rev-parse', 'HEAD')}\n")
    return root


@pytest.fixture(scope="module")
def _release_checkout(tmp_path_factory):
    return _make_approved(tmp_path_factory.mktemp("release"))


@pytest.fixture
def approved(tmp_path, _release_checkout):
    checkout = tmp_path / "release"  # what a test puts beside it stays its own
    shutil.copytree(_release_checkout, checkout, symlinks=True)
    _git(checkout, "update-index", "-q", "--refresh")  # as in a checkout: the index knows the files on disk
    return checkout


def _approved_run(tree):
    return _guard_run(tree, "dist/MANIFEST.txt")


def test_checkout_guard_allows_untracked_operator_files(approved):
    clean = _approved_run(approved)
    assert clean.returncode == 0, clean.stderr
    assert clean.stderr == "" and clean.stdout == ""
    (approved / "airgap.env").write_text("INTERNAL_REGISTRY=site.internal\n")
    (approved / "dist" / "retained-evidence.txt").write_text("x")
    (approved / "scratch-output.yaml").write_text("rendered: true\n")
    r = _approved_run(approved)
    assert r.returncode == 0, r.stderr
    assert r.stderr == ""


def test_checkout_guard_refuses_tracked_edit_at_matching_head(approved):
    """Equal HEAD is not enough: an edited tracked file is refused; the refusal names no file
    and echoes no content."""
    path = "scripts/airgap/common.sh"
    with (approved / path).open("a") as fh:
        fh.write("\n# SECRET-EDIT-MARKER\n")
    _git(approved, "add", path)
    r = _approved_run(approved)
    assert r.returncode != 0
    assert "tracked changes against the packed MANIFEST sha" in r.stderr
    assert "SECRET-EDIT-MARKER" not in r.stdout + r.stderr
    assert path not in r.stderr


def test_checkout_guard_next_run_passes_after_reverting_edit(approved):
    path = approved / "scripts" / "airgap" / "common.sh"
    original = path.read_text()
    path.write_text(original + "\n# local edit\n")
    _git(approved, "add", "scripts/airgap/common.sh")
    refused = _approved_run(approved)
    assert refused.returncode != 0
    # The guard did not touch the operator's staged edit.
    assert "# local edit" in path.read_text()
    assert _git(approved, "diff", "--cached", "--name-only") == "scripts/airgap/common.sh"
    _git(approved, "reset", "-q", "HEAD", "--", "scripts/airgap/common.sh")
    _git(approved, "checkout", "--", "scripts/airgap/common.sh")
    again = _approved_run(approved)
    assert again.returncode == 0, again.stderr
    assert again.stderr == ""


def test_checkout_guard_works_in_git_file_worktree(approved):
    wt = approved.parent / "linked-wt"
    _git(approved, "worktree", "add", "--detach", str(wt))
    assert (wt / ".git").is_file()
    shutil.copytree(approved / "dist", wt / "dist")
    assert _approved_run(wt).returncode == 0
    (wt / "charts" / "values.yaml").write_text("replicas: 9\n")
    r = _approved_run(wt)
    assert r.returncode != 0
    assert "tracked changes" in r.stderr
    _git(wt, "checkout", "--", "charts/values.yaml")
    assert _approved_run(wt).returncode == 0


def test_checkout_guard_refuses_manifest_without_signed_bundle(approved):
    """Each of the three chain members is required next to dist/MANIFEST.txt."""
    ok = _approved_run(approved)
    assert ok.returncode == 0, ok.stderr
    for member in ("SHA256SUMS.sig", "sneakernet-signing.pub", "SHA256SUMS"):
        saved = (approved / "dist" / member).read_bytes()
        (approved / "dist" / member).unlink()
        r = _approved_run(approved)
        assert r.returncode != 0, member
        assert "not backed by a signed bundle" in r.stderr, member
        (approved / "dist" / member).write_bytes(saved)
    assert _approved_run(approved).returncode == 0


@pytest.mark.parametrize(("tamper", "needle"), [
    ("edited", "does not match its signed checksum entry"),
    ("forged", "signature verification failed"),
    ("twice-listed", "does not match its signed checksum entry"),
], ids=["edited-after-signing", "forged-and-resummed", "listed-twice"])
def test_checkout_guard_refuses_a_broken_signed_manifest(approved, tamper, needle):
    """HEAD still matches, but the signed chain no longer binds the MANIFEST:
    an edit after signing, a consistently rewritten pair without the key, or a
    duplicate sums entry are each refused (the diagnostic echoes no content)."""
    from tests.helpers_airgap import sha256_bytes, sign_sums

    dist = approved / "dist"
    target = dist / "MANIFEST.txt"
    if tamper == "edited":
        target.write_text(target.read_text() + "chart_sha256: " + "0" * 64 + "\n")
    elif tamper == "forged":
        target.write_text(target.read_text() + "note: forged\n")
        (dist / "SHA256SUMS").write_text(f"{sha256_bytes(target.read_bytes())}  MANIFEST.txt\n")
    else:
        digest = sha256_bytes(target.read_bytes())
        (dist / "SHA256SUMS").write_text(f"{digest}  MANIFEST.txt\n" * 2)
        sign_sums(dist, _signing_key())  # validly signed, wrong inventory
    r = _approved_run(approved)
    assert r.returncode != 0
    assert needle in r.stderr
    assert "chart_sha256" not in r.stdout + r.stderr and "forged" not in r.stderr


def _signing_key():
    from tests import helpers_airgap

    return helpers_airgap._MANIFEST_KEY


_NO_SHA = "FAIL: packed MANIFEST names no sha — cannot establish the release; use the signed bundle's MANIFEST.txt\n"
_NOT_ITS_ENTRY = ("FAIL: packed MANIFEST does not match its signed checksum entry (edited, or not listed exactly "
                  "once) — rerun bootstrap.sh from the signed bundle\n")
_ORIGIN_REFUSED = ("FAIL: packed MANIFEST declares its release origin more than once or with an unknown value — "
                   "exactly one line, origin: upstream or origin: gap, is accepted; use the signed bundle's "
                   "MANIFEST.txt\n")


def _sign_approved(approved, manifest, listed="{digest}  MANIFEST.txt\n"):
    """Write the MANIFEST and a checksum list in the given form, signed by the release key."""
    from tests.helpers_airgap import sha256_bytes, sign_sums

    dist = approved / "dist"
    (dist / "MANIFEST.txt").write_bytes(manifest.encode())
    digest = sha256_bytes(manifest.encode())
    (dist / "SHA256SUMS").write_bytes(listed.format(digest=digest, DIGEST=digest.upper()).encode())
    sign_sums(dist, _signing_key())


@pytest.mark.parametrize(("manifest", "line"), [
    ("sha: {head} x\norigin: upstream\n", _NO_SHA),
    ("sha:  {head}\norigin: upstream\n", _NO_SHA),
    ("sha: {head}\norigin: upstream\nnote\n", _ORIGIN_REFUSED),
    ("sha: {head}\norigin: upstream\norigin:x: y\n", _ORIGIN_REFUSED),
    ("sha: {head}\norigin: upstream\nnote: a\rjunk\n", _ORIGIN_REFUSED),
    ("sha: {head}\norigin: upstream\nnote: a\N{LINE SEPARATOR}sha: " + "f" * 40 + "\n", _ORIGIN_REFUSED),
], ids=["sha-then-a-word", "sha-two-spaces", "line-without-separator", "origin-second-colon-line",
        "value-carriage-return-then-text", "value-line-separator-then-sha-line"])
def test_checkout_guard_refuses_a_signed_manifest_the_release_reader_refuses(approved, manifest, line):
    """The chain holds and HEAD is the named commit, but the release reader refuses the file:
    the guard prints the line it already has for that fact."""
    head = _git(approved, "rev-parse", "HEAD")
    _sign_approved(approved, manifest.format(head=head))
    r = _approved_run(approved)
    assert (r.returncode, r.stdout, r.stderr) == (1, "", line)


@pytest.mark.parametrize(("listed", "accepted"), [
    ("{digest}  MANIFEST.txt\n", True),
    # Only the MANIFEST.txt entry decides the chain; the member list is load's to judge.
    ("# checksums\n\n" + "0" * 64 + " *repo.bundle\n{digest}  MANIFEST.txt\n", True),
    ("{digest} MANIFEST.txt\n", False),
    ("{digest}\tMANIFEST.txt\n", False),
    ("{digest}  MANIFEST.txt x\n", False),
    ("{digest}  MANIFEST.txt\r\n", False),
    ("{DIGEST}  MANIFEST.txt\n", False),
    ("{digest} *MANIFEST.txt\n", False),
    ("{digest}  MANIFEST.txt\n" + "0" * 64 + " MANIFEST.txt\n", False),
    ("{digest}  MANIFEST.txt\n" + "0" * 64 + "  repo.bundle\x0c\n", False),
    ("{digest}  MANIFEST.txt\n\x00\n", False),
], ids=["as-written", "other-lines-in-another-form", "one-space", "tab", "third-field", "carriage-return",
        "upper-case-hex", "binary-marker", "second-entry-in-another-form", "form-feed-in-another-line",
        "nul-line"])
def test_checkout_guard_judges_the_form_of_the_manifest_checksum_entry(approved, listed, accepted):
    head = _git(approved, "rev-parse", "HEAD")
    _sign_approved(approved, f"sha: {head}\norigin: upstream\n", listed)
    r = _approved_run(approved)
    assert (r.returncode, r.stdout, r.stderr) == ((0, "", "") if accepted else (1, "", _NOT_ITS_ENTRY))


@pytest.mark.parametrize("manifest", [f"sha: {IMAGE_SHA}\n", "date: 1\n", f"sha: {IMAGE_SHA} x\n"],
                         ids=["sha-named", "no-sha", "sha-the-reader-refuses"])
def test_an_empty_image_sha_never_matches_the_packed_manifest_sha(tree, manifest):
    """deploy, ingest and generations require IMAGE_SHA before they compare it with the packed
    sha. The comparison itself refuses an empty or unset one too, whatever the MANIFEST names,
    and the named sha passes next."""
    import subprocess

    _guard_tree(tree)
    (tree / "dist" / "MANIFEST.txt").write_text(manifest)
    probe = tree / "scripts" / "airgap" / "probe-sha.sh"
    probe.write_text('#!/bin/sh\n. "$(dirname -- "$0")/common.sh"\nMANIFEST=dist/MANIFEST.txt\n'
                     'case "$PROBE_SHA" in unset) unset IMAGE_SHA ;; *) IMAGE_SHA=$PROBE_SHA ;; esac\n'
                     "check_manifest_sha\n")

    def compare(image_sha):
        return subprocess.run(["sh", str(probe)], capture_output=True, text=True, cwd=tree, check=False,
                              env={"PATH": system_path(), "PROBE_SHA": image_sha})

    named = IMAGE_SHA if manifest == f"sha: {IMAGE_SHA}\n" else ""
    for empty in ("", "unset"):
        r = compare(empty)
        assert (r.returncode, r.stdout, r.stderr) == (1, "", (
            f"FAIL: IMAGE_SHA= does not match the packed MANIFEST sha ({named}) — wrong SHA for this "
            "sneakernet bundle\n"))
    ok = compare(IMAGE_SHA)
    assert (ok.returncode, ok.stdout) == ((0, "") if named else (1, ""))


def test_checkout_guard_trusted_pub_pins_the_key(approved):
    from tests.helpers_airgap import gen_other_pub

    copied = approved.parent / "work-anchors" / "upstream.pub"
    copied.parent.mkdir()
    shutil.copy(approved / "dist" / "sneakernet-signing.pub", copied)
    pinned = _guard_run(approved, "dist/MANIFEST.txt", {"SNEAKERNET_TRUSTED_PUB": str(copied)})
    assert pinned.returncode == 0, pinned.stderr
    other = gen_other_pub(approved.parent, "guard-other")
    r = _guard_run(approved, "dist/MANIFEST.txt", {"SNEAKERNET_TRUSTED_PUB": str(other)})
    assert r.returncode != 0
    assert r.stderr == _FOREIGN_KEY


def test_checkout_guard_refuses_index_flags_that_hide_edits(approved):
    """`git diff` trusts the index: an edit under assume-unchanged or
    skip-worktree is invisible to it. The flag itself is refused, with the
    edit present or not, and the next run passes once it is cleared."""
    flag = "--assume-unchanged"
    path = "scripts/airgap/common.sh"
    target = approved / path
    original = target.read_text()
    _git(approved, "update-index", flag, path)
    target.write_text(original + "\n# SECRET-HIDDEN-EDIT\n")
    assert _git(approved, "diff", "HEAD", "--name-only") == ""  # the evasion is real
    r = _approved_run(approved)
    assert r.returncode != 0
    assert "hides tracked files from change detection" in r.stderr
    assert "SECRET-HIDDEN-EDIT" not in r.stdout + r.stderr
    assert path not in r.stderr
    # The flag alone (no edit) is refused too: nothing can prove it is clean.
    target.write_text(original)
    assert _approved_run(approved).returncode != 0
    _git(approved, "update-index", flag.replace("--", "--no-"), path)
    again = _approved_run(approved)
    assert again.returncode == 0, again.stderr
    assert again.stderr == ""


def test_checkout_guard_refuses_sparse_checkout(approved):
    """Sparse checkout marks excluded files skip-worktree: part of the
    release tree is not on disk, so the run is refused, not assumed clean."""
    _git(approved, "sparse-checkout", "set", "--no-cone", "/scripts/")
    r = _approved_run(approved)
    assert r.returncode != 0
    assert "hides tracked files" in r.stderr


def _edited_commit(approved):
    """A commit object whose tree holds an edited chart, the release commit as
    its parent, with the edit left staged and in the worktree (no ref moves)."""
    (approved / "charts" / "values.yaml").write_text("replicas: 9\n")
    _git(approved, "add", "charts/values.yaml")
    tree = _git(approved, "write-tree")
    return _git(approved, "commit-tree", tree, "-p", "HEAD", "-m", "hidden edit")


def test_checkout_guard_refuses_a_replace_ref_that_hides_an_edit(approved):
    """`git replace <release> <edited>` makes a plain git read see a clean checkout; the guard
    reads git without replace objects and refuses, and passes once the ref and edit are gone."""
    release = _git(approved, "rev-parse", "HEAD")
    _git(approved, "replace", release, _edited_commit(approved))
    assert _git(approved, "rev-parse", "HEAD") == release
    assert _git(approved, "diff", "HEAD", "--name-only") == ""  # the evasion is real
    r = _approved_run(approved)
    assert r.returncode == 1
    assert r.stderr == _TRACKED_CHANGE
    _git(approved, "replace", "-d", release)
    _git(approved, "reset", "-q", "--hard", release)
    assert _git(approved, "for-each-ref", "refs/replace/") == ""
    again = _approved_run(approved)
    assert again.returncode == 0, again.stderr
    assert again.stderr == ""


def test_checkout_guard_grafts_cannot_hide_an_edit(approved):
    """A grafts file (.git/info/grafts, still honored by git) rewrites a
    commit's parents, never its tree: an edit stays a tracked change, and a
    clean checkout under a graft still verifies."""
    release = _git(approved, "rev-parse", "HEAD")
    edited = _edited_commit(approved)
    (approved / ".git" / "info").mkdir(exist_ok=True)
    (approved / ".git" / "info" / "grafts").write_text(f"{release} {edited}\n")
    r = _approved_run(approved)
    assert r.returncode == 1
    assert r.stderr == _TRACKED_CHANGE
    _git(approved, "reset", "-q", "--hard", release)
    again = _approved_run(approved)
    assert again.returncode == 0, again.stderr
    assert again.stderr == ""


def _restore_release(approved, release):
    _git(approved, "reset", "-q", "--hard", release)
    again = _approved_run(approved)
    assert again.returncode == 0, again.stderr
    assert again.stderr == ""


def test_checkout_guard_ignores_a_git_dir_pointing_at_a_clean_clone(approved):
    """GIT_DIR/GIT_WORK_TREE naming a pristine clone of the release
    would make git judge that clone, not the edited checkout that executes."""
    release = _git(approved, "rev-parse", "HEAD")
    clone = approved.parent / f"{approved.name}-pristine"
    _git(approved.parent, "clone", "-q", str(approved), str(clone))
    (approved / "charts" / "values.yaml").write_text("replicas: 9\n")
    redirect = {"GIT_DIR": str(clone / ".git"), "GIT_WORK_TREE": str(clone)}
    r = _guard_run(approved, "dist/MANIFEST.txt", redirect)
    assert r.returncode == 1
    assert r.stderr == _TRACKED_CHANGE
    _restore_release(approved, release)


def test_checkout_guard_ignores_an_index_file_that_hides_an_edit(approved):
    """GIT_INDEX_FILE naming an index whose entry carries the release
    blob with the edited file's stat data makes `git diff HEAD` trust it."""
    import hashlib
    import subprocess

    release = _git(approved, "rev-parse", "HEAD")
    path = approved / "charts" / "values.yaml"
    release_blob = _git(approved, "rev-parse", "HEAD:charts/values.yaml")
    path.write_text("replicas: 9\n")  # same size as the release content
    past = path.stat().st_mtime - 3600
    os.utime(path, (past, past))  # not racy against the index written next
    forged = approved.parent / f"{approved.name}-index"
    env = {**os.environ, "GIT_INDEX_FILE": str(forged)}
    subprocess.run(["git", "read-tree", "HEAD"], cwd=approved, env=env, check=True)
    subprocess.run(["git", "add", "charts/values.yaml"], cwd=approved, env=env, check=True)
    edited_blob = _git(approved, "hash-object", "charts/values.yaml")
    data = bytearray(forged.read_bytes())
    at = data.index(bytes.fromhex(edited_blob))
    data[at:at + 20] = bytes.fromhex(release_blob)
    data[-20:] = hashlib.sha1(bytes(data[:-20])).digest()
    forged.write_bytes(bytes(data))
    hidden = subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=approved, env=env, check=False)
    assert hidden.returncode == 0  # the evasion is real
    r = _guard_run(approved, "dist/MANIFEST.txt", {"GIT_INDEX_FILE": str(forged)})
    assert r.returncode == 1
    assert r.stderr == _TRACKED_CHANGE
    _restore_release(approved, release)


def test_checkout_guard_ignores_an_object_directory_that_forges_the_release(approved):
    """GIT_OBJECT_DIRECTORY naming a store whose object for the
    release sha holds an edited commit (git does not rehash on read) makes HEAD
    resolve to the edited tree."""
    import subprocess

    release = _git(approved, "rev-parse", "HEAD")
    edited = _edited_commit(approved)  # the edit stays staged and in the worktree
    forged = approved.parent / f"{approved.name}-objects"
    shutil.copytree(approved / ".git" / "objects", forged)
    source = forged / edited[:2] / edited[2:]
    target = forged / release[:2] / release[2:]
    target.chmod(0o644)
    target.write_bytes(source.read_bytes())
    env = {"GIT_OBJECT_DIRECTORY": str(forged)}
    hidden = subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=approved,
                            env={**os.environ, **env}, check=False)
    assert hidden.returncode == 0  # the evasion is real
    r = _guard_run(approved, "dist/MANIFEST.txt", env)
    assert r.returncode == 1
    assert r.stderr == _TRACKED_CHANGE
    _restore_release(approved, release)


def test_checkout_guard_parent_bundle_layout_is_verified(tmp_path):
    """Unpack-next-to-the-clone: ../MANIFEST.txt is trusted only through ../SHA256SUMS(.sig);
    a ../SHA256SUMS naming MANIFEST.txt is bundle evidence even without it, while an unrelated
    one (a downloads folder) is not, so connected development there (under the opt-out) keeps
    the notice."""
    (tmp_path / "ws").mkdir()
    ws = _make_approved(tmp_path / "ws")
    bundle = tmp_path
    for f in list((ws / "dist").iterdir()):
        shutil.move(f, bundle / f.name)
    (ws / "dist").rmdir()
    ok = _guard_run(ws, "../MANIFEST.txt")
    assert ok.returncode == 0, ok.stderr
    own = _guard_run(ws, "../MANIFEST.txt", {_UP: str(bundle / "sneakernet-signing.pub")})
    assert (own.returncode, own.stderr) == (1, _inside(_UP))
    (bundle / "MANIFEST.txt").write_text((bundle / "MANIFEST.txt").read_text() + "x: y\n")
    bad = _guard_run(ws, "../MANIFEST.txt")
    assert bad.returncode != 0
    assert "does not match its signed checksum entry" in bad.stderr
    # The parent list is only evidence when it is bundle-shaped.
    (bundle / "SHA256SUMS").write_text(f"{'0' * 64}  some-iso.img\n")
    stray = _guard_run(ws, "dist/MANIFEST.txt", _OPT_OUT)
    assert stray.returncode == 0, stray.stderr
    assert "not release-verified" in stray.stderr
    # Naming MANIFEST.txt is evidence in whatever form the line has; evidence is never waived.
    for entry in (f"{'0' * 64}  MANIFEST.txt\n", "x MANIFEST.txt\n", f"{'0' * 64}\tMANIFEST.txt x\n",
                  f"{'0' * 64}\x0cMANIFEST.txt\n"):
        (bundle / "SHA256SUMS").write_bytes(entry.encode())
        for extra in (None, _OPT_OUT):
            r = _guard_run(ws, "dist/MANIFEST.txt", extra)
            assert r.returncode != 0, entry
            assert "bundle evidence" in r.stderr, entry


def test_checkout_guard_verified_release_passes_and_so_does_the_next_run(approved):
    """Anchor in a file of its own (not the bundled key), HEAD equal, clean tree: passes silently;
    the next run passes the same way and the checkout is unchanged."""
    first = _approved_run(approved)
    assert first.returncode == 0, first.stderr
    assert first.stdout == first.stderr == ""
    status = _git(approved, "status", "--porcelain", "--ignored")
    again = _approved_run(approved)
    assert again.returncode == 0, again.stderr
    assert again.stdout == again.stderr == ""
    assert _git(approved, "status", "--porcelain", "--ignored") == status


def _resign_with_other_key(approved, *, bundle_pub):
    """A SHA256SUMS signature by a key the anchor does not name. With
    bundle_pub the bundled key is replaced to match (a consistent foreign
    bundle); without it the bundled key stays the anchor's (a bad signature)."""
    import subprocess

    from tests.helpers_airgap import gen_sign_keypair

    dist = approved / "dist"
    other = gen_sign_keypair(approved, "foreign.key")
    if bundle_pub:
        subprocess.run(["openssl", "pkey", "-in", str(other), "-pubout", "-out", str(dist / "sneakernet-signing.pub")],
                       check=True, capture_output=True)
    subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(other), "-out", str(dist / "SHA256SUMS.sig"),
                    str(dist / "SHA256SUMS")], check=True, capture_output=True)


def _commit_on_top(approved):
    (approved / "charts" / "values.yaml").write_text("replicas: 2\n")
    _git(approved, "commit", "-qam", "unreleased change")


@pytest.mark.parametrize(("case", "needle"), [
    ("no-manifest", _NO_MANIFEST),
    ("no-anchor", _NO_ANCHOR),
    ("unreadable-anchor", _UNREADABLE_ANCHOR),
    ("bad-signature", _BAD_SIGNATURE),
    ("foreign-key", _FOREIGN_KEY),
    ("head-differs", _HEAD_DIFFERS),
    ("tracked-change", _TRACKED_CHANGE),
    ("hidden-change", _HIDDEN_CHANGE),
], ids=["no-manifest", "no-anchor", "unreadable-anchor", "bad-signature", "foreign-key", "head-differs",
        "tracked-change", "hidden-change"])
def test_checkout_guard_refuses_what_is_not_a_verified_signed_release(approved, case, needle):
    """Each way a checkout falls short of a verified signed release
    is refused outside dry-run with its own fixed message (the whole stderr:
    no path, sha or content)."""
    extra = {}
    if case == "no-manifest":
        shutil.rmtree(approved / "dist")
    elif case == "no-anchor":
        extra = {"SNEAKERNET_TRUSTED_PUB": None}
    elif case == "unreadable-anchor":
        extra = {"SNEAKERNET_TRUSTED_PUB": str(approved / "missing anchor.pub")}
    elif case in ("bad-signature", "foreign-key"):
        _resign_with_other_key(approved, bundle_pub=case == "foreign-key")
    elif case == "head-differs":
        _commit_on_top(approved)
    elif case == "tracked-change":
        (approved / "charts" / "values.yaml").write_text("replicas: 9\n")
    else:
        _git(approved, "update-index", "--assume-unchanged", "charts/values.yaml")
    r = _guard_run(approved, "dist/MANIFEST.txt", extra)
    assert r.returncode == 1
    assert r.stderr == needle
    assert r.stdout == ""


def test_checkout_guard_next_run_passes_once_the_anchor_is_set(approved):
    refused = _guard_run(approved, "dist/MANIFEST.txt", {"SNEAKERNET_TRUSTED_PUB": None})
    assert refused.stderr == _NO_ANCHOR
    again = _approved_run(approved)
    assert again.returncode == 0, again.stderr
    assert again.stderr == ""


@pytest.mark.parametrize("ci_rehearsal", [None, "", "0", "true"])
def test_checkout_guard_opt_out_requires_ci_rehearsal(approved, ci_rehearsal):
    """Refused with a fixed message even on a verifying checkout."""
    extra = {"AIRGAP_UNVERIFIED_CHECKOUT": "1", "CI_REHEARSAL": ci_rehearsal}
    r = _guard_run(approved, "dist/MANIFEST.txt", extra)
    assert r.returncode == 1
    assert r.stderr == _OPT_OUT_REFUSED


def test_checkout_guard_opt_out_keeps_the_pre_f1_rules(approved):
    """The opt-out runs a plain tree with the notice and verifies a MANIFEST on first use, but
    still refuses a HEAD mismatch, and a configured anchor still pins the key."""
    from tests.helpers_airgap import gen_other_pub

    tofu = _guard_run(approved, "dist/MANIFEST.txt", {**_OPT_OUT, "SNEAKERNET_TRUSTED_PUB": None})
    assert tofu.returncode == 0, tofu.stderr
    assert tofu.stderr == ""
    pinned = _guard_run(approved, "dist/MANIFEST.txt",
                        {**_OPT_OUT, "SNEAKERNET_TRUSTED_PUB": str(gen_other_pub(approved.parent, "opt-out-other"))})
    assert pinned.returncode != 0
    assert "does not match SNEAKERNET_TRUSTED_PUB" in pinned.stderr
    _commit_on_top(approved)
    moved = _guard_run(approved, "dist/MANIFEST.txt", {**_OPT_OUT, "SNEAKERNET_TRUSTED_PUB": None})
    assert moved.returncode != 0
    assert "HEAD does not match the packed MANIFEST sha" in moved.stderr
    shutil.rmtree(approved / "dist")
    dev = _guard_run(approved, "dist/MANIFEST.txt", {**_OPT_OUT, "SNEAKERNET_TRUSTED_PUB": None})
    assert dev.returncode == 0, dev.stderr
    assert dev.stderr == ("Notice: no packed MANIFEST — checkout not release-verified "
                          "(AIRGAP_UNVERIFIED_CHECKOUT=1, connected rehearsal only)\n")


def test_checkout_guard_opt_out_is_process_environment_only(approved):
    """The operator file travels to the air gap, so it can neither
    opt out nor supply CI_REHEARSAL; a plain tree stays refused."""
    shutil.rmtree(approved / "dist")
    (approved / "airgap.env").write_text("AIRGAP_UNVERIFIED_CHECKOUT=1\nexport CI_REHEARSAL=1\n")
    r = _guard_run(approved, "dist/MANIFEST.txt")
    assert r.returncode == 1
    assert r.stderr == _NO_MANIFEST
    # The caller's process environment still decides: the file cannot clear it.
    (approved / "airgap.env").write_text("AIRGAP_UNVERIFIED_CHECKOUT=\nCI_REHEARSAL=0\n")
    ok = _guard_run(approved, "dist/MANIFEST.txt", _OPT_OUT)
    assert ok.returncode == 0, ok.stderr


def test_checkout_guard_opt_out_refuses_an_unknown_value(approved):
    r = _guard_run(approved, "dist/MANIFEST.txt", {**_OPT_OUT, "AIRGAP_UNVERIFIED_CHECKOUT": "true"})
    assert r.returncode == 1
    assert r.stderr == ("FAIL: AIRGAP_UNVERIFIED_CHECKOUT must be 1 (connected opt-out, with CI_REHEARSAL=1) "
                        "or unset; refusing to guess\n")


# --- The anchor for the MANIFEST's declared origin --------------------------

_UP, _GAP = "SNEAKERNET_TRUSTED_PUB", "SNEAKERNET_GAP_TRUSTED_PUB"
# The signed origin line each case writes, byte for byte.
from tests.helpers_airgap import GAP_MANIFEST_LINES

_ORIGIN_LINES = {
    "upstream": "origin: upstream\n",
    "gap": "origin: gap\n" + GAP_MANIFEST_LINES,
    "missing": "",
    "capitalised": "origin: Gap\n",
    "trailing-space": "origin: gap \n",
    "unknown": "origin: site\n",
    "twice": "origin: upstream\norigin: upstream\n",
}
_ANCHOR_SETS = ("upstream-only", "gap-only", "both", "both-same-key", "none")
_NO_ORIGIN = ("FAIL: packed MANIFEST declares no release origin (origin: upstream or origin: gap) — it was "
              "not packed by a release this checkout's guard knows; use a signed bundle packed by this "
              "release\n")
_BAD_ORIGIN = ("FAIL: packed MANIFEST declares its release origin more than once or with an unknown value — "
               "exactly one line, origin: upstream or origin: gap, is accepted; use the signed bundle's "
               "MANIFEST.txt\n")
_SAME_KEY = (f"FAIL: release trust anchors {_UP} and {_GAP} hold the same key — the upstream and gap release "
             "keys must differ, or a gap release could pass as upstream; fix the anchor files\n")


def _no_anchor_for(origin):
    var = _UP if origin == "upstream" else _GAP
    return (f"FAIL: no release trust anchor is configured for the bundle's origin ({origin}) — set {var} to "
            f"the {origin} release signing public key obtained out of band (docs/release-verification.md); "
            "trust on first use never establishes a release\n")


def _mismatch_for(origin):
    var = _UP if origin == "upstream" else _GAP
    return (f"FAIL: bundle pubkey does not match {var}, the release trust anchor for the bundle's origin "
            f"({origin}) — untrusted bundle; use the signed release bundle or fix the anchor\n")


def _inside(var):
    return (f"FAIL: release trust anchor {var} lies inside the executing checkout or the bundle it would "
            "verify — an anchor never comes from the artifact it vouches for; keep it outside both "
            "(/work/anchors on the bastion)\n")


@pytest.fixture(scope="module")
def third_key(tmp_path_factory):
    from tests.helpers_airgap import gen_sign_keypair

    return gen_sign_keypair(tmp_path_factory.mktemp("third-key"))


def _signer_key(signer, third_key):
    from tests.helpers_airgap import gap_release_key, release_key

    return {"upstream": release_key(), "gap": gap_release_key(), "third": third_key}[signer]


def _sign_origin(tree, origin_case, key):
    """Re-pack dist/ for HEAD with this origin line, signed by `key`."""
    write_signed_manifest(tree / "dist", f"sha: {_git(tree, 'rev-parse', 'HEAD')}\n" + _ORIGIN_LINES[origin_case],
                          origin=None, key=key)


def _anchor_env(anchor_set, scratch):
    """The two anchor variables for one configuration; files outside every
    checkout and bundle. both-same-key: the upstream key's bytes in a second
    file of its own, named as the gap anchor."""
    from tests.helpers_airgap import gap_release_anchor, release_anchor

    up, gap = str(release_anchor()), str(gap_release_anchor())
    if anchor_set == "both-same-key":
        copy = scratch / "same-key" / "gap.pub"
        copy.parent.mkdir(exist_ok=True)
        shutil.copy(release_anchor(), copy)
        gap = str(copy)
    return {
        "upstream-only": {_UP: up, _GAP: None},
        "gap-only": {_UP: None, _GAP: gap},
        "both": {_UP: up, _GAP: gap},
        "both-same-key": {_UP: up, _GAP: gap},
        "none": {_UP: None, _GAP: None},
    }[anchor_set]


def _expected_stderr(origin_case, signer, anchor_set):
    """The independent oracle: pass ("") only when the origin is exactly
    upstream or gap, the anchors hold different keys, the anchor for that
    origin is configured, and the signer is that origin's key. Otherwise the
    fixed message for the first failing condition in that order."""
    if origin_case == "missing":
        return _NO_ORIGIN
    if origin_case not in ("upstream", "gap"):
        return _BAD_ORIGIN
    if anchor_set == "both-same-key":
        return _SAME_KEY
    configured = {"upstream-only": {"upstream"}, "gap-only": {"gap"}, "both": {"upstream", "gap"},
                  "none": set()}[anchor_set]
    if origin_case not in configured:
        return _no_anchor_for(origin_case)
    if signer != origin_case:
        return _mismatch_for(origin_case)
    return ""


# (origin line, who signed, anchors configured). Each origin: its own key under every set of anchors, and a wrong key
# wherever an anchor could wrongly vouch for it. A line that names no origin is refused, signed by the key of the
# origin it looks like.
_ORIGIN_CELLS = [
    *((origin, origin, anchors) for origin in ("upstream", "gap") for anchors in _ANCHOR_SETS),
    *((origin, signer, anchors) for origin, signer, own in (("upstream", "gap", "upstream-only"), ("gap", "upstream", "gap-only"))
      for anchors in (own, "both", "gap-only" if own == "upstream-only" else "upstream-only")),
    ("upstream", "third", "both"), ("gap", "third", "both"),
    *((line, "gap" if line in ("capitalised", "trailing-space") else "upstream", "both")
      for line in _ORIGIN_LINES if line not in ("upstream", "gap")),
    ("missing", "upstream", "both-same-key"),  # the line is judged before the anchors
]


@pytest.mark.parametrize(("origin_case", "signer", "anchor_set"), _ORIGIN_CELLS, ids=["-".join(cell) for cell in _ORIGIN_CELLS])
def test_checkout_guard_accepts_only_the_anchor_for_the_declared_origin(approved, third_key, origin_case, signer, anchor_set):
    """Origin, signer and anchors through the real guard: passes only when the signer is the anchor configured for
    the signed origin; every other cell is refused with its fixed message (whole stderr)."""
    _sign_origin(approved, origin_case, _signer_key(signer, third_key))
    r = _guard_run(approved, "dist/MANIFEST.txt", _anchor_env(anchor_set, approved.parent))
    want = _expected_stderr(origin_case, signer, anchor_set)
    assert (r.returncode, r.stdout, r.stderr) == (0 if want == "" else 1, "", want)


@pytest.mark.parametrize(("case", "fix"), [
    ("gap-key-signs-upstream", "re-sign with the upstream key"),
    ("upstream-key-signs-gap", "re-sign with the gap key"),
    ("same-key-both-roles", "point the gap anchor at the gap key"),
    ("missing-origin", "re-pack with the origin line"),
    ("gap-release-without-gap-anchor", "export the gap anchor"),
], ids=lambda value: value.split()[0])
def test_checkout_guard_next_run_passes_after_each_origin_refusal(approved, case, fix):
    """Lifecycle: each refusal changes nothing in the checkout, and
    changing only the failing input makes the next ordinary run pass."""
    from tests.helpers_airgap import (
        gap_release_anchor,
        gap_release_key,
        release_anchor,
        release_key,
    )

    both = {_UP: str(release_anchor()), _GAP: str(gap_release_anchor())}
    env, origin, key = dict(both), "upstream", release_key()
    if case == "gap-key-signs-upstream":
        key = gap_release_key()
    elif case == "upstream-key-signs-gap":
        origin = "gap"
    elif case == "same-key-both-roles":
        env[_GAP] = str(release_anchor())
    elif case == "missing-origin":
        origin = "missing"
    else:
        origin, key, env = "gap", gap_release_key(), {_UP: str(release_anchor()), _GAP: None}
    _sign_origin(approved, origin, key)
    _guard_probe(approved)  # The probe the runs below write, so the snapshot holds it.
    status = _git(approved, "status", "--porcelain", "--ignored")
    refused = _guard_run(approved, "dist/MANIFEST.txt", env)
    assert refused.returncode == 1, fix
    assert refused.stderr.startswith("FAIL: ")
    assert _git(approved, "status", "--porcelain", "--ignored") == status
    if case == "gap-key-signs-upstream":
        _sign_origin(approved, "upstream", release_key())
    elif case == "upstream-key-signs-gap":
        _sign_origin(approved, "gap", gap_release_key())
    elif case == "same-key-both-roles":
        env = both
    elif case == "missing-origin":
        _sign_origin(approved, "upstream", release_key())
    else:
        env = both
    again = _guard_run(approved, "dist/MANIFEST.txt", env)
    assert again.returncode == 0, (fix, again.stderr)
    assert again.stderr == ""


@pytest.mark.parametrize("where", ["tracked-file", "untracked-file", "bundle-directory", "link"])
def test_checkout_guard_refuses_an_anchor_supplied_by_what_it_verifies(approved, where):
    """An anchor inside the checkout (tracked or untracked), inside the bundle, or via a link is
    refused for either variable."""
    from tests.helpers_airgap import gap_release_anchor, gap_release_key, release_anchor

    _sign_origin(approved, "gap", gap_release_key())
    for var, source in ((_UP, release_anchor()), (_GAP, gap_release_anchor())):
        if where == "tracked-file":
            planted = approved / "gap" / "records" / f"{var}.pub"
            planted.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source, planted)
            _git(approved, "add", str(planted.relative_to(approved)))
            _git(approved, "commit", "-qm", "record the release key")
            _sign_origin(approved, "gap", gap_release_key())
        elif where == "untracked-file":
            planted = approved / f"{var}.pub"
            shutil.copy(source, planted)
        elif where == "bundle-directory":
            planted = approved / "dist" / f"{var}.pub"
            shutil.copy(source, planted)
        else:
            planted = approved.parent / f"{var}-link.pub"
            planted.symlink_to(source)
        env = {_UP: str(release_anchor()), _GAP: str(gap_release_anchor()), var: str(planted)}
        r = _guard_run(approved, "dist/MANIFEST.txt", env)
        assert r.returncode == 1, (var, r.stderr)
        if where == "link":
            assert r.stderr == (f"FAIL: release trust anchor {var} is a link — point it at the plain key file "
                                "itself, outside the checkout and the bundle (/work/anchors on the bastion)\n")
        else:
            assert r.stderr == _inside(var)


def test_checkout_guard_an_edited_origin_is_refused_as_an_edit_not_an_origin(approved):
    """The signed checksum list authenticates the origin line: a post-signing flip is refused
    by the MANIFEST checksum check, and the message claims no origin."""
    from tests.helpers_airgap import gap_release_anchor, release_anchor

    env = {_UP: str(release_anchor()), _GAP: str(gap_release_anchor())}
    manifest = approved / "dist" / "MANIFEST.txt"
    manifest.write_text(manifest.read_text().replace("origin: upstream\n", "origin: gap\n"))
    r = _guard_run(approved, "dist/MANIFEST.txt", env)
    assert r.returncode == 1
    assert r.stderr == ("FAIL: packed MANIFEST does not match its signed checksum entry (edited, or not listed "
                        "exactly once) — rerun bootstrap.sh from the signed bundle\n")
    assert "origin" not in r.stderr


@pytest.mark.parametrize(("origin", "gap_block", "needle"), [
    ("upstream", "gap_base: " + "1" * 40 + "\n", "declares origin: upstream but carries gap release metadata"),
    ("upstream", "gap_tag: gap-release-1\n", "declares origin: upstream but carries gap release metadata"),
    ("gap", "", "declares origin: gap but is missing or has malformed gap metadata"),
    (
        "gap",
        "gap_base: " + "1" * 40 + "\ngap_issue: GL#1\ngap_tag: gap-release-1\n",  # missing gap_tree
        "declares origin: gap but is missing or has malformed gap metadata",
    ),
    (
        "gap",
        "gap_base: not-a-sha\ngap_issue: GL#1\ngap_tag: gap-release-1\ngap_tree: " + "2" * 40 + "\n",
        "declares origin: gap but is missing or has malformed gap metadata",
    ),
    (
        "gap",
        "gap_base: " + "1" * 40 + "\ngap_issue: GH#1\ngap_tag: gap-release-1\ngap_tree: " + "2" * 40 + "\n",
        "declares origin: gap but is missing or has malformed gap metadata",
    ),
    (
        "gap",
        GAP_MANIFEST_LINES + "gap_tag: gap-release-2\n",  # duplicated gap_tag
        "declares origin: gap but is missing or has malformed gap metadata",
    ),
])
def test_checkout_guard_enforces_gap_manifest_field_consistency(approved, origin, gap_block, needle):
    """Shared check_manifest_chain enforces gap_* presence on gap bundles and absence on upstream."""
    from tests.helpers_airgap import (
        gap_release_anchor,
        gap_release_key,
        release_anchor,
        release_key,
    )

    env = {_UP: str(release_anchor()), _GAP: str(gap_release_anchor())}
    key = gap_release_key() if origin == "gap" else release_key()
    head = _git(approved, "rev-parse", "HEAD")
    write_signed_manifest(
        approved / "dist",
        f"sha: {head}\norigin: {origin}\n{gap_block}",
        origin=None,
        key=key,
    )
    r = _guard_run(approved, "dist/MANIFEST.txt", env)
    assert r.returncode == 1
    assert needle in r.stderr


def test_checkout_guard_opt_out_reads_a_missing_origin_as_upstream(approved, third_key):
    """Opt-out: an origin-less MANIFEST (older pack.sh) is read as upstream with a notice, so an
    upstream anchor still pins the key and a gap anchor cannot vouch; a repeated or unknown
    origin is refused; without CI_REHEARSAL the opt-out itself is refused."""
    from tests.helpers_airgap import gap_release_anchor, gap_release_key, release_anchor

    notice = ("Notice: packed MANIFEST declares no release origin — read as upstream "
              "(AIRGAP_UNVERIFIED_CHECKOUT=1, connected rehearsal only)\n")
    _sign_origin(approved, "missing", _signer_key("upstream", third_key))
    tofu = _guard_run(approved, "dist/MANIFEST.txt", {**_OPT_OUT, _UP: None})
    assert tofu.returncode == 0, tofu.stderr
    assert tofu.stderr == notice
    pinned = _guard_run(approved, "dist/MANIFEST.txt", {**_OPT_OUT, _GAP: str(gap_release_anchor())})
    assert pinned.returncode == 0, pinned.stderr
    assert pinned.stderr == notice
    _sign_origin(approved, "missing", gap_release_key())
    gap_signed = _guard_run(approved, "dist/MANIFEST.txt",
                            {**_OPT_OUT, _UP: str(release_anchor()), _GAP: str(gap_release_anchor())})
    assert gap_signed.returncode == 1
    assert gap_signed.stderr == notice + _mismatch_for("upstream")
    _sign_origin(approved, "twice", _signer_key("upstream", third_key))
    twice = _guard_run(approved, "dist/MANIFEST.txt", {**_OPT_OUT, _UP: None})
    assert twice.returncode == 1
    assert twice.stderr == _BAD_ORIGIN
    refused = _guard_run(approved, "dist/MANIFEST.txt", {"AIRGAP_UNVERIFIED_CHECKOUT": "1", _UP: None})
    assert refused.returncode == 1
    assert refused.stderr == _OPT_OUT_REFUSED


def test_validate_live_refuses_a_plain_checkout_and_passes_with_the_opt_out(tree, plain):
    refused = _run(tree, {"AIRGAP_DRYRUN": "0", "AIRGAP_UNVERIFIED_CHECKOUT": None, "CI_REHEARSAL": None})
    assert refused.returncode == 1
    assert _NO_MANIFEST in refused.stderr
    assert "SUCCESS" not in refused.stdout
    assert "not release-verified" in plain.live.err


def test_checkout_guard_wired_into_all_launch_paths():
    """Includes the writer-key retire_legacy.sh and the key Secret's own script."""
    airgap = REPO / "scripts" / "airgap"
    for name in ("ingest.sh", "validate.sh", "load.sh", "retire_legacy.sh", "qdrant_keys.sh"):
        assert "check_checkout_sha" in (airgap / name).read_text(), name
    # deploy and the commands around it resolve their inputs, this guard included, in one function.
    inputs = _shell_functions((airgap / "preflight.sh").read_text())["resolve_deploy_inputs"]
    assert "    check_checkout_sha\n" in inputs
    for name in ("deploy.sh", "apply.sh", "drift.sh", "auto_deploy.sh"):
        assert "\nresolve_deploy_inputs\n" in (airgap / name).read_text(), name


def test_model_validation_preserves_caller_over_file_precedence(tree):
    path = tree / "selected.env"
    path.write_text("LLM_BASE_URL=invalid-file-url\nLLM_MODEL_REASONING=code\nGATEWAY_BASE_URL=https://file-gateway/v1\n")
    result = _summary(tree, {"AIRGAP_ENV": str(path), "LLM_BASE_URL": "https://caller-reasoning/v1",
                             "GATEWAY_BASE_URL": "https://caller-gateway/v1", "EMBED_BASE_URL": None}, "validate_model_config\n")
    assert result.returncode == 0, result.stderr
    assert "EMBED_BASE_URL:    https://caller-gateway/v1" in result.stdout
    result = _run(tree, {"AIRGAP_ENV": str(path), "LLM_BASE_URL": "private-invalid-url"})
    assert result.returncode != 0
    assert "LLM_BASE_URL must begin with http:// or https://" in result.stderr
    assert "private-invalid-url" not in result.stdout + result.stderr


def test_contextual_model_pair_required_in_preflight(tree):
    config = {"CONTEXTUAL_EMBED_ENABLED": "true", "CONTEXT_LLM_BASE_URL": "https://context/v1",
              "CONTEXT_LLM_MODEL": ""}
    result = _run(tree, config)
    assert result.returncode != 0
    assert "CONTEXT_LLM_MODEL is required when CONTEXTUAL_EMBED_ENABLED is set" in result.stderr


@pytest.mark.parametrize("shared", [False, True])
def test_shipped_example_model_mode_is_explicit(tree, shared):
    path = tree / "shipped.env"
    contents = (REPO / "airgap.env.example").read_text()
    contents += "\nGATEWAY_BASE_URL=https://shared.example/v1\n" if shared else "\nLLM_MODEL_REASONING=\n"
    path.write_text(contents)
    result = _run(tree, {"AIRGAP_ENV": str(path), **({"EMBED_BASE_URL": None} if shared else {})})
    assert result.returncode == 0, result.stderr
    expected = "https://shared.example/v1" if shared else "http://vllm:8000/v1"
    assert f"EMBED_BASE_URL:    {expected}" in result.stdout


# ---------------------------------------------- strict operator booleans

def test_validate_invalid_operator_boolean_refused(tree):
    r = _run(tree, {"INGEST_REINGEST": "maybe-secretish"})
    assert r.returncode != 0
    assert "INGEST_REINGEST must be true/false" in r.stderr
    assert "maybe-secretish" not in r.stderr + r.stdout


@pytest.mark.parametrize("key,bad", [
    ("LLM_THINKING_RESERVE_TOKENS_SIMPLE", "-1"),
    ("LLM_REASONING_EFFORT_COMPLEX", "unsupported-private-value"),
])
def test_validate_file_model_budgets_fail_before_later_stages(tree, key, bad):
    result = _run(tree, {"AIRGAP_ENV": _write_env_file(tree, f"{key}={bad}\n")})
    assert result.returncode != 0
    assert key in result.stderr
    assert "2. " not in result.stdout
    assert "unsupported-private-value" not in result.stderr + result.stdout


def test_validate_refuses_retired_ingest_and_condense_switches(tree):
    """Any non-empty value for INGEST_ALIAS_PUBLISH or CHAT_CONDENSE_ENABLED fails
    closed at preflight with the retired-key refusal."""
    for key in ("INGEST_ALIAS_PUBLISH", "CHAT_CONDENSE_ENABLED"):
        for value in ("true", "false"):
            r = _run(tree, {key: value})
            assert r.returncode != 0
            assert f"{key} (retired in " in r.stderr


def test_validate_invalid_boolean_from_env_file_then_corrected(tree):
    """Next ordinary run: the same file corrected by the operator passes."""
    bad = _run(tree, {"AIRGAP_ENV": _write_env_file(tree, "CONTEXTUAL_EMBED_ENABLED=on\n")})
    assert bad.returncode != 0
    assert "CONTEXTUAL_EMBED_ENABLED must be true/false" in bad.stderr
    good = _stage(tree, {"AIRGAP_ENV": _write_env_file(tree, "CONTEXTUAL_EMBED_ENABLED=false\n")}, first="validate_model_config\n")
    assert good.returncode == 0, good.stderr


# -------------------------------------------- snapshot class on NFS


def test_validate_nfs_snapshot_storage_refused_then_corrected(tree):
    r = _run(tree, {"SNAPSHOT_STORAGE_CLASS": "managed-nfs"})
    assert r.returncode != 0
    assert "SNAPSHOT_STORAGE_CLASS='managed-nfs' looks like NFS" in r.stderr
    ok = _stage(tree, {"SNAPSHOT_STORAGE_CLASS": "gp3-block"}, first="refuse_nfs_storage\n")
    assert ok.returncode == 0, ok.stderr


# ------------------------------------- Forbidden vs NotFound vs SCC


def _live(tree, *stages, **env):
    return _live_stage(tree, env, *(stages or ("cluster",)))


def _storageclass_reads(tree):
    return [call.split()[2] for call in (tree / "tool.log").read_text().splitlines() if call.startswith("get storageclass ")]


@pytest.mark.parametrize(("snapshots", "fails", "returncode", "message", "reads"), [
    ("standard", {}, 0, "StorageClass 'standard' verified in cluster", ["standard"]),  # one class is read once
    ("snapshot-tier", {}, 0, "StorageClass 'snapshot-tier' verified in cluster", ["standard", "snapshot-tier"]),
    ("snapshot-tier", _fails("get storageclass snapshot-tier", text="dial tcp: connection refused"), 1,
     "cannot read StorageClass 'snapshot-tier' (unexpected client error)", ["standard", "snapshot-tier"]),
], ids=["shared", "distinct", "distinct-unreadable"])
def test_validate_live_probes_the_storage_class_of_the_snapshots_too(tree, snapshots, fails, returncode, message, reads):
    r = _live(tree, SNAPSHOT_STORAGE_CLASS=snapshots, TOOL_LOG=str(tree / "tool.log"), **fails)
    assert r.returncode == returncode, r.stderr
    assert message in r.stdout + r.stderr
    assert _storageclass_reads(tree) == reads
    assert "connection refused" not in r.stdout + r.stderr


@pytest.mark.parametrize(("text", "says"), [
    (NOT_FOUND, "must exist before deployment"),
    # The reason token decides, not free text: a missing StorageClass whose name
    # contains 'forbidden' must not be classified as a Forbidden read.
    ('Error from server (NotFound): storageclasses.storage.k8s.io "ceph-forbidden-tier" not found', "must exist before deployment"),
    ("dial tcp: connection refused", "cannot read StorageClass 'standard' (unexpected client error)"),
], ids=["notfound", "notfound-name-contains-forbidden", "other-error"])
def test_validate_live_refuses_a_storageclass_that_is_not_shown_to_exist(tree, text, says):
    r = _live(tree, **_fails("get storageclass", text=text))
    assert r.returncode == 1
    assert says in r.stderr
    assert text not in r.stdout + r.stderr


def test_validate_live_namespace_admin_passes_cluster_probe(everything):
    """A namespace admin as measured on a cluster: kube-system and cluster-scoped reads are Forbidden, API
    discovery succeeds. What such a user cannot see is said, not refused, and not called absent."""
    for read in ("get storageclass", "get namespace"):
        assert any(read in call for call in everything.live.calls)
    assert "cannot connect" not in everything.live.err
    assert "may not read StorageClass 'standard' (Forbidden); existence is NOT verified" in everything.live.out
    assert "cluster type is NOT determined" in everything.live.out
    assert "not found" not in everything.live.out and FORBIDDEN not in everything.live.out + everything.live.err


def test_validate_live_unauthenticated_or_unreachable_api_fails(tree):
    # anonymous: /version would pass, discovery does not
    r = _live(tree, **_fails("get --raw /api", text=FORBIDDEN))
    assert r.returncode == 1
    assert "cannot connect to Kubernetes/OpenShift API server" in r.stderr


def test_validate_live_forbidden_namespace_still_checks_secret(tree):
    """A namespace-scoped deployer cannot get the Namespace object; the
    Secret check must still run (found -> verified), not be skipped."""
    r = _live(tree, GATEWAY_API_KEY_SECRET="gateway-api-keys", **_fails("get namespace", text=FORBIDDEN))
    assert r.returncode == 0, r.stderr
    assert "does not exist yet" not in r.stdout
    assert "Gateway key Secret 'gateway-api-keys' verified" in r.stdout


def test_validate_live_forbidden_secret_fails_not_absent(tree):
    r = _live(tree, GATEWAY_API_KEY_SECRET="gateway-api-keys", **_fails("get secret", text=FORBIDDEN))
    assert r.returncode == 1
    assert "Forbidden" in r.stderr
    assert "not found" not in r.stderr


@pytest.mark.parametrize(("text", "needle"), [
    ('error: the server doesn\'t have a resource type "scc"', "Standard Kubernetes cluster detected"),
    ("dial tcp: i/o timeout", "cluster type is NOT determined"),
], ids=["scc-missing-type", "scc-unreadable"])
def test_validate_live_detects_the_cluster_type(tree, text, needle):
    r = _live(tree, "cluster", "cluster type", **_fails("get scc", text=text))
    assert r.returncode == 0, r.stderr
    assert needle in r.stdout
    assert "OpenShift cluster detected" not in r.stdout
    assert ("Standard Kubernetes" in r.stdout) is ("Standard Kubernetes" in needle)


# ------------------------------------------------ feedback service

@pytest.mark.parametrize(("env", "message"), [
    (_fails("get secret fb-secret"), "Secret 'fb-secret' not found"),
    (_fails("get secret fb-secret", text=FORBIDDEN), "may not read Secret 'fb-secret'"),
    ({"MISSING_KEY": "service-token"}, "required Secret key is missing or empty: service-token"),
], ids=["notfound", "forbidden", "missing-key"])
def test_validate_live_feedback_secret_problems_fail(tree, env, message):
    r = _live(tree, FEEDBACK_ENABLED="true", FEEDBACK_SECRET="fb-secret", **env)
    assert r.returncode != 0
    assert message in r.stderr


def _manifest(tree, *lines):
    dist = tree / "dist"
    dist.mkdir(exist_ok=True)
    (dist / "MANIFEST.txt").write_text("\n".join([f"sha: {IMAGE_SHA}", *lines]) + "\n")


_FEEDBACK_ON = {"FEEDBACK_ENABLED": "true", "FEEDBACK_SECRET": "fb", "FEEDBACK_RETENTION_DAYS": "90"}


@pytest.mark.parametrize(("env", "lines"), [
    ({"AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES": "mcp"},
     ["NetworkPolicy:     rag-agent-ingress: agent HTTP 8080 only from this namespace", "(mcp)"]),
    ({"AGENT_NETWORK_POLICY": "false"}, ["NetworkPolicy:     off (AGENT_NETWORK_POLICY=false)"]),
    (_FEEDBACK_ON, ["Feedback service:  on: StatefulSet rag-feedback (1 replica)",
                    "retention 90 days, token from Secret fb (key service-token), reached by agent pods only ("]),
    ({**_FEEDBACK_ON, "METRICS_ENABLED": "true"},
     ["reached by agent pods, the metrics collector and platform monitoring only (rag-feedback-ingress)"]),
    ({**_FEEDBACK_ON, "METRICS_ENABLED": "true", "OTEL_EXPORTER_OTLP_ENDPOINT": "off"},
     ["reached by agent pods and platform monitoring only (rag-feedback-ingress)"]),
], ids=["policy-with-a-namespace", "policy-off", "feedback", "feedback-scraped", "feedback-without-the-collector"])
def test_validate_reports_the_networkpolicy_and_the_feedback_selection(tree, env, lines):
    r = _summary(tree, env)
    assert r.returncode == 0, r.stderr
    for line in lines:
        assert line in r.stdout


# ----------------------------------------- optional Open WebUI image

OWUI_PIN = "sha256:" + "e" * 64
OWUI_SOURCE = "ghcr.io/yonatan895/rosetta-openwebui"
OWUI_REF = f"{OWUI_SOURCE}@{OWUI_PIN}"
# ADR-0007 E1: the allow-list proxy sidecar pin recorded in images.txt.
PROXY_REF = ("docker.io/nginxinc/nginx-unprivileged@sha256:"
             "f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03")


def _openwebui_tree(tree, pin=OWUI_PIN):
    images = tree / "images.txt"
    images.write_text(re.sub(rf"^({re.escape(OWUI_SOURCE)}:\S+)[ \t]+\S+$",
                             lambda m: f"{m[1]} {pin}", (REPO / "images.txt").read_text(),
                             flags=re.MULTILINE))
    return tree


OWUI_OPERATOR_ENV = {
    "OPENWEBUI_ENABLED": "true",
    "OPENWEBUI_SECRET": "owui-secrets",
    "OPENWEBUI_HOST": "docs.apps.example.internal",
    "OPENWEBUI_OIDC_PROVIDER_URL": "https://idp.example.internal/.well-known/openid-configuration",
    "OPENWEBUI_OIDC_CLIENT_ID": "docs-frontend",
    "OPENWEBUI_OIDC_ALLOWED_ROLES": "staff",
    "OPENWEBUI_OIDC_ADMIN_ROLES": "docs-admins",
    "OPENWEBUI_IDP_EGRESS_CIDRS": "10.20.0.0/24",
}


def _pins(tree, **env):
    return _stage(tree, {**OWUI_OPERATOR_ENV, **env}, "manifest", "image pins")


def test_validate_openwebui_accepts_a_recorded_pin_matching_chart_and_bundle(tree):
    _openwebui_tree(tree)
    r = _pins(tree)
    assert r.returncode == 0, r.stderr
    assert "Open WebUI pin recorded; matches the chart\n" in r.stdout
    _manifest(tree, f"openwebui: {OWUI_REF}", f"openwebui_proxy: {PROXY_REF}")
    r = _pins(tree)
    assert r.returncode == 0, r.stderr
    assert "Open WebUI pin recorded; matches the chart and the packed bundle\n" in r.stdout


@pytest.mark.parametrize("key,needle", [
    # The required-input message; which keys are required is test_map_values.py's Open WebUI table.
    ("OPENWEBUI_OIDC_CLIENT_ID", "required inputs are missing: OPENWEBUI_OIDC_CLIENT_ID. Set them, or opt out with OPENWEBUI_ENABLED=false"),
    ("OPENWEBUI_SECRET", "OPENWEBUI_SECRET"),  # the Secret-name refusal
])
def test_validate_openwebui_refuses_an_incomplete_selection(tree, key, needle):
    r = _run(_openwebui_tree(tree), {**OWUI_OPERATOR_ENV, key: ""})
    assert r.returncode != 0
    assert needle in r.stderr


def test_validate_takes_domain_qualified_names_in_single_quotes_as_they_are_written(tree):
    names = {"OPENWEBUI_OIDC_ALLOWED_ROLES": "CORP\\docs-users", "OPENWEBUI_OIDC_ADMIN_ROLES": "CORP\\docs-admins",
             "GITLAB_TOOL_GROUPS": "CORP\\docs-admins"}
    text = "".join(f"{key}='{value}'\n" for key, value in names.items())
    r = _stage(tree, {**OWUI_OPERATOR_ENV, **dict.fromkeys(names), "AIRGAP_ENV": _write_env_file(tree, text)},
               first="".join(f"printf '%s\\n' \"{key}='${key}'\"\n" for key in names))
    assert (r.returncode, r.stdout) == (0, text), r.stderr


@pytest.mark.parametrize("unquoted", [
    "OPENWEBUI_OIDC_ADMIN_ROLES=CORP\\docs-admins",
    # The groups that may use a live source are the same kind of names.
    "GITLAB_TOOL_GROUPS=CORP\\docs-admins",
], ids=["role-list", "tool-groups"])
def test_validate_refuses_a_domain_qualified_name_without_single_quotes(tree, unquoted):
    r"""A shell would drop a backslash outside single quotes (DOMAIN\group -> DOMAINgroup), so
    validate refuses that form before any tool with a fixed message."""
    base = {k: v for k, v in OWUI_OPERATOR_ENV.items() if not k.endswith("_ROLES")}
    text = f"OPENWEBUI_OIDC_ALLOWED_ROLES='CORP\\docs-users'\n{unquoted}\n"
    r, calls = _run_with_recording_stubs(tree, {**base, "AIRGAP_ENV": _write_env_file(tree, text)})
    assert r.returncode != 0
    assert "has a backslash outside single quotes" in r.stderr
    assert "put the whole value in single quotes" in r.stderr and "CORP" not in r.stderr
    assert calls == []


def test_validate_openwebui_pending_pin_refused_only_when_enabled(tree):
    _openwebui_tree(tree, pin="sha256:PENDING")
    r = _pins(tree)
    assert r.returncode != 0
    assert "OPENWEBUI_ENABLED=true needs the Open WebUI digest recorded in images.txt" in r.stderr
    assert "or opt out with OPENWEBUI_ENABLED=false" in r.stderr
    off = _pins(tree, OPENWEBUI_ENABLED="false")
    assert off.returncode == 0, off.stderr
    assert "Open WebUI pin" not in off.stdout


@pytest.mark.parametrize("edit,needle", [
    (lambda t: (t / "images.txt").write_text((t / "images.txt").read_text().replace(
        "rosetta-openwebui:v0.13.4-slim", "rosetta-openwebui:v0.99.0-slim")),
     "to match the chart's images.openwebui repository/tag"),
    (lambda t: _manifest(t), "packed without the Open WebUI image"),
    (lambda t: _manifest(t, f"openwebui: {OWUI_SOURCE}@sha256:" + "c" * 64),
     "packed MANIFEST openwebui pin to equal images.txt"),
    # ADR-0007 E1: the allow-list proxy gets the same three checks.
    (lambda t: (t / "images.txt").write_text(re.sub(
        r"^(docker\.io/nginxinc/nginx-unprivileged:\S+)[ \t]+\S+$", r"\1 sha256:PENDING",
        (t / "images.txt").read_text(), flags=re.MULTILINE)),
     "allow-list proxy digest (nginx-unprivileged) recorded in images.txt"),
    (lambda t: (t / "images.txt").write_text((t / "images.txt").read_text().replace(
        "nginx-unprivileged:1.30.6-alpine", "nginx-unprivileged:1.99.0-alpine")),
     "to match the chart's images.openwebuiProxy repository/tag"),
    (lambda t: _manifest(t, f"openwebui: {OWUI_REF}"), "openwebui_proxy entry in the packed MANIFEST"),
    (lambda t: _manifest(t, f"openwebui: {OWUI_REF}",
                         "openwebui_proxy: docker.io/nginxinc/nginx-unprivileged@sha256:" + "c" * 64),
     "packed MANIFEST openwebui_proxy pin to equal images.txt"),
])
def test_validate_openwebui_refuses_chart_or_bundle_mismatch(tree, edit, needle):
    _openwebui_tree(tree)
    edit(tree)
    r = _pins(tree)
    assert r.returncode != 0
    assert needle in r.stderr


def test_validate_shows_the_stand_in_ca_of_the_route_render_only_in_a_dry_run(everything):
    """Deploy fetches the service CA on the live path, so it is no input that validate may demand."""
    assert "uses the stand-in CA charts/rosetta/ci/openwebui-route-ca.pem" in everything.dry.out
    assert "Open WebUI pin recorded; matches the chart\n" in everything.dry.out
    assert "stand-in CA" not in everything.live.out and "Namespace service CA readable (PEM bundle)" in everything.live.out
    assert "ROUTE_DESTINATION_CA_FILE" not in everything.dry.err + everything.live.err


# --- The stored-layout preflight, with cluster access ------------------------


def test_validate_live_refuses_a_stored_legacy_collection(tree):
    qdrant = FakeQdrant()
    try:
        qdrant.add_collection("mainframe_manuals", [{"id": 1, "vector": {"dense": [0.0] * 4}}])
        r = _run(tree, {"AIRGAP_DRYRUN": "0", "TOOL_LOG": str(tree / "tool.log"),
                        "FAKE_READ_KEY": FakeQdrant.READ_KEY, "FAKE_QDRANT_URL": qdrant.url})
    finally:
        qdrant.close()
    assert r.returncode != 0
    assert "E_LEGACY_COLLECTION" in r.stderr
    assert ("Nothing was changed. This release cannot migrate it: the last release with the "
            "flat-collection migration (airgap:retire-legacy --stage copy, then --stage retire) is "
            "5bdf0ece") in r.stderr
    assert "SUCCESS" not in r.stdout
    assert FakeQdrant.READ_KEY not in r.stdout + r.stderr + (tree / "tool.log").read_text()


# --- Retired airgap.env keys: refused, never silently ignored ---------------


@pytest.mark.parametrize("system_python3", [True, False], ids=["ubuntu-shape", "kit-image-shape"])
def test_narrowed_path_keeps_the_product_python3_after_the_system_tools(tmp_path, system_python3):
    """common.sh's retired-key check needs python3; see helpers_airgap.system_path."""
    system, front = tmp_path / "system", tmp_path / "front"
    system.mkdir()
    front.mkdir()
    (system / "sh").symlink_to(shutil.which("sh") or "/bin/sh")
    if system_python3:
        write_stub(system / "python3", "#!/bin/sh\nexit 0\n")
    path = system_path(front, system_dirs=(str(system),))
    dirs = path.split(os.pathsep)
    assert dirs[:2] == [str(front), str(system)]
    expected = str(system / "python3") if system_python3 else shutil.which("python3")
    assert expected is not None
    assert len(dirs) == (2 if system_python3 else 3)
    resolved = subprocess.run([str(system / "sh"), "-c", "command -v python3"], env={"PATH": path},
                              capture_output=True, text=True, check=True).stdout.strip()
    assert resolved == expected
    assert shutil.which("python3", path=system_path()) is not None  # this host's real directories



def _assert_retired_refusal(r, calls, expected):
    assert r.returncode != 0, r.stdout
    assert sorted(retired_keys_listed(r.stderr)) == sorted(expected), r.stderr
    assert "1. Validating" not in r.stdout
    assert calls == []
    for value in RETIRED_ENV_VALUES.values():
        assert value not in r.stdout + r.stderr
    assert "sentinel-" not in r.stdout + r.stderr


def test_validate_refuses_a_d53595e_shaped_env_listing_exactly_the_retired_keys(tree):
    env = {"AIRGAP_ENV": _write_env_file(tree, D53595E_SHAPED_ENV)}
    r, calls = _run_with_recording_stubs(tree, env)
    _assert_retired_refusal(r, calls, RETIRED_ENV_KEYS)


def test_validate_refuses_every_retired_key_of_the_environment(tree):
    """The environment source; the file source is the d53595e-shaped file test above."""
    r, calls = _run_with_recording_stubs(tree, {**RETIRED_ENV_VALUES, "AGENT_ROUTE": "true"})
    _assert_retired_refusal(r, calls, [*RETIRED_ENV_KEYS, "AGENT_ROUTE"])


def test_validate_accepts_empty_and_commented_retired_keys(tree):
    """Emptied, a retired key is unset: the z/OS role list is no misspelt z/OS key either."""
    keys = {*RETIRED_ENV_KEYS, *_REPLACED_BY_TOOL_GROUPS, "UI_ENABLED", "AGENT_ROUTE"}
    text = "".join(f"{key}=\n#{key}=x\n" for key in sorted(keys))
    r = _stage(tree, {"AIRGAP_ENV": _write_env_file(tree, text)},
               first="enforce_product_rules\nrefuse_unknown_zos_keys\nrefuse_unknown_keys\n")
    assert (r.returncode, r.stdout) == (0, ""), r.stderr


# The role lists and the group id that the *_TOOL_GROUPS keys replaced.
_REPLACED_BY_TOOL_GROUPS = ("ZOS_READ_APPROVED_ROLES", "SPLUNK_GATEWAY_APPROVED_ROLES", "GITLAB_GATEWAY_APPROVED_ROLES",
                            "TEAM_TOOLS_GROUP_ID")


@pytest.mark.parametrize("live", [False, True], ids=["dry", "live"])
def test_validate_names_every_retired_key_of_the_env_file_and_shows_no_value(tree, live):
    """An old list left in airgap.env must not silently mean nothing: every one is named, before any
    tool and without its value. So are the Route and the switch of the retired console (ADR-0018 D4),
    false included."""
    text = "".join(f"{key}=sentinel-group\n" for key in _REPLACED_BY_TOOL_GROUPS) + "UI_ENABLED=false\nAGENT_ROUTE=false\n"
    r, calls = _run_with_recording_stubs(tree, {"AIRGAP_ENV": _write_env_file(tree, text), "AIRGAP_DRYRUN": str(int(not live))})
    _assert_retired_refusal(r, calls, [*_REPLACED_BY_TOOL_GROUPS, "UI_ENABLED", "AGENT_ROUTE"])
    assert UI_ENABLED_RETIRED_LINE in r.stderr.splitlines()
    assert "AGENT_ROUTE (retired in " in r.stderr
    assert not re.search(r"(?<![A-Z_])(UI_ENABLED|AGENT_ROUTE)=false", r.stdout + r.stderr)


# --- The retired console Route (ADR-0018) ---------------------------------


@pytest.mark.parametrize("mounted", [
    # The first upgrade from a Route-on release: the old pods still use the Secret.
    {"LIVE_AGENT_SECRETS": "rag-agent-tls rag-agent-oauth-cookie"},
    # A failed upgrade replaced the Deployment spec; the old pods still use the Secret.
    {"LIVE_AGENT_SECRETS": "rag-agent-tls", "LIVE_POD_SECRETS": "rag-agent-tls rag-agent-oauth-cookie"},
], ids=["by-the-deployment", "by-pods-of-the-previous-release"])
def test_validate_passes_while_the_previous_release_still_mounts_the_cookie_secret(tree, mounted):
    r = _live(tree, "cookie", COOKIE_PRESENT="1", **mounted)
    assert r.returncode == 0, r.stderr
    assert "is still mounted by the running release" in r.stdout


def test_validate_refuses_a_leftover_cookie_secret(tree, plain):
    r = _live(tree, "cookie", COOKIE_PRESENT="1")
    assert r.returncode != 0
    assert "Secret rag-agent-oauth-cookie" in r.stderr
    assert "kubectl -n mainframe-rag delete secret rag-agent-oauth-cookie" in r.stderr
    assert "No unused cookie Secret 'rag-agent-oauth-cookie'" in plain.live.out


def test_validate_refuses_when_the_cookie_secret_cannot_be_read(tree):
    r = _live(tree, "cookie", **_fails("get secret rag-agent-oauth-cookie", text=FORBIDDEN))
    assert r.returncode != 0
    assert "rag-agent-oauth-cookie" in r.stderr
    assert FORBIDDEN not in r.stderr  # fixed text, never the client's


_JAEGER_LINE = "OTEL_EXPORTER_OTLP_ENDPOINT (retired in d7765dc): points at the retired in-cluster Jaeger"


@pytest.mark.parametrize("endpoint", [
    # d53595e's example pointed the exporter at http://jaeger:4318; today any set
    # endpoint means an external collector, so it would silently drop traces.
    "http://jaeger:4318", "https://jaeger:4318/v1/traces", "http://Jaeger.mainframe-rag.svc:4318",
    "http://jaeger.mainframe-rag.svc.cluster.local:4318",
])
def test_validate_refuses_a_trace_endpoint_at_the_retired_in_cluster_jaeger(tree, endpoint):
    r, calls = _run_with_recording_stubs(tree, {"OTEL_EXPORTER_OTLP_ENDPOINT": endpoint})
    assert r.returncode != 0
    assert _JAEGER_LINE in r.stderr
    assert "unset it to use the bundled OpenObserve collector, or set your external collector" in r.stderr
    assert retired_keys_listed(r.stderr) == ["OTEL_EXPORTER_OTLP_ENDPOINT"]
    assert endpoint not in r.stdout + r.stderr
    assert calls == []


@pytest.mark.parametrize("endpoint", ["", "http://jaeger-collector.platform:4318", "http://jaeger.example.com:4318"],
                         ids=["empty", "a-longer-name", "another-domain"])
def test_validate_takes_a_trace_endpoint_that_only_looks_like_the_retired_one(tree, endpoint):
    r = _stage(tree, {"OTEL_EXPORTER_OTLP_ENDPOINT": endpoint},
               first='enforce_product_rules\nresolve_observability\necho "$OTEL_ENDPOINT_RESOLVED"\n')
    assert (r.returncode, r.stdout) == (0, endpoint + "\n"), r.stderr


# --- Site sizing keys: airgap.env values validate like env values ----------

@pytest.mark.parametrize("name,value,source", [
    # The environment source once; each key's validator through the unexported airgap.env
    # path (the harder source).
    pytest.param("QDRANT_DATA_SIZE", "lots", "env", id="env-QDRANT_DATA_SIZE-lots"),
    pytest.param("QDRANT_DATA_SIZE", "lots", "file", id="file-QDRANT_DATA_SIZE-lots"),
    pytest.param("QDRANT_CPU_LIMIT", "1", "file", id="file-QDRANT_CPU_LIMIT-1"),
    pytest.param("INGEST_MEMORY_REQUEST", "64Gi", "file", id="file-INGEST_MEMORY_REQUEST-64Gi"),
    pytest.param("INGEST_CPU_REQUEST", "0", "file", id="file-INGEST_CPU_REQUEST-0"),
    pytest.param("QDRANT_MEMORY_LIMIT", "500m", "file", id="file-QDRANT_MEMORY_LIMIT-500m"),
    pytest.param("AGENT_MEMORY_LIMIT", "400Mi", "file", id="file-AGENT_MEMORY_LIMIT-400Mi"),
    pytest.param("AGENT_CPU_REQUEST", "lots", "file", id="file-AGENT_CPU_REQUEST-lots"),
])
def test_validate_refuses_invalid_sizing_from_env_and_airgap_env(tree, name, value, source):
    if source == "env":
        r = _run(tree, {name: value})
    else:
        env_file = tree / "sizing.env"
        env_file.write_text(f"{name}={value}\n")  # unexported, as a real airgap.env assignment
        r = _run(tree, {"AIRGAP_ENV": str(env_file)})
    assert r.returncode != 0, r.stdout
    assert name in r.stderr
    assert value not in r.stderr



# ------------------------------------------- the Splunk (ADR-0015) and GitLab (ADR-0014) gateways


def _gateway(tree, name, config, **env):
    """The settings that both gateways share, with the config file and CA of one."""
    _openwebui_tree(tree)
    path, ca = tree / f"site-{name}-gateway.json", tree / f"site-{name}-ca.pem"
    config = {"gateway": name, **config}
    config["backend"] = {"ca_file": f"/etc/mainframe-rag/{name}-gateway/ca-bundle.crt",
                         "base_url": f"https://{name}.example.test", **config["backend"]}
    path.write_text(json.dumps(config))
    shutil.copy(REPO / "tests" / "fixtures" / "extension-surface-idp-ca.pem", ca)
    key = f"{name.upper()}_GATEWAY_"
    return {
        **OWUI_OPERATOR_ENV, f"{key}ENABLED": "true", f"{key}AUTH_MODE": "bearer", f"{key}SECRET": f"{name}-gw",
        f"{key}CONFIG_FILE": str(path), f"{key}CA_FILE": str(ca),
        "TEAM_MODEL_EGRESS_CIDRS": "198.51.100.0/24", "LLM_MODEL_REASONING": "reasoner",
        "LLM_BASE_URL": "https://llm.example.test/v1", "GATEWAY_API_KEY_SECRET": "gw-keys",
        # The groups that may use the source: the admin role, and a team narrower than the sign-in role.
        f"{name.upper()}_TOOL_GROUPS": f"{name}-users,docs-admins", **env,
    }


def _splunk_on(tree, indexes=("main",), auth=None, **env):
    config = {"backend": {"allowed_indexes": [*indexes], "templates": [
        {"name": "errors", "description": "Errors.", "indexes": [*indexes], "search": "error"}]}}
    return _gateway(tree, "splunk", {**config, **(auth or {})}, **{"SPLUNK_EGRESS_CIDRS": "192.0.2.10/32", **env})


def _gitlab_on(tree, auth=None, **env):
    return _gateway(tree, "gitlab", {"backend": {"allowed_groups": ["team-example"]}, **(auth or {})},
                    **{"GITLAB_GATEWAY_EGRESS_CIDRS": "192.0.2.30/32", **env})


def test_validate_reports_the_gateways_and_reads_their_secrets_live(everything):
    out = everything.dry.out
    assert ("Splunk gateway:    on: Deployment rag-splunk-gateway (1 replica, agent image), bearer mode, "
            "Secret splunk-gw; permitted to the groups in SPLUNK_TOOL_GROUPS; Team model on (TEAM_MODEL_EGRESS_CIDRS "
            "set): Open WebUI calls the gateway itself, granted to the same groups; egress only to") in out
    assert ("GitLab gateway:    on: Deployment rag-gitlab-gateway (1 replica, agent image), bearer mode, "
            "Secret gitlab-gw; permitted to the groups in GITLAB_TOOL_GROUPS; Team model on ") in out
    assert "IDP_EGRESS" not in out  # bearer mode has no IdP egress
    # The shared key that everything names does not stand in the way of Open WebUI's own.
    assert "Splunk gateway Secret 'splunk-gw' has the keys bearer mode reads" in everything.live.out
    assert "GitLab gateway Secret 'gitlab-gw' has the keys bearer mode reads" in everything.live.out
    assert ("Group statement Secret 'rag-group-statement' is present, well formed and no other Secret's value"
            in everything.live.out)
    assert "Feedback Secret 'fb-secret' has a nonempty service-token key" in everything.live.out


def test_validate_shows_no_secret_value_and_reads_none_in_a_dry_run(everything):
    assert everything.dry.calls == []
    for run in (everything.dry, everything.live):
        for name, value in _HELD.items():
            for shown in (value, base64.b64encode(value.encode()).decode()):
                assert shown not in run.out + run.err, name
        assert "idx_a" not in run.out + run.err, "an index of the site"


# validate's wiring of each refusal with no other owner (the switch, auth-mode and missing-input
# checks and the unreadable CA file).
@pytest.mark.parametrize(("env", "message"), [
    # The selection's refusals are test_map_values.py's team-tools table; the link row is the groups
    # row further down. The switch value and auth mode are also the shell's own checks.
    ({"SPLUNK_GATEWAY_ENABLED": "maybe"}, "SPLUNK_GATEWAY_ENABLED must be true/false"),
    ({"SPLUNK_GATEWAY_AUTH_MODE": "mtls"}, "SPLUNK_GATEWAY_AUTH_MODE must be oidc or bearer"),
    # An unreadable CA file has no other test.
    pytest.param({"SPLUNK_GATEWAY_CA_FILE": "/nonexistent/site-ca.pem"}, "SPLUNK_GATEWAY_CA_FILE is unreadable",
                 id="env6-SPLUNK_GATEWAY_CA_FILE is unreadable"),
])
def test_validate_refuses_an_invalid_splunk_gateway_selection(tree, env, message):
    """validate.sh runs the mapper's owner (model_config.team_tools_config):
    the same refusals, fixed text, before any tool or cluster read."""
    r = _run(tree, _splunk_on(tree, **env))
    assert r.returncode != 0
    assert message in r.stderr
    for value in env.values():
        assert value not in r.stderr


@pytest.mark.parametrize(("env", "message"), [
    # The selection's refusals are test_map_values.py's GitLab table; the link row is the groups
    # row further down. The auth mode is also the shell's own check.
    pytest.param({"GITLAB_GATEWAY_AUTH_MODE": "token"}, "GITLAB_GATEWAY_AUTH_MODE must be oidc or bearer",
                 id="env2-GITLAB_GATEWAY_AUTH_MODE must be oidc or bearer"),
    # An unreadable CA file has no other test.
    pytest.param({"GITLAB_GATEWAY_CA_FILE": "/nonexistent/site-ca.pem"}, "GITLAB_GATEWAY_CA_FILE is unreadable",
                 id="env6-GITLAB_GATEWAY_CA_FILE is unreadable"),
])
def test_validate_refuses_an_invalid_gitlab_gateway_selection(tree, env, message):
    r = _run(tree, _gitlab_on(tree, **env))
    assert r.returncode != 0
    assert message in r.stderr
    for value in env.values():
        assert value not in r.stderr


# Who may use a live source is its *_TOOL_GROUPS key (docs/deploy.md#tool-groups); sign-in may be wider.
def _groups_unset(switch, key):
    return (f"{switch}=true refused without {key}: a live source is permitted only to the Open WebUI groups the "
            f"operator names, and to nobody by default. Set {key} to those groups, or keep {switch}=false")


def _admin_outside(switch, key):
    return (f"{switch}=true refused: every role in OPENWEBUI_OIDC_ADMIN_ROLES must be listed in {key}, because an "
            "Open WebUI admin can install code in that pod and reach the source whatever is granted; names are not "
            f"shown. List the admin role, or keep {switch}=false")


def test_validate_refuses_a_splunk_gateway_with_an_admin_role_outside_its_groups(tree):
    """An Open WebUI admin reaches the tool without a grant: the refusal comes in the first step,
    before any tool or cluster check, and shows no role or group. One row links the script to the
    mapper's table (test_map_values.py)."""
    r = _run(tree, _splunk_on(tree, SPLUNK_TOOL_GROUPS="splunk-users"))
    assert r.returncode != 0
    assert _admin_outside("SPLUNK_GATEWAY_ENABLED", "SPLUNK_TOOL_GROUPS") in r.stderr
    assert "==> 1. " in r.stdout and "==> 2. " not in r.stdout
    for shown in ("staff", "docs-admins", "splunk-users"):
        assert shown not in r.stderr


def test_validate_refuses_a_gitlab_gateway_without_its_groups_key(tree):
    """No key means nobody was named: refused in the first step, before any tool or cluster check,
    showing no role. One row links the script to the mapper's table (test_map_values.py)."""
    r = _run(tree, _gitlab_on(tree, GITLAB_TOOL_GROUPS=""))
    assert r.returncode != 0
    assert _groups_unset("GITLAB_GATEWAY_ENABLED", "GITLAB_TOOL_GROUPS") in r.stderr
    assert "==> 1. " in r.stdout and "==> 2. " not in r.stdout
    for shown in ("staff", "docs-admins"):
        assert shown not in r.stderr


def test_validate_takes_gateways_that_are_off_without_groups(tree):
    r = _summary(tree, {**_splunk_on(tree), **_gitlab_on(tree), "SPLUNK_GATEWAY_ENABLED": "false", "SPLUNK_TOOL_GROUPS": "",
                        "GITLAB_GATEWAY_ENABLED": "false", "GITLAB_TOOL_GROUPS": ""}, "validate_model_config\n")
    assert r.returncode == 0, r.stderr
    assert "Splunk gateway:    off (SPLUNK_GATEWAY_ENABLED=false)" in r.stdout
    assert "GitLab gateway:    off (GITLAB_GATEWAY_ENABLED=false)" in r.stdout


def test_validate_takes_both_gateways_in_oidc_mode(tree):
    splunk = _splunk_on(tree, SPLUNK_GATEWAY_AUTH_MODE="oidc", SPLUNK_GATEWAY_IDP_EGRESS_CIDRS="203.0.113.0/28", auth={
        "auth": {"issuer": "https://idp.example.test/adfs", "audience": "urn:splunk",
                 "jwks_url": "https://idp.example.test/keys", "allowed_groups": ["splunk-users"]}})
    gitlab = _gitlab_on(tree, GITLAB_GATEWAY_AUTH_MODE="oidc", GITLAB_GATEWAY_IDP_EGRESS_CIDRS="203.0.113.0/28",
                        auth={"auth": {"allowed_groups": ["gitlab-users"]}})
    r = _summary(tree, {**splunk, **gitlab}, "validate_model_config\n")
    assert r.returncode == 0, r.stderr
    for line in ("Splunk gateway:    on: ", "GitLab gateway:    on: "):
        (shown,) = [row for row in r.stdout.splitlines() if line in row]
        assert "oidc mode" in shown


def _team_model_key_refusal(name):
    return (f"E_TEAM_MODEL_KEY: {name}_GATEWAY_ENABLED=true needs Open WebUI's own LiteLLM key, data key "
            "openwebui-llm-api-key in Secret gw-keys (ADR-0010 TD3); the shared GATEWAY_API_KEY_SECRET_KEY is never "
            f"used for the Team model. Add it, or keep {name}_GATEWAY_ENABLED=false")


@pytest.mark.parametrize(("name", "env", "bearer", "message"), [
    ("splunk", _fails("get secret splunk-gw"), None, "Secret 'splunk-gw' not found"),
    ("splunk", _fails("get secret splunk-gw", text=FORBIDDEN), None, "may not read Secret 'splunk-gw'"),
    ("splunk", {"MISSING_KEY": "splunk-mcp-token"}, None, "required Secret key is missing or empty: splunk-mcp-token"),
    ("splunk", {"MISSING_KEY": "bearer-secret"}, None, "required Secret key is missing or empty: bearer-secret"),
    ("splunk", {"MISSING_KEY": "openwebui-llm-api-key"}, None, _team_model_key_refusal("SPLUNK")),
    # ADR-0010 TD3: a shared key that is present does not stand in for it.
    ("splunk", {"MISSING_KEY": "openwebui-llm-api-key", "GATEWAY_API_KEY_SECRET_KEY": "shared-key"}, None,
     _team_model_key_refusal("SPLUNK")),
    ("splunk", {}, "short-secret-7731", "E_SPLUNK_GATEWAY_BEARER_SECRET"),
    ("splunk", {}, SPLUNK_GOOD_BEARER + "\n", "E_SPLUNK_GATEWAY_BEARER_SECRET"),
    ("splunk", {}, SPLUNK_GOOD_BEARER + '"}', "E_SPLUNK_GATEWAY_BEARER_SECRET"),
    ("gitlab", _fails("get secret gitlab-gw"), None, "Secret 'gitlab-gw' not found in namespace"),
    ("gitlab", _fails("get secret gitlab-gw", text=FORBIDDEN), None, "may not read Secret 'gitlab-gw'"),
    ("gitlab", {"MISSING_KEY": "gitlab-token"}, None, "required Secret key is missing or empty: gitlab-token"),
    ("gitlab", {"MISSING_KEY": "bearer-secret"}, None, "required Secret key is missing or empty: bearer-secret"),
    ("gitlab", {"MISSING_KEY": "openwebui-llm-api-key"}, None, _team_model_key_refusal("GITLAB")),
    ("gitlab", {}, "short-secret-7731", "E_GITLAB_GATEWAY_BEARER_SECRET"),
    ("gitlab", {}, SPLUNK_GOOD_BEARER + "\n", "E_GITLAB_GATEWAY_BEARER_SECRET"),
])
def test_validate_live_gateway_secret_problems_fail(tree, name, env, bearer, message):
    if bearer is not None:
        _hold(tree, {f"{name}-gw/bearer-secret": bearer})
    r = _live(tree, **{"splunk": _splunk_on, "gitlab": _gitlab_on}[name](tree), **env)
    assert r.returncode != 0
    assert message in r.stderr
    assert SPLUNK_GOOD_BEARER not in r.stdout + r.stderr and "short-secret-7731" not in r.stdout + r.stderr


# ------------------------------------------- read-only z/OS bridge (ADR-0012)

_ZOS_ON = {
    **OWUI_OPERATOR_ENV, "ZOS_READ_ENABLED": "true", "ZOS_READ_SECRET": "zos-read",
    "ZOS_TOOL_GROUPS": "zos-readers,docs-admins", "ZOS_READ_AUDIT_SECRET": "zos-audit",
    "ZOS_BRIDGE_TOKEN_SECRET": "zos-bridge", "ZOS_READ_DATASET_ALLOWLIST": "SYS1.PARMLIB(IEASYS00)",
    "ZOS_FTP_HOST": "192.0.2.44", "ZOS_FTP_PASSIVE_PORTS": "50000-50100", "ZOS_FTP_TRANSPORT_MODE": "plain",
    "ZOS_FTP_PLAIN_ACCEPTED": "true", "ZOS_READ_PIPE_SECRET": "zos-pipe",
}


def _zos_validate(tree, **env):
    return _run(_openwebui_tree(tree), {**_ZOS_ON, **env})


_ZOS_ON_LINE = ("z/OS reads:        on: Deployment rag-mcp-ftp (1 replica, agent image), plain transport, tools "
                "dataset_read, Secret zos-read; permitted to the groups in ZOS_TOOL_GROUPS; reached only from agent pods")


def test_validate_reports_zos_reads_and_reads_their_secrets_live(everything):
    assert _ZOS_ON_LINE in everything.dry.out
    assert "ServiceMonitor:    not rendered" in everything.dry.out
    assert "Notice: the platform (UWM) scrape of the agent is disabled while z/OS reads are on" in everything.dry.out
    assert "z/OS read Secret 'zos-read' has the keys the bridge and the agent read" in everything.live.out


@pytest.mark.parametrize(("env", "line"), [
    ({"ZOS_READ_DRY_RUN": "true"}, "DRY RUN (the agent plans reads, never calls)"),
    # Without Open WebUI only a dry run is accepted, and it needs no audit key.
    ({"ZOS_READ_DRY_RUN": "true", "OPENWEBUI_ENABLED": "false", "ZOS_READ_AUDIT_SECRET": ""},
     "DRY RUN (the agent plans reads, never calls)"),
    # The node pin is a known z/OS key (no E_ZOS_UNKNOWN_KEY) and leaves the status line as it was.
    ({"ZOS_BRIDGE_NODES": "worker-a,worker-b.example"}, _ZOS_ON_LINE),
    # The attributes key and the member listing (with a library list) are known and accepted.
    ({"ZOS_READ_DATASET_ATTRIBUTES": "true", "ZOS_READ_LIBRARY_ALLOWLIST": "TEAM.JCL",
      "ZOS_READ_ENABLED_TOOLS": "dataset_read,member_list"}, "tools dataset_read,member_list"),
], ids=["dry-run", "dry-run-without-open-webui", "node-pin", "member-listing"])
def test_validate_reports_the_zos_read_selection(tree, env, line):
    r = _summary(tree, {**_ZOS_ON, **env}, "validate_model_config\nrefuse_unknown_zos_keys\n")
    assert r.returncode == 0, r.stderr
    (shown,) = [row for row in r.stdout.splitlines() if "z/OS reads:" in row]
    assert line in shown


@pytest.mark.parametrize(("env", "message"), [
    # The selection's refusals are the mapper's table (test_map_values.py): one row links validate to
    # it; the switch value and the misspelt key are the shell's own checks.
    ({"ZOS_TOOL_GROUPS": "zos-readers"}, _admin_outside("ZOS_READ_ENABLED", "ZOS_TOOL_GROUPS")),
    ({"ZOS_READ_ENABLED": "maybe"}, "ZOS_READ_ENABLED must be true/false"),
    # A misspelt key refuses, it does not warn.
    ({"ZOS_READ_DRYRUN": "true"}, "E_ZOS_UNKNOWN_KEY: unknown key ZOS_READ_DRYRUN (did you mean ZOS_READ_DRY_RUN?)"),
    # An unreadable CA file has no other test.
    ({"ZOS_FTP_TRANSPORT_MODE": "ftps", "ZOS_FTP_CA_FILE": "/nonexistent/zq-site-ca.pem"},
     "ZOS_FTP_CA_FILE is unreadable"),
])
def test_validate_refuses_an_invalid_or_unsafe_zos_read_selection(tree, env, message):
    """validate.sh runs the mapper's owner (model_config.zos_read_config): the
    same refusals, fixed text, before any tool or cluster read."""
    r = _zos_validate(tree, **env)
    assert r.returncode != 0
    assert message in r.stderr
    assert "==> 1. " in r.stdout and "==> 2. " not in r.stdout
    assert "zq-tools" not in r.stderr and "zq-site-ca" not in r.stderr


@pytest.mark.parametrize(("line", "message"), [
    ("ZOS_READ_LIBRARY_ALLOWLIST='ZQ1.PARMLIB(IEASYS00)'",
     ("ZOS_READ_LIBRARY_ALLOWLIST must hold exact library names, comma-separated (no member, wildcard, quote, "
      "relative generation or blank inside a name); names are not shown")),
    ("ZOS_READ_LIBRARY_ALLOWLIST=", "required inputs are missing: ZOS_READ_DATASET_ALLOWLIST."),
], ids=["member", "both-empty"])
def test_validate_takes_the_library_list_from_the_env_file(tree, line, message):
    """A library entry naming a member, and both lists empty, refuse without a name."""
    env_file = tree / "zoslib.env"
    env_file.write_text(line + "\n", encoding="utf-8")
    r = _zos_validate(tree, AIRGAP_ENV=str(env_file), ZOS_READ_DATASET_ALLOWLIST=None)
    assert r.returncode != 0 and message in r.stderr
    assert "ZQ1" not in r.stderr + r.stdout


@pytest.mark.parametrize(("text", "taken"), [
    ("ZOS_FTP_MEMBER_FORM=\"'{dsn}'({member})\"\n", True),
    ("ZOS_FTP_DATASET_FORM=auto\nZOS_FTP_MEMBER_FORM=auto\n", True),
    ("ZOS_FTP_MEMBER_FORM=\"'{dsn}{member}'\"\n", False),
], ids=["as-the-probe-prints-it", "auto", "malformed"])
def test_validate_takes_a_name_form_as_the_site_probe_prints_it(tree, text, taken):
    """The probe's double-quoted line survives sh: a quote lost or kept would leave a form the
    grammar refuses. A malformed form from the file refuses naming the key."""
    r = _stage(tree, {**_ZOS_ON, "AIRGAP_ENV": _write_env_file(tree, text)}, first="validate_model_config\n")
    assert (r.returncode == 0) is taken, r.stderr
    assert ("ZOS_FTP_MEMBER_FORM must be a quoted name form" in r.stderr) is not taken


@pytest.mark.parametrize(("text", "why"), [
    ("ZOS_READ_LIBRARY_ALLOWLIST=TEAM.A$#B.LIB\n", 'has a "$" that a shell would replace'),
    ("ZOS_READ_LIBRARY_ALLOWLIST='SITE.LIB,\nTEAM.A$#B.LIB'\n", "must be written once, on one line"),
    ("ZOS_READ_LIBRARY_ALLOWLIST=SITE.LIB\nZOS_READ_LIBRARY_ALLOWLIST='TEAM.A$#B.LIB'\n", "must be written once, on one line"),
], ids=["dollar", "two-lines", "twice"])
def test_validate_refuses_a_zos_name_list_that_may_not_be_what_was_meant(tree, text, why):
    """With reads off too, before any tool runs, and no name is shown."""
    env_file = tree / "zosliteral.env"
    env_file.write_text(text, encoding="utf-8")
    helm_log = tree / "helm.log"
    r = _zos_validate(tree, AIRGAP_ENV=str(env_file), ZOS_READ_ENABLED="false", HELM_LOG=str(helm_log),
                      ZOS_READ_LIBRARY_ALLOWLIST=None)
    assert r.returncode != 0
    assert re.search(rf"(?m)^  line \d, ZOS_READ_LIBRARY_ALLOWLIST: {re.escape(why)}", r.stderr), r.stderr
    assert "TEAM" not in r.stderr + r.stdout and not helm_log.exists()


def test_what_the_operator_wrote_reaches_the_rendered_release_byte_for_byte(tree, monkeypatch):
    """z/OS names written as one literal (single-quoted with $ # @, $ and $#) pass
    validate, which reads the file, maps it and renders the chart; after kubelet's $$ collapse the
    bridge's own env loader holds exactly what the operator wrote, and its policy admits a member of
    each library. The Route holds the CA that the caller gives, not the stand-in of a dry run."""
    import yaml

    from rosetta.mcp import bridge
    from rosetta.mcp.__main__ import _config_from_env

    libraries = ["A$B.LIB", "C#D.LIB", "E@F.LIB", "G$$H.LIB", "J$#K.LIB"]
    env_file = tree / "zoslib.env"
    # Each line is one literal: export with leading blanks and a comment after a
    # blank, a double-quoted value without "$", an unquoted one, and a CRLF line end.
    env_file.write_text(f"  export ZOS_READ_LIBRARY_ALLOWLIST='{','.join(libraries)}'  # PROCLIBs $x\n"
                        'ZOS_READ_DATASET_ALLOWLIST="Q#@.SEQ"\n'
                        "ZOS_READ_JES_JOBNAME_PREFIXES=P#@\nZOS_READ_JES_OWNER_PREFIXES='O@$$'\r\n",
                        encoding="utf-8")
    rendered = tree / "rendered.yaml"
    real_helm = shutil.which("helm")
    # The pinned Helm, keeping a copy of what validate renders into its --output-dir.
    write_stub(tree / "bin" / "helm", f"""#!/bin/sh
if [ "$1" = template ]; then
    "{real_helm}" "$@"; rc=$?; out=""; prev=""
    for a in "$@"; do [ "$prev" = --output-dir ] && out=$a; prev=$a; done
    [ -z "$out" ] || cat "$out"/*/templates/*.yaml >> "{rendered}"
    exit $rc
fi
case "$1" in lint|version) exec "{real_helm}" "$@" ;; upgrade) exit 0 ;; *) exit 2 ;; esac
""")
    given = tree / "site-ca.pem"
    given.write_text(SERVICE_CA + "\n")
    r = _zos_validate(tree, AIRGAP_ENV=str(env_file), ZOS_READ_DATASET_ALLOWLIST=None, ROUTE_DESTINATION_CA_FILE=str(given))
    assert r.returncode == 0, r.stderr
    assert "stand-in CA" not in r.stdout
    objects = [d for d in yaml.safe_load_all(rendered.read_text()) if isinstance(d, dict)]
    routes = [d for d in objects if d.get("kind") == "Route"]
    assert routes and all(d["spec"]["tls"]["destinationCACertificate"].strip() == SERVICE_CA for d in routes)
    deps = [d for d in objects if d.get("kind") == "Deployment" and d["metadata"]["name"] == "rag-mcp-ftp"]
    assert deps and all(d == deps[0] for d in deps)
    bridge_dep = deps[0]
    env = {e["name"]: e["value"] for e in bridge_dep["spec"]["template"]["spec"]["containers"][0]["env"]
           if "value" in e}
    for key in [k for k in os.environ if k.startswith("MCP_")]:
        monkeypatch.delenv(key)
    for name in ("MCP_DATASET_ALLOWLIST", "MCP_LIBRARY_ALLOWLIST", "MCP_JES_JOBNAME_PREFIXES",
                 "MCP_JES_OWNER_PREFIXES"):
        monkeypatch.setenv(name, re.sub(r"\$\$", "$", env[name]))  # kubelet: $$ is one $
    cfg = _config_from_env()
    assert cfg.library_allowlist == tuple(libraries) and cfg.dataset_allowlist == ("Q#@.SEQ",)
    assert cfg.jes_jobname_prefixes == ("P#@",) and cfg.jes_owner_prefixes == ("O@$$",)
    for library in libraries:
        assert bridge._check_dataset_policy(cfg, f"{library}(M1)") == (library, "M1")


def test_validate_refuses_a_misspelt_zos_key_in_airgap_env(tree):
    """The env-file form: the check of every key refuses it before the z/OS one."""
    env_file = tree / "airgap.env"
    env_file.write_text("ZOS_READ_DRYRUN=true\n")
    r = _zos_validate(tree, AIRGAP_ENV=str(env_file))
    assert r.returncode != 0
    assert "E_UNKNOWN_KEY: unknown key ZOS_READ_DRYRUN (did you mean ZOS_READ_DRY_RUN" in r.stderr


@pytest.mark.parametrize(("env", "held", "message"), [
    (_fails("get secret zos-read"), {}, "Secret 'zos-read' not found"),
    (_fails("get secret zos-read", text=FORBIDDEN), {}, "may not read Secret 'zos-read'"),
    ({"MISSING_KEY": "ftp-user"}, {}, "required Secret key is missing or empty: ftp-user"),
    ({"MISSING_KEY": "ftp-password"}, {}, "required Secret key is missing or empty: ftp-password"),
    ({"MISSING_KEY": "bridge-token"}, {}, "required Secret key is missing or empty: bridge-token"),
    ({"MISSING_KEY": "audit-key"}, {}, "required Secret key is missing or empty: audit-key"),
    ({}, {"zos-bridge/bridge-token": "short-token-7731"}, "E_ZOS_BRIDGE_TOKEN"),
    ({}, {"zos-bridge/bridge-token": ZOS_GOOD_TOKEN + "\n"}, "E_ZOS_BRIDGE_TOKEN"),
    # The docs Pipe's secret, present and shaped like the bearer.
    ({"MISSING_KEY": "pipe-secret"}, {}, "required Secret key is missing or empty: pipe-secret"),
    ({}, {"zos-pipe/pipe-secret": "short-pipe-7731"},
     ("E_ZOS_PIPE_SECRET: Secret zos-pipe key pipe-secret must be at least 32 characters, each A-Z, a-z, 0-9, "
      "'_' or '-' (no newline); the value is not shown")),
    ({}, {"zos-pipe/pipe-secret": ZOS_GOOD_PIPE + "\n"}, "E_ZOS_PIPE_SECRET"),
    ({}, {"zos-pipe/pipe-secret": ZOS_GOOD_PIPE + " x"}, "E_ZOS_PIPE_SECRET"),
    ({}, {"zos-pipe/pipe-secret": ""}, "E_ZOS_PIPE_SECRET"),
])
def test_validate_live_zos_read_secret_problems_fail(tree, env, held, message):
    _hold(tree, held)
    r = _live(tree, **_ZOS_ON, **env)
    assert r.returncode != 0
    assert message in r.stderr
    for value in (ZOS_GOOD_TOKEN, ZOS_GOOD_PIPE, "short-token-7731", "short-pipe-7731"):
        assert value not in r.stdout + r.stderr


# ------------------------------- validate runs deploy's read-only preflight

# The checks deploy.sh runs before its first cluster change that validate.sh does
# not, each with its reason. Every other check deploy runs there must be reached
# by validate.sh too, so a check added to deploy's preflight alone fails here
# (put it in a preflight.sh function both call, or list it with a reason).
DEPLOY_ONLY_PREFLIGHT = {
    "verify_registry_images": "reads the images back from the registry, which holds them only after "
                              "airgap:load; the pipeline runs validate before load",
    "check_gap_release_stage": "the gap release stage guard of the stages that write; deploy refuses "
                               "an undeclared stage before any client call, with nothing changed",
    "check_manifest_sha": "validate.sh compares IMAGE_SHA with the packed MANIFEST itself, in dry-run too",
    "describe_openwebui": "a report line, not a check",
    "refuse_rules_change": "validate reaches the same rules comparison (check_stored_layout) and only "
                           "names it: the pipeline must pass validate to build the new generation first",
    "select_release_images": "names the roles for deploy's registry read-back and rollout check; "
                             "it sets two variables and cannot refuse",
    "release_runs": "asks select_release_images' list whether this release runs a role, for the notice that "
                    "names the two Team models; a predicate that reads one variable and cannot refuse",
}
DEPLOY_FIRST_CHANGE = 'echo "==> Namespace: $NAMESPACE"\n'


def _shell_functions(text):
    """name -> body of each top-level `name() {` ... `}` shell function."""
    return {m[1]: m[2] for m in re.finditer(r"^([A-Za-z_]\w*)\(\) \{\n(.*?)^\}\n", text, re.MULTILINE | re.DOTALL)}


def _shell_code(text):
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _called(text, names):
    code = _shell_code(text)
    return {name for name in names if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", code)}


def _refusing(functions):
    """The functions that can stop a run: their body refuses or calls one that does."""
    refusing = {name for name, body in functions.items()
                if re.search(r"\bdie\b|\bexit [1-9]|\|\| exit\b", _shell_code(body))}
    while more := {name for name, body in functions.items() if name not in refusing and _called(body, refusing)}:
        refusing |= more
    return refusing


def test_validate_reaches_every_check_of_the_deploy_preflight():
    airgap = REPO / "scripts" / "airgap"
    deploy = (airgap / "deploy.sh").read_text()
    validate = (airgap / "validate.sh").read_text()
    shared = {**_shell_functions((airgap / "common.sh").read_text()),
              **_shell_functions((airgap / "image_identity.sh").read_text()),
              **_shell_functions((airgap / "preflight.sh").read_text())}
    assert deploy.count(DEPLOY_FIRST_CHANGE) == 1
    preflight, after = deploy.split(DEPLOY_FIRST_CHANGE)
    # The first half of the preflight is one function that apply.sh and drift.sh call too: read it in place,
    # or a check added there alone would pass unseen.
    assert preflight.count("\nresolve_deploy_inputs\n") == 1
    preflight = preflight.replace("\nresolve_deploy_inputs\n", "\n" + shared.pop("resolve_deploy_inputs"))
    # The boundary holds: nothing before it changes the cluster.
    for change in ("new-project", "create namespace", "helm upgrade", " delete ", " apply ", "run "):
        assert change not in _shell_code(preflight), change
    assert "new-project" in after
    # Every check runs through a shared function or an inline die: a bare client
    # or Python call there would refuse under set -e without this test seeing it.
    for line in _shell_code(preflight).splitlines():
        words = line.split()
        assert not words or words[0] not in ("python3", "$KC", "helm", "oc", "kubectl", "skopeo"), line
    checks = _called(preflight, shared)
    assert {"preflight_cluster_inputs", "preflight_render", "preflight_cluster_state"} <= checks
    assert _refusing(shared) & checks >= {"preflight_cluster_inputs", "preflight_render", "preflight_cluster_state"}
    assert set(DEPLOY_ONLY_PREFLIGHT) <= checks, "an exclusion is no longer part of deploy's preflight: drop it"
    reached = _called(validate, shared)
    missing = sorted(checks - set(DEPLOY_ONLY_PREFLIGHT) - reached)
    assert not missing, f"deploy's preflight runs checks validate.sh never reaches: {missing}"
    assert not set(DEPLOY_ONLY_PREFLIGHT) & reached, "an exclusion validate now runs: drop it"
    # The reason check_manifest_sha is excluded holds: validate's own comparison.
    assert 'die "IMAGE_SHA=$IMAGE_SHA does not match packed MANIFEST sha ($packed_sha)"' in validate
    # A refusal written inline in deploy's preflight is validate's too.
    for message in re.findall(r'\bdie "([^"]*)"', _shell_code(preflight)):
        assert message in validate, message
    # The shared preflight writes only under the work directory its caller gives it
    # (deploy: dist; validate: a temporary directory removed on exit).
    for name in ("preflight_cluster_inputs", "preflight_render", "preflight_cluster_state",
                 "check_qdrant_volume_sizes"):
        assert not re.search(r"\bdist/", _shell_code(shared[name])), name
    assert not re.search(r"\bdist/|mkdir -p dist", _shell_code(validate).replace("(see dist/MANIFEST.txt)", ""))


# --- Department model keys (docs/agent.md#caller-model-keys) ---


_DEPARTMENTS = "DEPARTMENT_KEY_GROUPS='CORP\\Storage Team=storage,CORP\\Network=network'\n"


@pytest.mark.parametrize(("env", "message"), [
    (_fails("get secret rag-group-statement"), "E_GROUP_STATEMENT_SECRET: DEPARTMENT_KEY_GROUPS is set"),
    ({"MISSING_KEY": "network"}, "required Secret key is missing or empty: network"),
], ids=["no-group-statement", "one-department-without-its-key"])
def test_validate_live_reads_every_department_key(tree, env, message):
    """The agent pod cannot start without the Secret, and a user's department is known only from the
    signed statement of their groups. No refusal shows a group."""
    r = _live(tree, **OWUI_OPERATOR_ENV, AIRGAP_ENV=_write_env_file(tree, _DEPARTMENTS), **env)
    assert r.returncode != 0
    assert message in r.stderr and "CORP" not in r.stderr


def test_validate_refuses_a_department_group_name_that_sh_would_change(tree):
    """A wrong name matches no group."""
    r = _run(tree, {**OWUI_OPERATOR_ENV, "AIRGAP_ENV": _write_env_file(tree, _DEPARTMENTS.replace("'", "").replace(" Team", ""))})
    assert r.returncode != 0
    assert "line 1, DEPARTMENT_KEY_GROUPS: has a backslash outside single quotes" in r.stderr
    assert "CORP" not in r.stderr


# --- Tool-directed research (ADR-0017 D10): default off ---

# The mode with one tool listed, as an operator selects it: the entry has its own Secret.
_TOOLS_ON = {"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "dataset_read",
             "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe"}
# Open WebUI on, z/OS reads off and no z/OS key set, the manuals search listed.
_TOOLS_ALONE = {**OWUI_OPERATOR_ENV, **_TOOLS_ON, "TOOL_RESEARCH_TOOLS": "manuals_search", "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit"}


def _reports(tree, **env):
    """The summary and the live cluster checks of one selection."""
    r = _live_stage(tree, env, "summary", "cluster", first="validate_model_config\nresolve_observability\n")
    assert r.returncode == 0, r.stderr
    assert r.stderr == ""
    return r.stdout


@pytest.mark.parametrize("env", [{}, _ZOS_ON, {**_ZOS_ON, "TOOL_RESEARCH_ENABLED": "false"}], ids=["nothing-on", "zos-reads", "said-off"])
def test_validate_names_the_tool_research_settings_kept_while_the_mode_is_off_and_nothing_else_changes(tree, env):
    before = _reports(tree, **env)
    assert "ool research" not in before
    kept = {key: value for key, value in _NAMED_WHILE_OFF.items() if key.startswith("TOOL_RESEARCH_")}
    idle = "".join(f"    Notice: {key} has no effect on the service: TOOL_RESEARCH_ENABLED is off\n" for key in kept)
    after = _reports(tree, **env, **kept)
    assert after.count(idle) == 1 and after.replace(idle, "") == before


def test_validate_reports_tool_research_in_one_line_while_on(tree, everything):
    """With the read listed and the entry's Secret in place, validate says what it said before: the
    mode's summary line and nothing more."""
    on = _reports(tree, **_ZOS_ON, **_TOOLS_ON)
    (line,) = [row for row in on.splitlines() if "Tool research:" in row]
    assert line.startswith("    Tool research:     on (TOOL_RESEARCH_ENABLED=true), tools dataset_read; ")
    assert on.replace(line + "\n", "") == _reports(tree, **_ZOS_ON)
    assert ("    Tool research:     on (TOOL_RESEARCH_ENABLED=true), tools dataset_read,manuals_search,read_file,read_job_log; "
            in everything.dry.out)
    assert "    Tool research:     on (TOOL_RESEARCH_ENABLED=true), tools none; " in _summary(tree, {"TOOL_RESEARCH_ENABLED": "true"}).stdout


def test_validate_accepts_the_operator_lanes_tool_research_airgap_env_and_states_both_tools(tree, tmp_path_factory):
    """The Open WebUI operator lane's airgap.env as its closing step leaves it, read from the
    file: validate accepts it and its summary has the line the lane then looks for in the
    validate log (the workflow's own pattern), with both tools."""
    _openwebui_tree(tree)
    text, _site = operator_lane_tool_env(tmp_path_factory.mktemp("owui-state"), {
        "INTERNAL_REGISTRY": "reg.internal:5000", "NAMESPACE": "mainframe-rag", "STORAGE_CLASS": "standard",
        "IMAGE_SHA": IMAGE_SHA, "EMBED_MODEL": "mock-embed", "EMBED_MODEL_REVISION": "mock-embed@ci",
        "DENSE_DIM": "1024", "CORPUS_PVC": "corpus"})
    for line in ("ZOS_READ_SECRET=rag-mcp-ftp", "ZOS_BRIDGE_TOKEN_SECRET=rag-zos-bridge",
                 "ZOS_READ_PIPE_SECRET=rag-zos-pipe", "TOOL_RESEARCH_PIPE_SECRET=rag-tools-pipe"):
        assert f"\n{line}\n" in text, line
    r = _run(tree, {"AIRGAP_ENV": _write_env_file(tree, text), "OPENWEBUI_ENABLED": None, "EMBED_MODEL": None,
                    "DENSE_DIM": None, "EMBED_MODEL_REVISION": None, "EMBED_BASE_URL": None})
    assert r.returncode == 0, r.stderr
    assert "z/OS reads:        on: Deployment rag-mcp-ftp (1 replica, agent image), plain transport, tools dataset_read" in r.stdout
    workflow = (REPO / ".github/workflows/e2e.yml").read_text()
    looked_for = re.search(r"grep -qE '([^']+)' \"\$OWUI_STATE/logs/validate-tools\.log\"", workflow)
    assert looked_for and re.search(looked_for.group(1), r.stdout), "the lane's pattern is validate's summary line"


@pytest.mark.parametrize(("env", "message"), [
    # The selection's refusals are the mapper's table (test_map_values.py): one row links validate to
    # it; the others are what validate prints and the names and switch value the shell reads itself.
    ({"TOOL_RESEARCH_TOOLS": "dataset_read,zq_write"},
     ("TOOL_RESEARCH_TOOLS must be a subset of dataset_read, manuals_search, splunk_search, read_file, read_job_log, "
      "member_list, job_status, jes_spool_read, splunk_explore, dataset_list, dataset_lines, search_code, "
      "list_repository_tree, list_pipelines, list_pipeline_jobs (ADR-0017 D3); tool names are not shown")),
    ({"TOOL_RESEARCH_PIPE_SECRET": "zos-pipe"},
     ("TOOL_RESEARCH_PIPE_SECRET must differ from ZOS_READ_SECRET, ZOS_BRIDGE_TOKEN_SECRET, ZOS_READ_PIPE_SECRET, "
      "ZOS_READ_AUDIT_SECRET and TOOL_RESEARCH_AUDIT_SECRET: the entry's secret has its own Secret, rotation and "
      "readers")),
    ({"TOOL_RESEARCH_PIPE_SECRET": "Tools_Pipe"}, "TOOL_RESEARCH_PIPE_SECRET must be a DNS-subdomain"),
    ({"TOOL_RESEARCH_ENABLED": "maybe"}, "TOOL_RESEARCH_ENABLED"),
])
def test_validate_refuses_an_invalid_tool_research_selection(tree, env, message):
    r = _zos_validate(tree, **{**_TOOLS_ON, **env})
    assert r.returncode != 0
    assert message in r.stderr
    assert "==> 1. " in r.stdout and "==> 2. " not in r.stdout
    # validate checks the selection (validate_model_config) before its summary, so a refused
    # value is not printed there either.
    assert "zq_write" not in r.stdout + r.stderr
    assert "Tool research:" not in r.stdout


def test_validate_live_accepts_the_manuals_search_alone_with_zos_reads_off(tree):
    """ADR-0017 D4: the manuals search needs nothing of the z/OS read. No z/OS key is set and reads
    stay off; the group statement's Secret, which only a live source needs, is not asked for, and the
    audit-tag key is read under the data key the operator names. No secret is shown."""
    r = _run(_openwebui_tree(tree), {**_TOOLS_ALONE, "AIRGAP_DRYRUN": "0", "TOOL_RESEARCH_AUDIT_SECRET_KEY": "tag-key",
                                     "MISSING_KEY": "audit-key", **_fails("get secret rag-group-statement")})
    assert r.returncode == 0, r.stderr
    assert "Group statement" not in r.stdout
    assert "    z/OS reads:        off (ZOS_READ_ENABLED=false)" in r.stdout
    assert "    Tool research:     on (TOOL_RESEARCH_ENABLED=true), tools manuals_search; " in r.stdout
    shown = (r.stdout + r.stderr).replace(str(tree), "")  # the folder's name is the caller's
    assert TOOLS_GOOD_ENTRY not in shown and "zos-" not in shown


_NOT_SHOWN = "must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"


@pytest.mark.parametrize(("env", "entry", "message"), [
    (_fails("get secret tools-pipe"), None,
     "Secret 'tools-pipe' not found in namespace 'mainframe-rag' — create it (key pipe-secret) before TOOL_RESEARCH_TOOLS lists a tool"),
    (_fails("get secret tools-pipe", text=FORBIDDEN), None, "may not read Secret 'tools-pipe'"),
    ({"MISSING_KEY": "pipe-secret"}, None, "required Secret key is missing or empty: pipe-secret"),
    ({"MISSING_KEY": "audit-key"}, None, "required Secret key is missing or empty: audit-key"),
    ({"TOOL_RESEARCH_AUDIT_SECRET_KEY": "tag-key", "MISSING_KEY": "tag-key"}, None,
     "required Secret key is missing or empty: tag-key"),
    ({}, "short-entry-7731", f"E_TOOL_RESEARCH_PIPE_SECRET: Secret tools-pipe key pipe-secret {_NOT_SHOWN}"),
    ({}, TOOLS_GOOD_ENTRY + "\n", "E_TOOL_RESEARCH_PIPE_SECRET: "),
    ({}, TOOLS_GOOD_ENTRY + " x", "E_TOOL_RESEARCH_PIPE_SECRET: "),
    ({}, "", "E_TOOL_RESEARCH_PIPE_SECRET: "),
])
def test_validate_live_tool_research_secret_problems_fail(tree, env, entry, message):
    """The entry's own Secret, checked like the read's Pipe secret, with z/OS reads off."""
    if entry is not None:
        _hold(tree, {"tools-pipe/pipe-secret": entry})
    r = _live(tree, **{**_TOOLS_ALONE, **env})
    assert r.returncode != 0
    assert message in r.stderr
    assert TOOLS_GOOD_ENTRY not in r.stdout + r.stderr and "short-entry-7731" not in r.stdout + r.stderr


# The agent's own bearer at each gateway (ADR-0017 D4), in its own Secret, checked whenever it is named: a site
# prepares the Secret before it lists a tool.
def _agent_secret(tree, name, **env):
    on = {"splunk": _splunk_on, "gitlab": _gitlab_on}[name](tree)
    return _live(tree, **{**on, **_TOOLS_ALONE, f"TOOL_RESEARCH_{name.upper()}_SECRET": f"tools-{name}", **env})


def _agent_secret_reused(name, key, holder):
    return (f"E_TOOL_RESEARCH_{name.upper()}_SECRET_REUSED: Secret tools-{name} key agent-secret holds the value of Secret "
            f"{name}-gw key {key}: the agent's bearer at the {holder}; neither value is shown")


@pytest.mark.parametrize(("name", "env", "agent", "message"), [
    ("splunk", _fails("get secret tools-splunk"), None,
     ("Secret 'tools-splunk' not found in namespace 'mainframe-rag' — create it (key agent-secret), or unset "
      "TOOL_RESEARCH_SPLUNK_SECRET")),
    ("splunk", {"MISSING_KEY": "agent-secret"}, None, "required Secret key is missing or empty: agent-secret"),
    ("splunk", {}, "short-agent-7731", f"E_TOOL_RESEARCH_SPLUNK_SECRET: Secret tools-splunk key agent-secret {_NOT_SHOWN}"),
    ("splunk", {}, SPLUNK_GOOD_BEARER,
     _agent_secret_reused("splunk", "bearer-secret", "Splunk gateway is its own, never Open WebUI's (ADR-0017 D4)")),
    ("gitlab", _fails("get secret tools-gitlab"), None,
     ("Secret 'tools-gitlab' not found in namespace 'mainframe-rag' — create it (key agent-secret), or unset "
      "TOOL_RESEARCH_GITLAB_SECRET")),
    ("gitlab", _fails("get secret tools-gitlab", text=FORBIDDEN), None, "this identity may not read Secret 'tools-gitlab'"),
    ("gitlab", {"MISSING_KEY": "agent-secret"}, None, "required Secret key is missing or empty: agent-secret"),
    ("gitlab", {}, "short-agent-7731", f"E_TOOL_RESEARCH_GITLAB_SECRET: Secret tools-gitlab key agent-secret {_NOT_SHOWN}"),
    ("gitlab", {}, SPLUNK_GOOD_BEARER,
     _agent_secret_reused("gitlab", "bearer-secret", "GitLab gateway is its own, never Open WebUI's (ADR-0017 D4)")),
    # The agent never holds the GitLab token, in either mode: only the gateway does.
    ("gitlab", {}, GITLAB_GOOD_TOKEN,
     _agent_secret_reused("gitlab", "gitlab-token",
                          "GitLab gateway is never the gateway's GitLab token (ADR-0017 D4; ADR-0014 D3)")),
])
def test_validate_live_refuses_a_bad_agent_secret_at_a_gateway(tree, name, env, agent, message):
    if agent is not None:
        _hold(tree, {f"tools-{name}/agent-secret": agent})
    r = _agent_secret(tree, name, **env)
    assert r.returncode != 0
    assert message in r.stderr
    for value in (TOOLS_GOOD_AGENT, SPLUNK_GOOD_BEARER, GITLAB_GOOD_TOKEN, "short-agent-7731"):
        assert value not in r.stdout + r.stderr, value


@pytest.mark.parametrize("name", ["splunk", "gitlab"])
def test_validate_live_reads_nothing_of_an_agent_secret_that_is_not_named(tree, name):
    r = _agent_secret(tree, name, **{f"TOOL_RESEARCH_{name.upper()}_SECRET": "", "MISSING_KEY": "agent-secret",
                                     **_fails(f"get secret tools-{name}")})
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize(("reads", "named", "held", "refused"), [
    (True, True, TOOLS_GOOD_ENTRY, True),
    # Reads off, the read's Secret named and holding the entry's value: refused now.
    (False, True, TOOLS_GOOD_ENTRY, True),
    # Two values, or a named Secret that holds nothing yet: accepted with reads off.
    (False, True, ZOS_GOOD_PIPE, False),
    (False, True, "", False),
    # Not named while reads are off, there is no value to compare: the run that switches reads on refuses.
    (False, False, TOOLS_GOOD_ENTRY, False),
], ids=["reads-on", "reads-off", "two-values", "nothing-yet", "not-named"])
def test_validate_live_refuses_one_value_in_both_pipe_secrets(tree, reads, named, held, refused):
    """Both secrets travel in one header, so one value in both would let each request pass as the
    other: the two are compared whenever both Secrets are named, and neither is shown."""
    _hold(tree, {"zos-pipe/pipe-secret": held})
    env = {**_ZOS_ON, **_TOOLS_ON} if reads else {**_TOOLS_ALONE, **({"ZOS_READ_PIPE_SECRET": "zos-pipe"} if named else {})}
    r = _live(tree, **env)
    assert (r.returncode != 0) is refused, r.stderr
    assert ("E_TOOL_RESEARCH_PIPE_SECRET_REUSED: Secret tools-pipe key pipe-secret holds the value of Secret "
            "zos-pipe key pipe-secret: the tool-research entry has a secret of its own, rotated apart from the "
            "z/OS read's (ADR-0017 D4); neither value is shown" in r.stderr) is refused
    assert TOOLS_GOOD_ENTRY not in r.stdout + r.stderr and ZOS_GOOD_PIPE not in r.stdout + r.stderr


_TOOLS_START_UP = ("TOOL_RESEARCH_ENABLED=true needs REQUEST_DEADLINE_S above 252: the agent refuses to start unless "
                   "its stage budget (20 s) plus its answer reserve (232 s) is strictly below the request deadline "
                   "(ADR-0017 D2, D6), and REQUEST_DEADLINE_S stays below 300. Set REQUEST_DEADLINE_S, or set "
                   "TOOL_RESEARCH_ENABLED=false")


def test_validate_refuses_a_request_deadline_the_agent_would_not_start_with(tree):
    """ADR-0017 D2, D6: with the mode on the agent refuses to start unless its stage budget
    and its answer reserve fit strictly below the request deadline, whatever tools are listed.
    validate says so, naming the keys, instead of a rollout that never completes. The 252
    boundary; the table per tool list, deadline and timeout is test_map_values.py's."""
    r = _zos_validate(tree, **_TOOLS_ON, REQUEST_DEADLINE_S="252")
    assert r.returncode != 0
    assert _TOOLS_START_UP in r.stderr
    assert "Tool research:" not in r.stdout
    for secret in (ZOS_GOOD_TOKEN, ZOS_GOOD_PIPE, "zos-pipe", "zos-audit"):
        assert secret not in r.stdout + r.stderr


def test_validate_accepts_a_request_deadline_the_agent_starts_with(tree):
    """The 253 boundary; the run with everything on has the chart's default deadline."""
    r = _summary(tree, {**_ZOS_ON, **_TOOLS_ON, "REQUEST_DEADLINE_S": "253"}, "validate_model_config\n")
    assert r.returncode == 0, r.stderr
    assert "    Tool research:     on (TOOL_RESEARCH_ENABLED=true), tools dataset_read; " in r.stdout


def test_validate_refuses_a_research_stage_budget_the_agent_would_not_start_with(tree):
    """ADR-0013 D4: with research mode on the agent refuses to start unless its stage budget
    plus the timeouts of one search is strictly below the request deadline. validate says so
    with the seconds in effect, instead of a rollout whose pods exit at start-up. The sums with
    rerank; every other budget and deadline is test_map_values.py's."""
    r = _run(tree, {"RESEARCH_MODE_ENABLED": "true", "RESEARCH_STAGE_BUDGET_S": "120", "REQUEST_DEADLINE_S": "215",
                    "RERANK_ENABLED": "true"})
    assert r.returncode != 0
    assert ("FAIL: RESEARCH_MODE_ENABLED=true needs REQUEST_DEADLINE_S above 215: the agent refuses to start "
            "unless its research stage budget (120 s) plus the timeouts of one search (95 s) is strictly "
            "below the request deadline (ADR-0013 D4), and REQUEST_DEADLINE_S stays below 300. Set "
            "REQUEST_DEADLINE_S, or set RESEARCH_MODE_ENABLED=false\n") in r.stderr
    assert "ite tunables" not in r.stdout


def test_validate_names_the_site_tunables_that_are_set_and_says_nothing_when_none_is(tree):
    """One block from the registry (scripts/airgap/tunables.py): the set keys as KEY=value,
    then the measured ones away from their default. A refused value is printed nowhere."""
    from scripts.airgap import operator_keys, tunables

    chosen = {}
    for klass in tunables.CLASSES:
        entry = next(item for item in tunables.TUNABLES if item.klass == klass and item.kind == "int")
        chosen[entry.name] = str(entry.minimum if entry.default != entry.minimum else entry.maximum)
    block = tunables.describe(chosen)
    assert len(block) == 2
    plain = _summary(tree, {}, "validate_model_config\n")
    assert plain.returncode == 0, plain.stderr
    assert "tunables" not in (plain.stdout + plain.stderr).lower()
    # The keys that are set and change nothing follow, once, as airgap:config check names them.
    r = _summary(tree, {**chosen, "RERANK_MODEL": "m"}, "validate_model_config\n")
    assert r.returncode == 0, r.stderr
    idle = operator_keys.keys_without_effect({**chosen, "RERANK_MODEL": "m"})
    assert "RERANK_MODEL has no effect on the service: RERANK_ENABLED is off" in idle
    shown = "".join([*(f"    {line}\n" for line in block), *(f"    Notice: {line}\n" for line in idle)])
    assert r.stdout.count(shown) == 1 and len(r.stdout.splitlines()) == len((plain.stdout + shown).splitlines())
    assert " has no effect " not in plain.stdout + plain.stderr + r.stderr
    entry = tunables.BY_NAME[next(iter(chosen))]
    bad = _run(tree, {**chosen, entry.name: "zz-supplied-zz"})
    assert bad.returncode != 0 and f"FAIL: {entry.message()}\n" in bad.stderr
    assert "zz-supplied-zz" not in bad.stdout + bad.stderr and "ite tunables" not in bad.stdout


# Expected text written from the required behaviour, not copied from the script.
PEERS_REQUIRED = (
    "FAIL: QDRANT_PEER_URLS is empty but the collection distribution policy is not 1/1/1: "
    "an ingest would refuse to publish, because replica placement is certified only through "
    "direct peer endpoints. Set QDRANT_PEER_URLS to every Qdrant peer's direct REST URL, "
    "comma-separated (airgap.env.example shows the form), or select 1/1/1 for a one-node "
    "install (docs/deploy.md#collection-policy)"
)


@pytest.mark.parametrize(
    ("policy", "peers", "refused"),
    [
        (("6", "3", "2"), None, True),  # the production preset, key unset
        (("6", "1", "1"), " , \t", True),  # no replication, a list of blanks only
        (("6", "3", "2"), "\u00a0", True),  # a lone non-breaking space: blank to the ingest
        (("6", "3", "2"), "\u2003,\u00a0", True),  # blanks beyond ASCII between commas
        (("6", "3", "2"), "\u00a0http://q0:6333\u00a0,\u2003", False),  # one endpoint among such blanks
        (("01", "1", "1"), "", False),  # the one-node profile, written with a leading zero
        (("6", "3", "2"), "http://q0:6333,http://q1:6333,http://q2:6333", False),
    ],
)
def test_validate_refuses_a_distributed_policy_without_peer_endpoints_as_the_ingest_does(
    tree, policy, peers, refused
):
    """Validation refuses exactly the operator input the ingest itself refuses before
    reading the corpus; every other row passes as before."""
    from rosetta.config import Settings
    from rosetta.ingest.run_ingest import placement_lacks_peer_endpoints

    env = dict(zip(
        ("QDRANT_SHARD_NUMBER", "QDRANT_REPLICATION_FACTOR", "QDRANT_WRITE_CONSISTENCY_FACTOR"),
        policy, strict=True,
    ))
    env["QDRANT_PEER_URLS"] = peers
    # A refusal comes before anything that costs a process, so the whole script shows it.
    r = _run(tree, env) if refused else _stage(tree, env, first="validate_collection_policy required\nrefuse_policy_without_peers\n")
    if refused:
        assert r.returncode == 1
        assert r.stderr.strip().splitlines()[-1] == PEERS_REQUIRED
    else:
        assert r.returncode == 0, r.stderr
        assert PEERS_REQUIRED not in r.stderr
    job = Settings(
        _env_file=None,
        qdrant_shard_number=int(policy[0]),
        qdrant_replication_factor=int(policy[1]),
        qdrant_write_consistency_factor=int(policy[2]),
        qdrant_peer_urls=peers,
    )
    assert placement_lacks_peer_endpoints(job) is refused