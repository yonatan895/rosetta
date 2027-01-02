"""Operator key registry (`scripts/airgap/operator_keys.py`) and airgap:config show/check.

The registry stays in exact sync with common.sh, taskfiles/airgap.yml,
airgap.env.example and the extension-surface fixture. Every OPERATOR_ENV_KEYS
entry set only in airgap.env reaches map_values.py and model_config.py, while
CI_REHEARSAL, AIRGAP_UNVERIFIED_CHECKOUT and GAP_* stay process-env-only.
"""

from __future__ import annotations

import ast
import builtins
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers_airgap import (
    CHECKED_FILES,
    MODEL_CONFIG_FILES,
    REPO,
    STUB_TOOL,
    connected_checkout,
    copy_chart,
    copy_repo_files,
    install_rendering_helm,
    make_bin_tree,
    run_sh,
    system_path,
    write_stub,
)
from tests.helpers_posix_shells import posix_shells

REGISTRY = REPO / "scripts" / "airgap" / "operator_keys.py"
CONFIG_TOOL = REPO / "scripts" / "airgap" / "config_tool.py"


def _run_isolated_py(script: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if env:
        clean_env.update(env)
    return subprocess.run(
        [sys.executable, "-I", str(script), *args],
        cwd=REPO,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )


# ------------------------------------------------------------------ Registry & Sync


def test_registry_and_config_tool_are_stdlib_only_under_python_I():
    for script in (REGISTRY, CONFIG_TOOL):
        r = _run_isolated_py(script, "--help")
        assert r.returncode == 0, f"{script.name} failed under python3 -I: {r.stderr}"
    r = _run_isolated_py(REGISTRY, "--check")
    assert r.returncode == 0, f"operator_keys --check failed:\n{r.stdout}\n{r.stderr}"


# The operator's host runs these with its own python3, 3.9 or newer (pyproject.toml, the note
# on bastion scripts); the documented bastion pod's 3.14 would hide a newer construct.
def _named_by_operator_scripts() -> set[Path]:
    """The files beyond scripts/airgap that its scripts name: run, loaded or read by path. One under /app/ runs in a pod."""
    found = set()
    for path in (REPO / "scripts" / "airgap").iterdir():
        if path.suffix in (".py", ".sh") and path.name != "pack.sh":  # that one runs where the bundle is made
            text = path.read_text(encoding="utf-8")
            found |= {REPO / one for one in re.findall(r"(?<![\w/])(?:\$REPO_ROOT/)?((?:src|scripts)/[\w/]+\.py)", text)}
            found |= {REPO.joinpath("src", "rosetta", *re.findall(r'"([\w.]+)"', one))
                      for one in re.findall(r'"src"(?:,| /) "rosetta"((?:(?:,| /) "[\w.]+")+)', text)}
    return {one for one in found if one.is_file()}


HOST_PYTHON_SCRIPTS = sorted({*(REPO / "scripts" / "airgap").glob("*.py"), *_named_by_operator_scripts(),
                              # What those import: site_tools.py, model_config.py (_splunk_file) and release.py.
                              *(REPO / "src" / "rosetta" / "site_tools" / name for name in ("contract.py", "child.py", "runs.py", "syscalls.py")),
                              *(REPO / "src" / "rosetta" / "gateways" / name for name in ("config_file.py", "splunk_file.py", "splunk_catalogue.py")),
                              *(REPO / "scripts" / "gap" / name for name in ("allowlist.py", "sign_vault.py"))})
# The registry, the tunables it reads and the scripts that import them: standard library only.
HOST_PYTHON_IMPORT_CHAIN = ("tunables", "model_config", "operator_keys", "map_values", "config_tool")


def _evaluated_type_unions(tree: ast.Module) -> list[tuple[int, str]]:
    """`X | Y` between types where Python evaluates it (TypeError before 3.10): everywhere
    but an annotation of a module with `from __future__ import annotations`."""
    deferred = any(isinstance(node, ast.ImportFrom) and node.module == "__future__"
                   and any(alias.name == "annotations" for alias in node.names) for node in tree.body)
    annotations: set[int] = set()
    for node in ast.walk(tree) if deferred else ():
        for field in ("annotation", "returns"):
            held = getattr(node, field, None)
            if isinstance(held, ast.AST):
                annotations.update(id(part) for part in ast.walk(held))

    def is_type(node: ast.expr) -> bool:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return is_type(node.left) or is_type(node.right)
        if isinstance(node, ast.Subscript):
            return is_type(node.value)
        if isinstance(node, ast.Constant):
            return node.value is None
        return isinstance(node, ast.Name) and isinstance(getattr(builtins, node.id, None), type)

    unions = [node for node in ast.walk(tree) if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr)]
    inner = {id(part) for node in unions for part in (node.left, node.right)}
    return [(node.lineno, ast.unparse(node)) for node in unions
            if id(node) not in inner and id(node) not in annotations and is_type(node)]


def test_the_operator_scripts_run_on_the_hosts_python_39():
    """Each script parses as Python 3.9, gives zip() no `strict` (3.10) and evaluates no type
    union at run time (an annotation is not evaluated; a module-level alias, a cast or an
    isinstance argument is).
    With a python3.9 on PATH, that interpreter also imports the registry chain, so an
    import-time construct the reading misses fails there; without one the reading alone
    decides, and the test never skips (a skipped test fails the unit lanes)."""
    assert _evaluated_type_unions(ast.parse("from __future__ import annotations\nA = int | None\n")) == [
        (2, "int | None")]
    assert _evaluated_type_unions(ast.parse("A: int | None = None\n")) == [(1, "int | None")]
    assert _evaluated_type_unions(ast.parse(
        "from __future__ import annotations\nA: int | None = None\nB = C | frozenset({1})\n")) == []
    assert {path.name for path in HOST_PYTHON_SCRIPTS} >= {f"{name}.py" for name in HOST_PYTHON_IMPORT_CHAIN}
    found = []
    for path in HOST_PYTHON_SCRIPTS:
        source = path.read_text(encoding="utf-8")
        ast.parse(source, filename=str(path), feature_version=(3, 9))  # match, except*, 3.10+ syntax
        found += [(path.name, *union) for union in _evaluated_type_unions(ast.parse(source))]
        # Two tools of the signing factory have such a call where they read an image; the bastion has its guard and its file list of them.
        found += [(path.name, node.lineno, "zip(strict=)") for node in ast.walk(ast.parse(source)) if path.parent.name != "gap"
                  and isinstance(node, ast.Call) and ast.unparse(node.func) == "zip" and node.keywords]
    assert found == []
    # Quotes and backslashes inside f-strings, which this Python's own parser lets pass (3.12).
    newer = subprocess.run([sys.executable, "-m", "ruff", "check", "--isolated", "--no-cache", "--output-format=concise", "--target-version=py39", "--select=E9", *HOST_PYTHON_SCRIPTS],
                           capture_output=True, text=True, check=False)
    assert newer.returncode == 0, newer.stdout + newer.stderr
    python39 = sys.executable if sys.version_info[:2] == (3, 9) else shutil.which("python3.9")
    if python39 is None:
        return
    program = ("import sys; sys.path.append(sys.argv[1]); "
               + "; ".join(f"import {name}" for name in HOST_PYTHON_IMPORT_CHAIN)
               + "; model_config._splunk_file().repository_tools()")
    r = subprocess.run([python39, "-I", "-c", program, str(REPO / "scripts" / "airgap")],
                       cwd=REPO, env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr


def test_registry_entries_are_complete_and_well_typed():
    from scripts.airgap.operator_keys import (
        KEY_TYPES,
        OPERATOR_KEYS,
        OPERATOR_KEYS_BY_NAME,
        VALID_SURFACES,
    )
    from scripts.airgap.tunables import FILE_ONLY_KEYS

    assert len(OPERATOR_KEYS) >= 128
    assert len(OPERATOR_KEYS_BY_NAME) == len(OPERATOR_KEYS), "duplicate key name in registry"
    for entry in OPERATOR_KEYS:
        assert re.fullmatch(r"[A-Z][A-Z0-9_]+", entry.name), entry.name
        assert entry.section.strip(), entry.name
        assert entry.key_type in KEY_TYPES, (entry.name, entry.key_type)
        assert entry.description.strip(), entry.name
        assert entry.surfaces and entry.surfaces <= VALID_SURFACES, (entry.name, entry.surfaces)
        assert "shell_snapshot" in entry.surfaces, entry.name
        # The Task bridge does not carry a site tunable or a file-only key: one named on the task
        # command line is refused (tunables.refuse_task_variables), never dropped.
        file_only = "tunable" in entry.surfaces or entry.name in FILE_ONLY_KEYS
        assert ("task_bridge" in entry.surfaces) != file_only, entry.name
        if entry.key_type == "enum":
            assert entry.allowed_values, f"enum key {entry.name} must declare allowed_values"
        if "mapper" in entry.surfaces:
            assert entry.helm_path, f"mapper key {entry.name} must declare helm_path"


def test_registry_matches_common_sh_taskfile_example_and_extension_surface():
    from scripts.airgap.model_config import RETIRED_KEYS
    from scripts.airgap.operator_keys import (
        OPERATOR_KEYS,
        ci_only_example_keys,
        example_keys,
        operator_env_keys,
        render_taskfile_bridge,
        task_bridge_keys,
    )

    common_text = (REPO / "scripts" / "airgap" / "common.sh").read_text(encoding="utf-8")
    m = re.search(r'^OPERATOR_ENV_KEYS="([^"]+)"', common_text, re.MULTILINE)
    assert m is not None
    assert m.group(1).split() == list(operator_env_keys())

    taskfile_text = (REPO / "taskfiles" / "airgap.yml").read_text(encoding="utf-8")
    m_task = re.search(r'^\s+TASK_OP_KEYS:\s*"([^"]+)"', taskfile_text, re.MULTILINE)
    assert m_task is not None
    assert m_task.group(1).split() == list(task_bridge_keys())
    expected_block = render_taskfile_bridge()
    assert expected_block in taskfile_text, (
        "taskfiles/airgap.yml operator_env block drifted from operator_keys.render_taskfile_bridge()"
    )

    example_text = (REPO / "airgap.env.example").read_text(encoding="utf-8")
    found_example_keys = set(re.findall(r"(?m)^#?[ \t]*([A-Z][A-Z0-9_]*)=.*", example_text))
    expected_example_keys = set(example_keys()) | set(ci_only_example_keys(REPO))
    assert found_example_keys == expected_example_keys

    # Every registry section for example keys appears verbatim as `# --- <section> ---`
    example_sections = set(re.findall(r"(?m)^# --- (.+?) ---$", example_text))
    for entry in OPERATOR_KEYS:
        if "example" in entry.surfaces:
            assert entry.section in example_sections, (entry.name, entry.section)

    ext = json.loads((REPO / "tests" / "fixtures" / "extension-surface.json").read_text(encoding="utf-8"))
    assert set(ext["current"]["airgap_env_keys"]) == expected_example_keys
    assert set(ext["current"]["retired_env_keys"]) == {k for k, _, _ in RETIRED_KEYS}


def test_registry_mapper_helm_paths_match_extension_surface_chart_values():
    from scripts.airgap.operator_keys import OPERATOR_KEYS

    ext = json.loads((REPO / "tests" / "fixtures" / "extension-surface.json").read_text(encoding="utf-8"))
    chart_paths = {p.split(":", 1)[1] for p in ext["current"]["chart_values"] if p.startswith("mainframe-rag:")}
    for entry in OPERATOR_KEYS:
        if "mapper" not in entry.surfaces:
            continue
        assert entry.helm_path is not None
        # Either exact leaf path or prefix of nested paths (e.g. images.agent -> images.agent.repository)
        assert entry.helm_path in chart_paths or any(
            p.startswith(entry.helm_path + ".") for p in chart_paths
        ), f"{entry.name} declares helm_path={entry.helm_path!r} not in chart_values"


def test_every_operator_env_key_from_airgap_env_file_only_reaches_map_values_and_model_config(tmp_path):
    """Process-env-only keys (CI_REHEARSAL, AIRGAP_UNVERIFIED_CHECKOUT) assigned in
    airgap.env are never honored."""
    from scripts.airgap.operator_keys import operator_env_keys

    make_bin_tree(tmp_path, ["common.sh"])
    write_stub(tmp_path / "bin" / "helm", "#!/bin/sh\necho v4.3.0+g0000000\n")
    # The models file, the site map and the limits file are files to read, not values to pass on (their own tests below).
    keys = [key for key in operator_env_keys() if key not in ("LLM_MODELS_FILE", "SITE_MAP_FILE", "LIMITS_FILE",
                                                                     "ZOS_SYSTEMS_FILE")]

    map_log = tmp_path / "map_env.json"
    mc_log = tmp_path / "mc_env.json"
    (tmp_path / "scripts" / "airgap" / "map_values.py").write_text(
        f"import json, os\nopen({str(map_log)!r}, 'w').write(json.dumps(dict(os.environ)))\n",
        encoding="utf-8",
    )
    (tmp_path / "scripts" / "airgap" / "model_config.py").write_text(
        f"import json, os\nopen({str(mc_log)!r}, 'w').write(json.dumps(dict(os.environ)))\n",
        encoding="utf-8",
    )

    # Plain unexported assignments, plus process-env-only keys the file must not set.
    expected = {k: f"from-file-{k}" for k in keys}
    expected["AIRGAP_DRYRUN"] = "0"
    expected["AIRGAP_ENV"] = str(tmp_path / "airgap.env")
    expected["OPENWEBUI_OIDC_ALLOWED_ROLES"] = "users"
    expected["OPENWEBUI_OIDC_ADMIN_ROLES"] = "admins"
    expected["SETTINGS_PRESET"] = "recommended"
    lines = [f"{k}='{v}'" for k, v in expected.items()]
    lines.append("CI_REHEARSAL=1")
    lines.append("AIRGAP_UNVERIFIED_CHECKOUT=1")
    (tmp_path / "airgap.env").write_text("\n".join(lines) + "\n", encoding="utf-8")

    harness = tmp_path / "scripts" / "airgap" / "probe.sh"
    harness.write_text(
        "#!/bin/sh\n"
        '. "$(dirname -- "$0")/common.sh"\n'
        "validate_model_config\n"
        "map_app_values\n",
        encoding="utf-8",
    )
    # Clean caller env: no OPERATOR_ENV_KEYS entry is exported.
    env = {"PATH": system_path(tmp_path / "bin")}
    r = run_sh(harness, env, tmp_path)
    assert r.returncode == 0, f"probe failed: {r.stderr}\n{r.stdout}"

    mc_seen = json.loads(mc_log.read_text(encoding="utf-8"))
    map_seen = json.loads(map_log.read_text(encoding="utf-8"))
    for k, want in expected.items():
        if k == "AIRGAP_ENV":
            # AIRGAP_ENV assigned inside airgap.env still reaches both children.
            assert mc_seen.get(k) == want, f"model_config missed {k}"
            assert map_seen.get(k) == want, f"map_values missed {k}"
        else:
            assert mc_seen.get(k) == want, f"model_config missed {k}: got {mc_seen.get(k)!r}"
            assert map_seen.get(k) == want, f"map_values missed {k}: got {map_seen.get(k)!r}"

    # Process-env-only opt-ins assigned in airgap.env must stay empty / unhonored
    assert mc_seen.get("CI_REHEARSAL", "") == ""
    assert map_seen.get("CI_REHEARSAL", "") == ""
    assert mc_seen.get("AIRGAP_UNVERIFIED_CHECKOUT", "") == ""
    assert map_seen.get("AIRGAP_UNVERIFIED_CHECKOUT", "") == ""


# ------------------------------------------------------------------ airgap:config show & check


def _run_config_sh(tmp_path: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(tmp_path / "scripts" / "airgap" / "config.sh"), *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_config_show_groups_by_section_marks_default_vs_set_and_protects_secrets(tmp_path):
    """CLI/env > file > default precedence; secret refs shown by Secret name only;
    sensitive values redacted."""
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env_file = tmp_path / "site.env"
    env_file.write_text(
        "INTERNAL_REGISTRY=reg.site.internal/rag\n"
        "NAMESPACE=file-ns\n"
        "STORAGE_CLASS=gp3-csi\n"
        "GATEWAY_BASE_URL=https://gw.site.internal/v1\n"
        "GATEWAY_API_KEY_SECRET=site-gw-secret\n"
        "TRACE_QUERY_PASSWORD=super-secret-trace-pw\n",
        encoding="utf-8",
    )
    env = {
        "PATH": system_path(tmp_path / "bin"),
        "AIRGAP_ENV": str(env_file),
        "NAMESPACE": "cli-override-ns",
        "LLM_API_KEY": "sk-ambient-must-never-appear",
    }
    r = _run_config_sh(tmp_path, env, "show")
    assert r.returncode == 0, r.stderr
    out = r.stdout

    assert "[Internal registry (push from air-gap, pulled in-cluster)]" in out
    assert "[Target namespace / cluster]" in out
    assert "[Gateway API key (LiteLLM, all model legs)]" in out

    assert "NAMESPACE = cli-override-ns" in out
    assert "[set (env)]" in out
    assert "INTERNAL_REGISTRY = reg.site.internal/rag" in out
    assert "[set (file)]" in out
    assert "QDRANT_RELEASE = qdrant" in out
    assert "[default]" in out

    assert "GATEWAY_API_KEY_SECRET = site-gw-secret (secret-ref)" in out
    assert "TRACE_QUERY_PASSWORD = <redacted>" in out
    # The keys every site sets come first, each as its section shows it, in registry order.
    from scripts.airgap.operator_keys import site_sets_keys

    first = out.split("\n\n")[1].splitlines()
    assert first[0] == "[Keys every site sets]"
    assert [line.split(" = ")[0].strip() for line in first[1:]] == [e.name for e in site_sets_keys()]
    assert "  NAMESPACE = cli-override-ns  [set (env)]" in first and out.count("  NAMESPACE = cli-override-ns") == 2
    assert "super-secret-trace-pw" not in out + r.stderr
    assert "sk-ambient-must-never-appear" not in out + r.stderr


def test_config_check_passes_for_valid_airgap_env(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env_file = tmp_path / "valid.env"
    env_file.write_text(
        "INTERNAL_REGISTRY=reg.example.internal/rag\n"
        "NAMESPACE=mainframe-rag\n"
        "STORAGE_CLASS=gp3-csi\n"
        "EMBED_BASE_URL=https://gw.example.internal/v1\n"
        "EMBED_MODEL=embed-v1\n"
        "DENSE_DIM=4096\n"
        "EMBED_MODEL_REVISION=rev-2026-11\n"
        "OPENWEBUI_ENABLED=false\n"
        "QDRANT_SHARD_NUMBER=6\n"
        "QDRANT_REPLICATION_FACTOR=3\n"
        "QDRANT_WRITE_CONSISTENCY_FACTOR=2\n",
        encoding="utf-8",
    )
    env = {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(env_file)}
    r = _run_config_sh(tmp_path, env, "check")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "OK:" in r.stdout


def test_config_check_catches_unknown_key_with_did_you_mean(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env_file = tmp_path / "typo.env"
    env_file.write_text(
        "EMBED_MODLE=secret-value-never-echo\n"
        "INGEST_WORKER=8\n"
        "TOTALLY_UNKNOWN_XYZ=123\n",
        encoding="utf-8",
    )
    env = {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(env_file)}
    r = _run_config_sh(tmp_path, env, "check")
    assert r.returncode != 0
    combined = r.stdout + r.stderr
    assert "EMBED_MODLE" in combined and "did you mean" in combined and "EMBED_MODEL" in combined
    assert "INGEST_WORKER" in combined and "INGEST_WORKERS" in combined
    assert "TOTALLY_UNKNOWN_XYZ" in combined
    assert "secret-value-never-echo" not in combined


def test_config_check_catches_type_bound_mutual_exclusion_and_deprecated_issues(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env_file = tmp_path / "bad.env"
    env_file.write_text(
        "CHAT_MAX_TURNS=999\n"
        "REQUEST_DEADLINE_S=300\n"
        "LLM_EFFORT_TRANSPORT=invalid-transport\n"
        "CHAT_CONDENSE_ENABLED=true\n"
        "CHAT_FOLLOWUP_ANCHOR_ENABLED=true\n"
        "INGEST_AUTHORIZE_FROM_CATALOG=true\n"
        "SERVICEMONITOR_ENABLED=true\n"
        "METRICS_ENABLED=false\n"
        "EMBED_MODE=hash\n"
        "STORAGE_CLASS=nfs-csi\n"
        "OPENWEBUI_ENABLED=false\n"
        "CI_REHEARSAL=1\n",
        encoding="utf-8",
    )
    env = {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(env_file)}
    r = _run_config_sh(tmp_path, env, "check")
    assert r.returncode != 0
    combined = r.stdout + r.stderr
    assert "CHAT_MAX_TURNS" in combined
    assert "REQUEST_DEADLINE_S" in combined
    assert "LLM_EFFORT_TRANSPORT" in combined
    assert "CHAT_CONDENSE_ENABLED (retired in " in combined
    assert "INGEST_AUTHORIZE_FROM_CATALOG requires INGEST_RETIRE_DOCS" in combined
    assert "SERVICEMONITOR_ENABLED" in combined
    assert "EMBED_MODE=hash" in combined
    assert "STORAGE_CLASS" in combined
    assert "CI_REHEARSAL" in combined
    assert "invalid-transport" not in combined


@pytest.mark.parametrize("key", ["GAP_PROMOTE_IDENTITY", "GAP_REHEARSAL_INSTALLED_WORKSPACE",
                                 "GAP_REHEARSAL_KUBE_CONTEXT"])
def test_config_check_names_the_gap_stage_declarations_process_environment_only(tmp_path, key):
    """common.sh ignores an airgap.env stage declaration; config check names it as such,
    not as an unknown key."""
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env_file = tmp_path / "gap.env"
    env_file.write_text(f"OPENWEBUI_ENABLED=false\n{key}='declared-in-file'\n", encoding="utf-8")
    env = {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(env_file)}
    r = _run_config_sh(tmp_path, env, "check")
    combined = r.stdout + r.stderr
    assert r.returncode != 0, combined
    assert f"{key} is honored from the process environment only and must not be set in airgap.env" in combined
    assert "unknown key" not in combined
    assert "declared-in-file" not in combined


def test_config_check_reports_retired_keys(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env = {"PATH": system_path(tmp_path / "bin")}

    for key, val in (
        ("REGISTRY_INTERNAL", "secret-old-reg"),
        ("INGEST_ALIAS_PUBLISH", "sentinel-alias"),
        ("CHAT_CONDENSE_ENABLED", "sentinel-condense"),
    ):
        ret_file = tmp_path / f"{key}.env"
        ret_file.write_text(f"{key}={val}\nOPENWEBUI_ENABLED=false\n", encoding="utf-8")
        r = _run_config_sh(tmp_path, {**env, "AIRGAP_ENV": str(ret_file)}, "check")
        assert r.returncode != 0
        combined = r.stdout + r.stderr
        assert f"{key} (retired in " in combined
        assert val not in combined


def _validate_tree(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "validate.sh"])
    copy_chart(tmp_path)
    # validate renders the release with deploy's preflight: the Qdrant
    # values file and the pinned Helm.
    shutil.copy(REPO / "charts" / "qdrant-openshift.values.yaml", tmp_path / "charts")
    for name in ("skopeo", "helm", "kubectl", "oc"):
        write_stub(tmp_path / "bin" / name, STUB_TOOL)
    install_rendering_helm(tmp_path)


# --- The settings file is data (docs/deploy.md#settings-file) ------------------


def _settings_shell(tmp_path: Path, shell: str = "sh", *, env_file: Path | None = None,
                    **env: str) -> subprocess.CompletedProcess[bytes]:
    """common.sh loaded by `shell`; prints each variable that SHOW names, NUL-ended."""
    probe = tmp_path / "scripts" / "airgap" / "show-probe.sh"
    probe.write_text('. "$(dirname -- "$0")/common.sh"\nfor k in $SHOW; do eval "printf \'%s\\\\0\' \\"\\$$k\\""; done\n')
    return subprocess.run([shell, str(probe)], cwd=tmp_path, capture_output=True, check=False, env={
        "PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(env_file or tmp_path / "site.env"), **env})


# Every form that an example, a guide or a former release's file shows, with the value it means.
_FORMS = [
    ("NAMESPACE=mainframe-rag", "mainframe-rag"),
    ("QDRANT_RELEASE=qdrant                # helm release name", "qdrant"),
    ("STORAGE_CLASS=                       # REQUIRED", ""),
    ("  export PULL_SECRET=site-pull", "site-pull"),
    ("GATEWAY_BASE_URL=https://gw.example/v1#frag", "https://gw.example/v1#frag"),
    ("EMBED_MODEL_REVISION='rev 1 # not a comment'  # a comment", "rev 1 # not a comment"),
    ("OPENWEBUI_OIDC_ADMIN_ROLES='DOMAIN\\docs-admins'", "DOMAIN\\docs-admins"),
    ("ZOS_READ_LIBRARY_ALLOWLIST='TEAM.A$#B.LIB'", "TEAM.A$#B.LIB"),
    ("ZOS_FTP_MEMBER_FORM=\"'{dsn}({member})'\"", "'{dsn}({member})'"),
    ('LLM_EXTRA_BODY="{\\"top_k\\": 1, \\"cost\\": \\"\\$5\\"}"', '{"top_k": 1, "cost": "$5"}'),
    ("SKOPEO_ARGS=\"--retry-times 3 \\\n --debug\"", "--retry-times 3  --debug"),
    ("QDRANT_PEER_URLS='http://a:6333,\n\thttp://b:6333'", "http://a:6333,\n\thttp://b:6333"),
    ("QUERY='it'\"'\"'s here'", "it's here"),  # what shlex.quote writes
    ("QUERY_HEBREW_PREFIXES=ה,ב,ל", "ה,ב,ל"),
    ("OPENWEBUI_OIDC_SCOPES=''", ""),
]


@pytest.mark.parametrize(("shell", "end"), [(posix_shells()[-1], "\n"), ("bash", "\r\n")])
def test_each_quoting_form_reaches_the_scripts_as_written(tmp_path, shell, end):
    """Also with the line ends and the byte order mark of a Windows editor, in both shells."""
    make_bin_tree(tmp_path, ["common.sh"])
    text = "#!/bin/sh\n\n" + "".join(f"{line}\n" for line, _ in _FORMS)
    mark = b"\xef\xbb\xbf" if end == "\r\n" else b""
    (tmp_path / "site.env").write_bytes(mark + text.replace("\n", end).encode())
    names = [re.match(r"\s*(?:export )?(\w+)=", line)[1] for line, _ in _FORMS]
    done = _settings_shell(tmp_path, shell, SHOW=" ".join(names))
    assert done.returncode == 0, done.stderr
    assert done.stdout.decode().split("\0")[:-1] == [value for _, value in _FORMS]
    # The shell's own value wins, an empty one does not.
    over = _settings_shell(tmp_path, shell, SHOW="NAMESPACE PULL_SECRET", NAMESPACE="from the shell", PULL_SECRET="")
    assert over.stdout == b"from the shell\0site-pull\0"


@pytest.mark.parametrize(("line", "said"), [
    ("KC=$(touch ran)", 'line 2, KC: has a "$" that a shell would replace'),
    ('KC="`touch ran`"', "line 2, KC: has a command in backquotes"),
    ("NAMESPACE=${HOME}/canary", 'line 2, NAMESPACE: has a "$" that a shell would replace'),
    ("NAMESPACE=canary; touch ran", "line 2, NAMESPACE: has one of ; & | < > ( ) outside quotes"),
    ("NAMESPACE=canary touch ran", "line 2, NAMESPACE: has more text after the value"),
    ("NAMESPACE= canary", "line 2, NAMESPACE: has more text after the value"),
    ("NAMESPACE = canary", 'line 2, NAMESPACE: has a blank before "="'),
    ("NAMESPACE+=canary", 'line 2, NAMESPACE: adds to a value with "+="'),
    ("NAMESPACE=DOMAIN\\canary", "line 2, NAMESPACE: has a backslash outside single quotes"),
    ('NAMESPACE="DOMAIN\\canary"', "line 2, NAMESPACE: has a backslash outside single quotes"),
    ("NAMESPACE='canary'#x", 'line 2, NAMESPACE: has a "#" right after the closing quote'),
    ("SNEAKERNET_TRUSTED_PUB=~/canary.pub", 'line 2, SNEAKERNET_TRUSTED_PUB: starts a path with "~"'),
    ("NAMESPACE='canary", "line 2, NAMESPACE: opens a quote that is never closed"),
    ("NAMESPACE=can\x07ary", "line 2, NAMESPACE: has a control character"),
    ("readonly GAP_PROMOTE_IDENTITY=canary", 'line 2, GAP_PROMOTE_IDENTITY: is a shell "readonly" line'),
    ("export NAMESPACE", 'line 2: is a shell "export" line'),
    ("set -a", "line 2: sets a shell option"),
    (". ./canary.env", "line 2: reads another file"),
    ("f() { touch ran; }", "line 2: is not KEY=value"),
    ("touch ran", "line 2: is not KEY=value"),
    ("Y2FuYXJ5 =", 'line 2: has a blank before "="'),  # the end of a wrapped secret is no name to show
    ("_AIRGAP_ENV_FILE=canary", "line 2, _AIRGAP_ENV_FILE: is a name that the shell or these scripts use"),
])
def test_a_line_that_is_no_plain_setting_is_refused_before_anything_runs(tmp_path, line, said):
    """The refusal names the line and the key, never the value, and every such line at once."""
    make_bin_tree(tmp_path, ["common.sh"])
    (tmp_path / "site.env").write_text(f"NAMESPACE=ns\n{line}\nmore canary\n", encoding="utf-8")
    done = _settings_shell(tmp_path, SHOW="NAMESPACE")
    err = done.stderr.decode()
    assert done.returncode == 1 and done.stdout == b""
    assert f"  {said}" in err, err
    assert ("line 3: is not KEY=value" in err) is ("never closed" not in said), err
    assert "canary" not in err and "Y2Fu" not in err and not (tmp_path / "ran").exists()


def test_the_reader_and_the_shells_agree_on_every_line_it_accepts(tmp_path):
    """Generated lines, judged by the shells themselves: what is accepted runs nothing, says nothing
    and gives the shell's own value."""
    import random

    from scripts.airgap import env_file

    pieces = ["a", "Z", "_", "/", "=", ",", ":", "{", "}", "[", "*", "?", "!", "%", "-", ".", "#", " ", "\t", "'", '"', "\\", "$",
              "`", "~", "\n", ";", "&", "|", "<", ">", "(", ")", "ש", "é", "'x y'", '"x y"', "$A", "$#", "\\\n", '\\"', "  # c"]
    draw = random.Random(20261223)
    accepted: list[bytes] = []
    for number in range(4000):
        path = tmp_path / f"{len(accepted)}.env"
        value = "".join(draw.choice(pieces) for _ in range(draw.randint(0, 6)))
        path.write_text(f"{draw.choice(('', 'export ', '  '))}K={value}\nL={number}\n", encoding="utf-8", newline="")
        settings, problems = env_file.read(path)
        if not problems:
            values = {setting.name: setting.value for setting in settings}
            accepted.append(f"{values['K']}\0{values.get('L', '')}\0".encode())
    assert len(accepted) > 1000  # enough lines were judged
    script = f'i=0; while [ $i -lt {len(accepted)} ]; do K=; L=; . "./$i.env"; printf "%s\\0%s\\0" "$K" "$L"; i=$((i+1)); done'
    for shell in posix_shells():
        done = subprocess.run([shutil.which(shell), "-c", script], cwd=tmp_path, capture_output=True, check=False,
                              env={"PATH": "/nonexistent", "HOME": "/h", "LC_ALL": "C.UTF-8"})
        assert (done.returncode, done.stderr) == (0, b"")
        assert done.stdout == b"".join(accepted)


def _git(folder: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


@pytest.mark.parametrize("line", ["KC=./canary", "SKOPEO_ARGS=canary", "SNEAKERNET_TRUSTED_PUB=/canary.pub",
                                  "SNEAKERNET_GAP_TRUSTED_PUB=/canary.pub", "AIRGAP_BUNDLE_DIR=/canary", "PATH=/canary"])
def test_a_settings_file_in_git_names_no_program_and_no_trust_key(tmp_path, line):
    """An untracked file of the workspace keeps them, and config check says what will change."""
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    folder = tmp_path / "settings"
    folder.mkdir()
    site = folder / "site.env"
    site.write_text(f"NAMESPACE=ns\n{line}\n")
    name = line.partition("=")[0]
    _git(tmp_path, "init", "-q")
    own = _settings_shell(tmp_path, env_file=site, SHOW="NAMESPACE")
    assert (own.returncode, own.stdout) == (0, b"ns\0"), own.stderr
    check = _run_config_sh(tmp_path, {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(site)}, "check")
    assert (f"{name} is read from this file as before" in check.stdout + check.stderr) is (name != "PATH")
    _git(tmp_path, "add", "-f", "settings/site.env")
    shared = _settings_shell(tmp_path, env_file=site, SHOW="NAMESPACE")
    assert shared.returncode == 1 and shared.stdout == b""
    assert f"line 2, {name}: comes only from the shell" in shared.stderr.decode() and b"canary" not in shared.stderr
    # A typo is named as one: exported, as the other refusal says, it would still have no effect.
    site.write_text(f"NAMESPACE=ns\n{line}\nINGEST_HOLD_BEFORE_SWICH=canary\n")
    typo = _settings_shell(tmp_path, env_file=site, SHOW="NAMESPACE").stderr.decode()
    assert typo.startswith("FAIL: E_UNKNOWN_KEY: unknown key INGEST_HOLD_BEFORE_SWICH (did you mean INGEST_HOLD_BEFORE_SWITCH?)")
    assert "INGEST_HOLD_BEFORE_SWICH: comes" not in typo and "canary" not in typo
    assert f"line 2, {name}: comes only from the shell" in typo


# REQUEST_DEADLINE is one letter group away from REQUEST_DEADLINE_S, so only its use decides.
_TYPO = "REQUEST_DEADLINE=canary"


@pytest.mark.parametrize(("text", "outcome"), [
    (_TYPO, "stops"),
    (f'{_TYPO}\nLLM_EXTRA_BODY="{{\n INSIDE_A_VALUE=1\n}}"', "stops"),
    ("SITE_ROOM=1", "notice"),  # like SITE_EVAL_ROWS, but not a slip of it
    ("REQUEST_DEADLINE=", "notice"),
    ("request_deadline_s=1", "notice"),
    ("INGEST_JOB_DEADLINE_S=5", "notice"),  # the scripts' own variable
    (f"export {_TYPO}", "notice"),
    ("NAMESPACE_OLD=1", "notice"),  # a value put aside
    ("OLD_NAMESPACE=1", "notice"),
    ("EMBED_MODEL2=1", "notice"),
    ("NAMESPACES=1", "stops"),
    ("SPLUNK_TOKEN_SECRET=1", "notice"),  # in the first operator files only
    ("export CONTAINERS_REGISTRIES_CONF=/x\nKUBECONFIG=/x\nhttps_proxy=x\nSSL_CERT_FILE=/x\nPYTHONPATH=/x", None),
])
def test_only_a_name_close_to_a_key_that_nothing_can_use_stops(text, outcome, tmp_path):
    from scripts.airgap.config_tool import unknown_keys

    env_file = tmp_path / "airgap.env"
    env_file.write_text(f"NAMESPACE=ns\n{text}\n", encoding="utf-8")
    unknown, notice = unknown_keys(env_file)
    assert (len(unknown), bool(notice)) == {"stops": (1, False), "notice": (0, True), None: (0, False)}[outcome]


@pytest.mark.parametrize(("names", "stops"), [(["EMBED_MODLE"], True), (["NAMESPACE_OLD", "SITE_FLOOR", "SITE_ROOM"], False)])
def test_validate_refuses_an_unknown_key_and_only_reports_those_that_may_stand(tmp_path, names, stops):
    _validate_tree(tmp_path)
    env_file = tmp_path / "typo.env"
    env_file.write_text("".join(f"{name}=typo-value\n" for name in names), encoding="utf-8")
    env = {
        "PATH": system_path(tmp_path / "bin"),
        "AIRGAP_DRYRUN": "1",
        "AIRGAP_ENV": str(env_file),
        "IMAGE_SHA": "b" * 40,
        "INTERNAL_REGISTRY": "reg.internal:5000",
        "NAMESPACE": "mainframe-rag",
        "STORAGE_CLASS": "standard",
        "EMBED_MODEL": "ibm-granite/granite-embedding-125m-english",
        "DENSE_DIM": "768",
        "EMBED_MODEL_REVISION": "rev-1",
        "EMBED_BASE_URL": "http://vllm:8000/v1",
        "OPENWEBUI_ENABLED": "false",
        "QDRANT_SHARD_NUMBER": "1",
        "QDRANT_REPLICATION_FACTOR": "1",
        "QDRANT_WRITE_CONSISTENCY_FACTOR": "1",
    }
    connected_checkout(env, set())
    r = run_sh(tmp_path / "scripts" / "airgap" / "validate.sh", env, tmp_path)
    combined = r.stdout + r.stderr
    assert (r.returncode != 0) is stops, combined
    assert ("E_UNKNOWN_KEY" in r.stderr) is stops
    assert ("EMBED_MODEL" in r.stderr) if stops else (
        "    Notice: NAMESPACE_OLD, SITE_FLOOR and SITE_ROOM are no keys of this release; ignored unless something else "
        "reads them.\n" in r.stdout)
    assert [combined.count(name) for name in names] == [1] * len(names), "said once"
    assert "typo-value" not in combined


# Every other *.sh of the folder has to refuse a misspelt key, a new one too.
_NO_UNKNOWN_KEY_CHECK = {
    **dict.fromkeys(("common.sh", "preflight.sh", "compare.sh", "change_lock.sh", "image_identity.sh", "one_shot_job.sh"),
                    "sourced by the others"),
    "bootstrap.sh": "reads no settings file: there is no checkout yet",
    "config.sh": "only reads: `check` reports the key among all its findings, `show` lists what counts",
    "auto_deploy.sh": "stops at its marks first; its settings are in git, where no unknown name passes, and apply.sh does the work",
}


def test_every_script_refuses_a_misspelt_key_before_it_calls_anything(tmp_path):
    names = {path.name for path in (REPO / "scripts/airgap").glob("*.sh")}
    assert set(_NO_UNKNOWN_KEY_CHECK) < names
    make_bin_tree(tmp_path, sorted(names))
    shutil.copy(REPO / "charts/qdrant-openshift.values.yaml", tmp_path / "charts")
    for tool in ("kubectl", "oc", "helm", "skopeo"):
        write_stub(tmp_path / "bin" / tool, '#!/bin/sh\necho "$0 $*" >> "$CALLS"\nexit 1\n')
    env_file, calls = tmp_path / "typo.env", tmp_path / "calls"
    env_file.write_text("NAMESPACE=ns\nINGEST_HOLD_BEFORE_SWICH=canary\n", encoding="utf-8")
    refusal = ("FAIL: E_UNKNOWN_KEY: unknown key INGEST_HOLD_BEFORE_SWICH (did you mean INGEST_HOLD_BEFORE_SWITCH?). It is "
               "used nowhere in this file, so the setting would have no effect. Correct it or take it out.\n")
    env = {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(env_file), "CALLS": str(calls)}
    got = {}
    for name in sorted(names - set(_NO_UNKNOWN_KEY_CHECK)):
        # generations.sh reads its command first; the others take none.
        args = ("list",) if name == "generations.sh" else ()
        done = subprocess.run(["sh", str(tmp_path / "scripts/airgap" / name), *args], env=env, cwd=tmp_path,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
        got[name] = (done.returncode, done.stdout, done.stderr)
    want = dict.fromkeys(got, (1, "", refusal))
    want["prove.sh"] = (1, "", refusal + "NOT PROVED: stopped at the inputs (before any check)\n")
    want["drift.sh"] = (2, "", refusal + "NOT COMPARED: stopped at the inputs\n")
    want["long_answer_check.sh"] = (2, "", refusal + "LONG ANSWER CHECK NOT DONE: stopped at the inputs. This says "
                                    "nothing about long answers.\n")
    assert got == want
    assert not calls.exists()


def test_validate_clean_env_emits_no_config_check_warning(tmp_path):
    _validate_tree(tmp_path)
    env_file = tmp_path / "clean.env"
    env_file.write_text(
        "INTERNAL_REGISTRY=reg.internal:5000\n"
        "NAMESPACE=mainframe-rag\n"
        "STORAGE_CLASS=standard\n"
        "EMBED_MODEL=ibm-granite/granite-embedding-125m-english\n"
        "DENSE_DIM=768\n"
        "EMBED_MODEL_REVISION=rev-1\n"
        "EMBED_BASE_URL=http://vllm:8000/v1\n"
        "OPENWEBUI_ENABLED=false\n"
        "QDRANT_SHARD_NUMBER=1\n"
        "QDRANT_REPLICATION_FACTOR=1\n"
        "QDRANT_WRITE_CONSISTENCY_FACTOR=1\n",
        encoding="utf-8",
    )
    env = {
        "PATH": system_path(tmp_path / "bin"),
        "AIRGAP_DRYRUN": "1",
        "AIRGAP_ENV": str(env_file),
        "IMAGE_SHA": "b" * 40,
    }
    connected_checkout(env, set())
    r = run_sh(tmp_path / "scripts" / "airgap" / "validate.sh", env, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "WARNING: config check:" not in r.stdout + r.stderr


_CEILING = ("LLM_ANSWER_OUTPUT_CEILING (10752) is not above LLM_RESERVED_OUTPUT_TOKENS (2560) + "
            "LLM_THINKING_RESERVE_TOKENS_{} (8192)")


@pytest.mark.parametrize(("site", "models", "said"), [
    ({"ANSWER_HIT_LIMIT": "48", "RERANK_MODEL": "m", "RERANK_CANDIDATES": "100", "RESEARCH_SELECT_ENABLED": "true",
      "ANSWER_EXPAND_ENABLED": "false", "ANSWER_WINDOW_ENABLED": "true", "CHAT_FOLLOWUP_ANCHOR_ENABLED": "false",
      "CHAT_FOLLOWUP_TOPIC_ENABLED": "true", "LLM_ANSWER_OUTPUT_CEILING": "10752", "LLM_EFFORT_TRANSPORT": "none",
      "LLM_REASONING_EFFORT_COMPLEX": "high", "ZOS_READ_ENABLED": "true", "ZOS_FTP_CA_FILE": "ca.pem",
      "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "manuals_search,dataset_read",
      "TOOL_RESEARCH_MAX_SEARCHES": "2", "TOOL_RESEARCH_LISTING_ROWS": "50", "TOOL_RESEARCH_GUIDANCE_ENABLED": "true",
      "TOOL_RESEARCH_REPLAN_ENABLED": "true", "OTEL_EXPORTER_OTLP_ENDPOINT": "off", "OTEL_SERVICE_NAME": "docs"}, [], {
        # On by default, and stopped by the deeper hit limit alone.
        "ANSWER_SELECT_ENABLED": "ANSWER_SELECT_CANDIDATES (40) is not above ANSWER_HIT_LIMIT (48)",
        "RERANK_MODEL": "RERANK_ENABLED is off",
        "RERANK_CANDIDATES": "RERANK_ENABLED is off",
        "RESEARCH_SELECT_ENABLED": "RESEARCH_MODE_ENABLED is off",
        "ANSWER_WINDOW_ENABLED": "ANSWER_EXPAND_ENABLED is off",
        "CHAT_FOLLOWUP_TOPIC_ENABLED": "CHAT_FOLLOWUP_ANCHOR_ENABLED is off",
        "LLM_ANSWER_OUTPUT_CEILING": f"{_CEILING.format('SIMPLE')} and {_CEILING.format('COMPLEX')}",
        "LLM_REASONING_EFFORT_COMPLEX": "LLM_EFFORT_TRANSPORT is none",
        "ZOS_FTP_CA_FILE": "ZOS_FTP_TRANSPORT_MODE is not set",
        "TOOL_RESEARCH_LISTING_ROWS": "TOOL_RESEARCH_TOOLS does not name member_list, dataset_list or uss_list",
        "TOOL_RESEARCH_REPLAN_ENABLED": "TOOL_RESEARCH_GUIDANCE_ENABLED is on",
        "OTEL_SERVICE_NAME": "OTEL_EXPORTER_OTLP_ENDPOINT is off",
    }),
    # Above one of the two sums is enough; 0 is off; of a value that its owner refuses nothing more is said.
    ({"LLM_ANSWER_OUTPUT_CEILING": "10752", "LLM_THINKING_RESERVE_TOKENS_SIMPLE": "8191", "INVESTIGATION_READS": "0",
      "RERANK_ENABLED": "perhaps", "RERANK_CANDIDATES": "100", "OTEL_SERVICE_NAME": "docs"}, [], {}),
    # A key of the site (the selection) acts while one model uses it; a key of a model is judged for that model.
    ({}, [{"ANSWER_HIT_LIMIT": "48", "LLM_REASONING_EFFORT_COMPLEX": "high"},
          {"LLM_EFFORT_TRANSPORT": "none", "LLM_REASONING_EFFORT_COMPLEX": "high"}],
     {"models.b: LLM_REASONING_EFFORT_COMPLEX": "LLM_EFFORT_TRANSPORT is none"}),
], ids=["reasons", "nothing-to-say", "models"])
def test_config_check_names_each_key_that_is_set_and_changes_nothing(site, models, said):
    """The conditions are those of the code that uses the key; the lines are warnings, never errors."""
    from scripts.airgap import config_tool, tunables

    if models:
        site = {**site, **models[0], tunables.MODELS_ENV: json.dumps({
            "keys": sorted({key for own in models for key in own}),
            "models": [{"id": name, "label": name, "settings": own} for name, own in zip("ab", models, strict=True)]})}
    warnings = config_tool.check_config({"OPENWEBUI_ENABLED": "false", **site})[1]
    between = " has no effect on the service: "
    assert dict(line.split(between) for line in warnings if between in line) == said


def test_registry_chart_env_declarations_exist_in_chart_templates():
    from scripts.airgap.operator_keys import OPERATOR_KEYS

    templates = REPO / "charts" / "rosetta" / "templates"
    templates_text = "\n".join(
        p.read_text(encoding="utf-8") for p in sorted([*templates.glob("*.yaml"), *templates.glob("*.tpl")])
    )
    for entry in OPERATOR_KEYS:
        if "chart_env" not in entry.surfaces:
            continue
        assert entry.chart_env, f"{entry.name} declares chart_env surface without env var names"
        for var in entry.chart_env:
            assert var in templates_text, f"{entry.name} chart_env {var!r} not found in chart templates"


def test_operator_keys_check_detects_surface_drift(tmp_path):
    from scripts.airgap.operator_keys import check_sync

    copy_repo_files(tmp_path, *CHECKED_FILES)
    assert check_sync(tmp_path) == []

    common = tmp_path / "scripts/airgap/common.sh"
    before = common.read_text(encoding="utf-8")
    assert before.count("\nTRACE_TIMEOUT\n") == 1  # only in OPERATOR_ENV_KEYS
    common.write_text(before.replace("\nTRACE_TIMEOUT\n", "\n"), encoding="utf-8")
    findings = check_sync(tmp_path)
    assert any("OPERATOR_ENV_KEYS" in f and "TRACE_TIMEOUT" in f for f in findings)

    # Drop a key from _RETIRED_ENV_KEYS in common.sh: the exported retired-key
    # guard must match model_config.RETIRED_KEYS, not a hand-kept copy.
    before = common.read_text(encoding="utf-8")
    assert before.count(" UI_ENABLED VLLM_BASE_URL ") == 1
    common.write_text(before.replace(" UI_ENABLED VLLM_BASE_URL ", " UI_ENABLED "), encoding="utf-8")
    findings = check_sync(tmp_path)
    assert any("_RETIRED_ENV_KEYS" in f and "VLLM_BASE_URL" in f for f in findings)

    # The keys-every-site-sets list is generated from the registry's flags, and a live example
    # line belongs to one of those keys.
    example = tmp_path / "airgap.env.example"
    before = example.read_text(encoding="utf-8")
    assert before.count("#   QDRANT_PEER_URLS ") == 1
    example.write_text(before.replace("#   QDRANT_PEER_URLS ", "#   QDRANT_PEER_URL "), encoding="utf-8")
    assert any("keys-every-site-sets block" in f for f in check_sync(tmp_path))
    example.write_text(before + "TRACE_TIMEOUT=30\n", encoding="utf-8")
    assert any(f.startswith("airgap.env.example: TRACE_TIMEOUT has a live line") for f in check_sync(tmp_path))


@pytest.mark.parametrize(("name", "change", "lacks"), [
    ("TRACE_TIMEOUT", {"lifecycle": ""},
     "lifecycle (one of site-fact, interlock, switch, capacity, rollout, compat, derived)"),
    ("ANSWER_SELECT_ENABLED", {"exit_evidence": "", "review_by": ""},
     ("exit_evidence (the evidence that ends the key); "
      "review_by (YYYY-MM-DD: the first release cut from that date reviews it)")),
    ("TRACE_TIMEOUT", {"lifecycle": "derived"}, None),
])
def test_operator_keys_check_refuses_an_entry_without_its_birth_fields(monkeypatch, name, change, lacks):
    """--check names the entry, its file and exactly the fields it lacks: a class for every key,
    and for a rollout or compat key the evidence that ends it and a review date. No key is born
    derived: only the derived keys that exist keep that class."""
    from scripts.airgap import operator_keys

    entries = tuple(dataclasses.replace(e, **change) if e.name == name else e for e in operator_keys.OPERATOR_KEYS)
    monkeypatch.setattr(operator_keys, "OPERATOR_KEYS", entries)
    want = (f"{name} lacks {lacks}" if lacks else
            f"{name} is derived, and no key is born derived: derive the value from its source key instead of adding a key")
    assert operator_keys.check_sync(REPO) == [f"scripts/airgap/key_table.py: {want}"]


def test_check_sync_compares_schema_and_preflight_bounds(tmp_path, monkeypatch):
    """`operator_keys.py --check` itself (not only pytest) catches chart schema or
    preflight bounds drift."""
    from scripts.airgap import model_config
    from scripts.airgap.operator_keys import check_sync

    copy_repo_files(tmp_path, *CHECKED_FILES)
    schema_rel = "charts/rosetta/values.schema.json"
    schema = (REPO / schema_rel).read_text(encoding="utf-8")
    drifted = '"maxInputChars": { "type": "integer", "minimum": 999, "maximum": 1000000 }'
    assert schema.count('"maxInputChars": { "type": "integer", "minimum": 1000, "maximum": 1000000 }') == 1
    original = '"maxInputChars": { "type": "integer", "minimum": 1000, "maximum": 1000000 }'
    (tmp_path / schema_rel).write_text(schema.replace(original, drifted), encoding="utf-8")
    assert any("models.embedding.maxInputChars" in f and "EMBED_MAX_INPUT_CHARS" in f for f in check_sync(tmp_path))

    (tmp_path / schema_rel).write_text(schema, encoding="utf-8")
    assert check_sync(tmp_path) == []
    monkeypatch.setitem(model_config.INGEST_SECONDS_FIELDS, "EMBED_TIMEOUT_S", ("embedTimeoutSeconds", 9, 600))
    assert any("INGEST_SECONDS_FIELDS" in f and "EMBED_TIMEOUT_S" in f for f in check_sync(tmp_path))


def test_config_check_catches_remaining_cross_key_and_plaintext_rules(tmp_path):
    from scripts.airgap.config_tool import check_config

    env_file = tmp_path / "all_cross.env"
    env_file.write_text(
        "LLM_API_KEY=sk-secret-must-not-leak\n"
        "CI_APPROVED_REGISTRY=reg.ci.internal\n",
        encoding="utf-8",
    )
    errors, warnings = check_config(
        {
            "OPENWEBUI_ENABLED": "false",
            "OPENWEBUI_RATINGS_ENABLED": "true",
            "FEEDBACK_ENABLED": "false",
            "GATEWAY_API_KEY_SECRET_KEY": "api-key",
            "OPENOBSERVE_RUN_AS_ID": "10001",
            "OPENOBSERVE_RETENTION_DAYS": "2",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "off",
            "QDRANT_SHARD_NUMBER": "6",
            "QDRANT_REPLICATION_FACTOR": "2",
            "QDRANT_WRITE_CONSISTENCY_FACTOR": "3",
            "REQUEST_MAX_CONCURRENT": "4",
            "REQUEST_QUEUE_WAIT_S": "0",
            "LLM_MODEL_REASONING": "reasoner",
            "CONTEXTUAL_EMBED_ENABLED": "true",
            "EMBED_BASE_URL": "https://team:sk-secret-must-not-leak@gw.example/v1",
        },
        env_file=env_file,
    )
    joined_errors = "\n".join(errors)
    assert "LLM_API_KEY" in joined_errors and "sk-secret-must-not-leak" not in joined_errors
    assert "OPENWEBUI_RATINGS_ENABLED=true requires FEEDBACK_ENABLED=true" in joined_errors
    assert "GATEWAY_API_KEY_SECRET_KEY requires GATEWAY_API_KEY_SECRET" in joined_errors
    assert "OPENOBSERVE_RUN_AS_ID requires the bundled OpenObserve" in joined_errors
    assert "OPENOBSERVE_RETENTION_DAYS requires the bundled OpenObserve" in joined_errors
    assert "OPENOBSERVE_RETENTION_DAYS must be an integer from 3 to 3650" in joined_errors
    assert "QDRANT_WRITE_CONSISTENCY_FACTOR must not exceed QDRANT_REPLICATION_FACTOR" in joined_errors
    assert "REQUEST_QUEUE_WAIT_S must be greater than 0" in joined_errors
    assert "LLM_BASE_URL is required when LLM_MODEL_REASONING is set" in joined_errors
    assert "CONTEXT_LLM_MODEL is required when CONTEXTUAL_EMBED_ENABLED is set" in joined_errors
    assert "EMBED_BASE_URL must not hold a user name or a password" in joined_errors
    assert any("CI_APPROVED_REGISTRY" in w for w in warnings)


def test_config_check_refuses_body_budget_below_cap_with_chart_defaults():
    """Budget >= cap; an empty side counts as its chart default (24 MiB / 128 MiB)."""
    from scripts.airgap.config_tool import check_config

    rule = "REQUEST_BODY_BUDGET_BYTES must be at least REQUEST_MAX_BODY_BYTES"
    for chosen, refused in (
        ({}, False),
        ({"REQUEST_MAX_BODY_BYTES": "134217728"}, False),
        ({"REQUEST_MAX_BODY_BYTES": "134217729"}, True),
        ({"REQUEST_BODY_BUDGET_BYTES": "25165823"}, True),
        ({"REQUEST_MAX_BODY_BYTES": "268435456", "REQUEST_BODY_BUDGET_BYTES": "4294967296"}, False),
        ({"REQUEST_MAX_BODY_BYTES": "33554432", "REQUEST_BODY_BUDGET_BYTES": "33554431"}, True),
    ):
        errors, _ = check_config({"OPENWEBUI_ENABLED": "false", **chosen})
        joined = "\n".join(errors)
        assert (rule in joined) is refused, chosen
        assert not any(value in joined for value in chosen.values())


def test_config_check_refuses_agent_sizing_like_the_deploy_path():
    from scripts.airgap.config_tool import check_config

    base = {"OPENWEBUI_ENABLED": "false", "EMBED_MODEL": "m", "EMBED_BASE_URL": "http://e/v1"}
    assert not [e for e in check_config(base)[0] if "AGENT_" in e]
    lone_limit, _ = check_config({**base, "AGENT_MEMORY_LIMIT": "400Mi"})  # default request 512Mi
    assert "AGENT_MEMORY_LIMIT must not be below AGENT_MEMORY_REQUEST" in lone_limit
    malformed, _ = check_config({**base, "AGENT_CPU_REQUEST": "lots"})
    assert any(e.startswith("AGENT_CPU_REQUEST must be a positive CPU quantity") for e in malformed)
    assert not any("lots" in e or "400Mi" in e for e in lone_limit + malformed)
    sized, _ = check_config({**base, "AGENT_CPU_REQUEST": "500m", "AGENT_MEMORY_REQUEST": "1Gi",
                             "AGENT_CPU_LIMIT": "3", "AGENT_MEMORY_LIMIT": "3Gi"})
    assert not [e for e in sized if "AGENT_" in e]


# The agent asks both gateways.
_LISTED = {
    "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "splunk_search", "TOOL_RESEARCH_PIPE_SECRET": "tools-pipe",
    "TOOL_RESEARCH_AUDIT_SECRET": "tools-audit", "TOOL_RESEARCH_SPLUNK_SECRET": "tools-splunk",
    "TOOL_RESEARCH_GITLAB_SECRET": "tools-gitlab", "TOOL_RESEARCH_SPLUNK_PACED_CHECK": "true",
    "TOOL_RESEARCH_DEADLINE_S": "301", "ROUTE_TIMEOUT_S": "600",
    "TOOL_RESEARCH_SPLUNK_SMF30": ("index=main,sourcetype=st:a,retention_days=30,job=F2,step=F2,procstep=F2,"
                                   "program=F2,completion=F2,abend=F2,subtype=F2")}


def test_config_check_mirrors_the_splunk_gateway_refusals(tmp_path):
    """Same refusals and fixed text as map_values.py (one owner, team_tools_config), no value
    echoed; a valid enabled selection and the default (off) pass."""
    from scripts.airgap.config_tool import check_config

    config = tmp_path / "splunk-gateway.json"
    config.write_text(json.dumps({"gateway": "splunk", "backend": {
        "ca_file": "/etc/mainframe-rag/splunk-gateway/ca-bundle.crt", "base_url": "https://splunk.example.test",
        "allowed_indexes": ["main"], "templates": [
            {"name": "errors", "description": "Errors.", "indexes": ["main"], "search": "error"}]}}))
    ca = tmp_path / "splunk-ca.pem"
    ca.write_text((REPO / "tests" / "fixtures" / "extension-surface-idp-ca.pem").read_text())
    enabled = {
        **_LISTED, "SPLUNK_GATEWAY_ENABLED": "true", "SPLUNK_GATEWAY_SECRET": "splunk-gw",
        "SPLUNK_GATEWAY_CONFIG_FILE": str(config), "SPLUNK_GATEWAY_CA_FILE": str(ca),
        "SPLUNK_EGRESS_CIDRS": "192.0.2.10/32",
        "LLM_MODEL_REASONING": "reasoner", "GATEWAY_BASE_URL": "https://llm.example.test/v1",
        "GATEWAY_API_KEY_SECRET": "gw-keys",
        # The groups hold the admin role; the sign-in role is wider.
        "OPENWEBUI_OIDC_ALLOWED_ROLES": "zq-all", "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-leads",
        "SPLUNK_TOOL_GROUPS": "zq-team,zq-leads",
    }
    off = {"SPLUNK_GATEWAY_ENABLED": "false", "TOOL_RESEARCH_TOOLS": "manuals_search"}

    def team_errors(values):
        errors, _ = check_config(values)
        return [e for e in errors if "SPLUNK" in e or "TEAM_" in e]

    assert team_errors({"OPENWEBUI_ENABLED": "false"}) == []
    # GATEWAY_BASE_URL stands in for LLM_BASE_URL, as everywhere else.
    assert team_errors(enabled) == []
    # Who may use the source (docs/deploy.md#tool-groups): its own groups key, with every admin role
    # among them; a gateway that is off needs none.
    for chosen, rule in (
        ({"SPLUNK_TOOL_GROUPS": "", "GITLAB_TOOL_GROUPS": "zq-leads", "ZOS_TOOL_GROUPS": "zq-leads"},
         "SPLUNK_GATEWAY_ENABLED=true refused without SPLUNK_TOOL_GROUPS"),
        ({"SPLUNK_TOOL_GROUPS": "zq-team"},
         "every role in OPENWEBUI_OIDC_ADMIN_ROLES must be listed in SPLUNK_TOOL_GROUPS"),
    ):
        errors = team_errors({**enabled, **chosen})
        assert any(rule in e for e in errors), (chosen, errors)
        assert not any("zq-" in e for e in errors), errors
        assert team_errors({**enabled, **chosen, **off}) == []
    for chosen, rule in (
        ({"OPENWEBUI_ENABLED": "false"}, "SPLUNK_GATEWAY_ENABLED=true requires OPENWEBUI_ENABLED=true"),
        ({"SPLUNK_GATEWAY_SECRET": ""}, "required inputs are missing: SPLUNK_GATEWAY_SECRET."),
        ({"TOOL_RESEARCH_TOOLS": "manuals_search"}, "SPLUNK_GATEWAY_ENABLED=true without splunk_search in TOOL_RESEARCH_TOOLS"),
        ({"TEAM_MODEL_EGRESS_CIDRS": "198.51.100.0/24"}, "TEAM_MODEL_EGRESS_CIDRS (retired in "),
        ({"SPLUNK_GATEWAY_CA_FILE": str(config)}, "SPLUNK_GATEWAY_CA_FILE must hold only PEM certificates"),
    ):
        errors = team_errors({**enabled, **chosen})
        assert any(rule in e for e in errors), (chosen, errors)
        assert not any(v in e for e in errors for v in chosen.values() if v not in ("", "bearer")), errors


def test_config_check_mirrors_the_gitlab_gateway_refusals(tmp_path):
    """The GitLab gateway's refusals through the same owner (team_tools_config), alone and
    beside an enabled Splunk gateway; no value echoed; off passes."""
    from scripts.airgap.config_tool import check_config

    ca = tmp_path / "gitlab-ca.pem"
    ca.write_text((REPO / "tests" / "fixtures" / "extension-surface-idp-ca.pem").read_text())
    config = tmp_path / "gitlab-gateway.json"
    config.write_text(json.dumps({"gateway": "gitlab", "backend": {
        "ca_file": "/etc/mainframe-rag/gitlab-gateway/ca-bundle.crt", "base_url": "https://gitlab.example.test",
        "allowed_groups": ["team-example"]}}))
    splunk_config = tmp_path / "splunk-gateway.json"
    splunk_config.write_text(json.dumps({"gateway": "splunk", "backend": {
        "ca_file": "/etc/mainframe-rag/splunk-gateway/ca-bundle.crt", "base_url": "https://splunk.example.test",
        "allowed_indexes": ["main"], "templates": [
            {"name": "errors", "description": "Errors.", "indexes": ["main"], "search": "error"}]}}))
    enabled = {
        **_LISTED, "TOOL_RESEARCH_TOOLS": "read_file", "GITLAB_GATEWAY_ENABLED": "true", "GITLAB_GATEWAY_SECRET": "gitlab-gw",
        "GITLAB_GATEWAY_CONFIG_FILE": str(config), "GITLAB_GATEWAY_CA_FILE": str(ca),
        "GITLAB_GATEWAY_EGRESS_CIDRS": "192.0.2.30/32",
        "LLM_MODEL_REASONING": "reasoner", "GATEWAY_BASE_URL": "https://llm.example.test/v1",
        "GATEWAY_API_KEY_SECRET": "gw-keys",
        # The groups hold the admin role; the sign-in role is wider.
        "OPENWEBUI_OIDC_ALLOWED_ROLES": "zq-all", "OPENWEBUI_OIDC_ADMIN_ROLES": "zq-leads",
        "GITLAB_TOOL_GROUPS": "zq-team,zq-leads",
    }
    with_splunk = {
        **enabled, "TOOL_RESEARCH_TOOLS": "splunk_search,read_file", "SPLUNK_GATEWAY_ENABLED": "true",
        "SPLUNK_GATEWAY_SECRET": "splunk-gw", "SPLUNK_GATEWAY_CONFIG_FILE": str(splunk_config),
        "SPLUNK_GATEWAY_CA_FILE": str(ca), "SPLUNK_EGRESS_CIDRS": "192.0.2.10/32",
        "SPLUNK_TOOL_GROUPS": "zq-leads",
    }

    def team_errors(values):
        errors, _ = check_config(values)
        return [e for e in errors if "GITLAB" in e or "SPLUNK" in e or "TEAM_" in e]

    assert team_errors({"OPENWEBUI_ENABLED": "false"}) == []
    assert team_errors(enabled) == []
    assert team_errors(with_splunk) == []
    # Who may use the source: its own groups key, also beside a Splunk gateway whose key is right.
    for base in (enabled, with_splunk):
        for chosen, rule in (
            ({"GITLAB_TOOL_GROUPS": "", "ZOS_TOOL_GROUPS": "zq-leads"},
             "GITLAB_GATEWAY_ENABLED=true refused without GITLAB_TOOL_GROUPS"),
            ({"GITLAB_TOOL_GROUPS": "zq-team"},
             "every role in OPENWEBUI_OIDC_ADMIN_ROLES must be listed in GITLAB_TOOL_GROUPS"),
        ):
            errors = team_errors({**base, **chosen})
            assert any(rule in e for e in errors), (chosen, errors)
            assert not any("zq-" in e for e in errors), errors
            others = base["TOOL_RESEARCH_TOOLS"].replace("read_file", "manuals_search")
            assert team_errors({**base, **chosen, "GITLAB_GATEWAY_ENABLED": "false", "TOOL_RESEARCH_TOOLS": others}) == []
    for base in (enabled, with_splunk):
        for chosen, rule in (
            ({"OPENWEBUI_ENABLED": "false"}, "requires OPENWEBUI_ENABLED=true"),
            ({"GITLAB_GATEWAY_SECRET": ""}, "required inputs are missing: GITLAB_GATEWAY_SECRET."),
            ({"GITLAB_GATEWAY_AUTH_MODE": "bearer"}, "GITLAB_GATEWAY_AUTH_MODE (retired in "),
            ({"GITLAB_GATEWAY_CA_FILE": str(config)}, "GITLAB_GATEWAY_CA_FILE must hold only PEM certificates"),
            ({"GITLAB_GATEWAY_CONFIG_FILE": str(splunk_config)},
             'GITLAB_GATEWAY_CONFIG_FILE must set "gateway" to "gitlab"'),
        ):
            errors = team_errors({**base, **chosen})
            assert any(rule in e for e in errors), (chosen, errors)
            assert not any(v in e for e in errors for v in chosen.values() if v not in ("", "bearer")), errors


def test_config_check_mirrors_the_zos_read_refusals():
    """Same refusals and fixed text as map_values.py (one owner, zos_read_config), ADR-0012's
    unsafe combinations included, no value echoed; valid enabled and default (off) pass."""
    from scripts.airgap.config_tool import check_config

    enabled = {
        "OPENWEBUI_ENABLED": "true", "OPENWEBUI_OIDC_ALLOWED_ROLES": "staff", "OPENWEBUI_OIDC_ADMIN_ROLES": "docs-admins",
        "ZOS_READ_ENABLED": "true", "ZOS_READ_SECRET": "zos-read", "ZOS_TOOL_GROUPS": "zos-readers,docs-admins",
        "ZOS_READ_AUDIT_SECRET": "zos-audit", "ZOS_BRIDGE_TOKEN_SECRET": "zos-bridge",
        "ZOS_READ_PIPE_SECRET": "zos-pipe",
        "ZOS_READ_DATASET_ALLOWLIST": "SYS1.PARMLIB(IEASYS00)", "ZOS_FTP_HOST": "192.0.2.44",
        "ZOS_FTP_PASSIVE_PORTS": "50000-50100", "ZOS_FTP_TRANSPORT_MODE": "plain", "ZOS_FTP_PLAIN_ACCEPTED": "true",
    }

    def zos_errors(values):
        errors, _ = check_config(values)
        return [e for e in errors if "ZOS_" in e]

    assert zos_errors({}) == []
    assert zos_errors(enabled) == []
    assert zos_errors({**enabled, "ZOS_READ_DATASET_ALLOWLIST": "security-product"}) == []
    for chosen, rule in (
        ({"ZOS_TOOL_GROUPS": ""}, "ZOS_READ_ENABLED=true refused without ZOS_TOOL_GROUPS"),
        ({"OPENWEBUI_OIDC_ADMIN_ROLES": "zq-site-admins"}, "must be listed in ZOS_TOOL_GROUPS"),
        ({"ZOS_READ_DATASET_ALLOWLIST": "security-product,ZQ1.PARMLIB"}, "ZOS_READ_DATASET_ALLOWLIST must hold exact"),
        ({"AGENT_NETWORK_POLICY": "false"}, "ZOS_READ_ENABLED=true refused with AGENT_NETWORK_POLICY=false"),
        ({"AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES": "zq-tools"}, "refused with AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES"),
        ({"ZOS_FTP_TRANSPORT_MODE": "zq-auto"}, "ZOS_FTP_TRANSPORT_MODE must be ftps or plain"),
        ({"ZOS_READ_ENABLED_TOOLS": "zq_write"}, "ZOS_READ_ENABLED_TOOLS must be a subset"),
        ({"ZOS_READ_AUDIT_SECRET": ""}, "ZOS_READ_ENABLED=true refused without ZOS_READ_AUDIT_SECRET"),
        # The docs Pipe's secret, required and in a Secret of its own.
        ({"ZOS_READ_PIPE_SECRET": ""}, "ZOS_READ_ENABLED=true refused without ZOS_READ_PIPE_SECRET"),
        ({"ZOS_READ_PIPE_SECRET": "zos-bridge"}, "ZOS_READ_PIPE_SECRET must differ from ZOS_READ_SECRET"),
        ({"ZOS_READ_PIPE_SECRET": "zq_pipe"}, "ZOS_READ_PIPE_SECRET must be a DNS-subdomain Secret name"),
    ):
        errors = zos_errors({**enabled, **chosen})
        assert any(rule in e for e in errors), (chosen, errors)
        assert not any(v in e for e in errors for v in chosen.values() if v not in ("", "true", "false")), errors


def test_config_check_mirrors_the_site_eval_refusals():
    """Same fixed texts as map_values.py (one owner, site_eval_config), each key against its
    range whatever the switch says, no value echoed; unset and the documented bounds pass."""
    from scripts.airgap.config_tool import check_config

    def site_errors(values):
        errors, _ = check_config(values)
        return [e for e in errors if "SITE_EVAL" in e]

    assert site_errors({}) == []
    assert site_errors({"SITE_EVAL_ENABLED": "true", "SITE_EVAL_START": "00:00", "SITE_EVAL_WINDOW_MINUTES": "720",
                        "SITE_EVAL_MAX_CALLS": "102", "SITE_EVAL_PAUSE_S": "0.25", "SITE_EVAL_ROWS": "48",
                        "SITE_EVAL_CONCURRENCY": "4", "SITE_EVAL_STOP_AFTER_FAILURES": "1"}) == []
    for chosen, rule in (
        ({"SITE_EVAL_ENABLED": "on"}, "SITE_EVAL_ENABLED must be true/false"),
        ({"SITE_EVAL_START": "24:00"}, "SITE_EVAL_START must be a time HH:MM from 00:00 to 23:59"),
        ({"SITE_EVAL_START": "7:15"}, "SITE_EVAL_START must be a time HH:MM from 00:00 to 23:59"),
        ({"SITE_EVAL_WINDOW_MINUTES": "29"}, "SITE_EVAL_WINDOW_MINUTES must be an integer from 30 to 720"),
        ({"SITE_EVAL_MAX_CALLS": "20001"}, "SITE_EVAL_MAX_CALLS must be an integer from 102 to 20000"),
        ({"SITE_EVAL_MAX_CALLS": "101"}, "SITE_EVAL_MAX_CALLS must be an integer from 102 to 20000"),
        ({"SITE_EVAL_MAX_CALLS": "0"}, "SITE_EVAL_MAX_CALLS must be an integer from 102 to 20000"),
        ({"SITE_EVAL_PAUSE_S": "90"}, "SITE_EVAL_PAUSE_S must be a number from 0 to 60"),
        ({"SITE_EVAL_ROWS": "401"}, "SITE_EVAL_ROWS must be an integer from 48 to 400"),
        ({"SITE_EVAL_CONCURRENCY": "0"}, "SITE_EVAL_CONCURRENCY must be an integer from 1 to 4"),
        ({"SITE_EVAL_STOP_AFTER_FAILURES": "11"}, "SITE_EVAL_STOP_AFTER_FAILURES must be an integer from 1 to 10"),
        ({"SITE_EVAL_CONCURRENCY": "4", "REQUEST_MAX_CONCURRENT": "3"},
         "SITE_EVAL_CONCURRENCY must not exceed REQUEST_MAX_CONCURRENT when that is set"),
    ):
        errors = site_errors({"SITE_EVAL_ENABLED": "false", **chosen})
        assert errors == [rule], (chosen, errors)
    # The agent's limit unset (0 admits any number) or at least the night's width: accepted.
    for admitted in ("0", "2", "4"):
        assert site_errors({"SITE_EVAL_CONCURRENCY": "2", "REQUEST_MAX_CONCURRENT": admitted}) == [], admitted
    assert site_errors({"REQUEST_MAX_CONCURRENT": "1"}) == []      # the night's default is one


def test_config_check_refuses_an_arm_the_night_could_not_run_without_echoing_it():
    """SITE_EVAL_ARMS, each refusal a fixed text naming the arm by position and at most a
    registry key: the grammar; a key that is not an operator key, or not one an arm may set; a
    value outside its key's range or equal to the serving value; a reranker the site does not
    configure, a research tunable with research mode off, research mode without a request
    deadline, an effort the served template does not list. A valid list reaches the chart as
    typed (the night reads it the same way)."""
    from scripts.airgap import model_config
    from scripts.airgap.config_tool import check_config

    def site_errors(values):
        return [e for e in check_config(values)[0] if "SITE_EVAL" in e]

    grammar = ("SITE_EVAL_ARMS must be none, default, or arms of one to four KEY:value pairs joined by '+', "
               "arms joined by ',', for example ANSWER_HIT_LIMIT:32,ANSWER_SELECT_ENABLED:false+ANSWER_HIT_LIMIT:24")
    for arms, extra, rule in (
        ("ANSWER_HIT_LIMIT:32,", {}, grammar),
        ("ANSWER_HIT_LIMIT=32;ANSWER_SELECT_ENABLED=false", {}, grammar),        # the retired form
        (" ANSWER_HIT_LIMIT:32", {}, grammar),                                    # the night refuses it too
        ("CANARYKEY:1", {}, "SITE_EVAL_ARMS arm 1 sets a key that is not an operator key"),
        ("ANSWER_HIT_LIMIT:32,TOOL_RESEARCH_ENABLED:true", {},
         "SITE_EVAL_ARMS arm 2: TOOL_RESEARCH_ENABLED is not a key an arm may set"),
        ("ANSWER_HIT_LIMIT:99999", {}, "SITE_EVAL_ARMS arm 1: ANSWER_HIT_LIMIT must be an integer from 1 to 100"),
        ("ANSWER_HIT_LIMIT:20", {"ANSWER_HIT_LIMIT": "20"},
         "SITE_EVAL_ARMS arm 1: ANSWER_HIT_LIMIT is set to the serving value; an arm must change what it names"),
        ("ANSWER_HIT_LIMIT:32,ANSWER_HIT_LIMIT:032", {}, "SITE_EVAL_ARMS arm 2 repeats an earlier arm"),
        ("RERANK_ENABLED:true", {},
         "SITE_EVAL_ARMS arm 1 turns RERANK_ENABLED on, but RERANK_BASE_URL is not set at the site"),
        ("RERANK_CANDIDATES:301", {}, "SITE_EVAL_ARMS arm 1: RERANK_CANDIDATES must be an integer from 10 to 300"),
        ("RESEARCH_MAX_ROUNDS:1", {},
         "SITE_EVAL_ARMS arm 1 sets a research-mode key while RESEARCH_MODE_ENABLED stays off"),
        ("RESEARCH_MODE_ENABLED:true", {},
         "SITE_EVAL_ARMS arm 1 turns RESEARCH_MODE_ENABLED on, but REQUEST_DEADLINE_S is not set above 0 at the site"),
        ("LLM_REASONING_EFFORT_SIMPLE:high", {},
         "SITE_EVAL_ARMS arm 1: LLM_REASONING_EFFORT_SIMPLE is an effort LLM_REASONING_EFFORTS does not list"),
        ("RESEARCH_SELECT_ENABLED:true", {},
         "SITE_EVAL_ARMS arm 1 sets a research-mode key while RESEARCH_MODE_ENABLED stays off"),
        ("ANSWER_WINDOW_PER_SIDE:33", {}, "SITE_EVAL_ARMS arm 1: ANSWER_WINDOW_PER_SIDE must be an integer from 1 to 32"),
        ("ANSWER_NEAR_TOKENS:6000", {"ANSWER_WINDOW_ENABLED": "true"},
         ("SITE_EVAL_ARMS arm 1 leaves ANSWER_NEAR_TOKENS and ANSWER_WINDOW_ENABLED both on, which the agent "
          "refuses: set the other one off in the same arm")),
    ):
        errors = site_errors({"SITE_EVAL_ARMS": arms, **extra})
        assert errors == [rule], (arms, errors)
        assert "CANARY" not in errors[0] and "99999" not in errors[0]
    assert site_errors({"SITE_EVAL_ARMS": "ANSWER_HIT_LIMIT:032+ANSWER_EXPAND_ENABLED:false"}) == []
    assert site_errors({"SITE_EVAL_ARMS": "ANSWER_SELECT_CANDIDATES:64+ANSWER_SELECT_IDENTIFIERS_ENABLED:true,"
                                          "READ_WHOLE_ENABLED:true,"
                                          "ANSWER_WINDOW_ENABLED:true+ANSWER_WINDOW_BUDGET:512+"
                                          "ANSWER_WINDOW_HITS:16+ANSWER_WINDOW_PER_SIDE:4"}) == []
    assert site_errors({"SITE_EVAL_ARMS": "ANSWER_NEAR_TOKENS:6000,ANSWER_HIT_LIMIT:32"}) == []
    assert site_errors({"SITE_EVAL_ARMS": "ANSWER_NEAR_TOKENS:0+ANSWER_WINDOW_ENABLED:true",
                        "ANSWER_NEAR_TOKENS": "6000"}) == []
    assert site_errors({"SITE_EVAL_ARMS": "RESEARCH_MODE_ENABLED:true+RESEARCH_SELECT_ENABLED:true",
                        "REQUEST_DEADLINE_S": "270"}) == []
    assert model_config.site_eval_config({"SITE_EVAL_ARMS": "ANSWER_HIT_LIMIT:032+ANSWER_EXPAND_ENABLED:false"}) == {
        "arms": "ANSWER_HIT_LIMIT:032+ANSWER_EXPAND_ENABLED:false"}
    assert model_config.site_eval_config({"SITE_EVAL_ARMS": "none"}) == {"arms": "none"}
    assert model_config.site_eval_config({"SITE_EVAL_ARMS": "default"}) == {"arms": "default"}
    # The reranker's endpoint set and serving off: an arm turns it on, at any depth of the key's range.
    assert site_errors({"SITE_EVAL_ARMS": "RERANK_ENABLED:true,RERANK_CANDIDATES:300+RERANK_ENABLED:true,"
                                          "RERANK_ENABLED:true+RERANK_IDENTIFIERS_ENABLED:true,"
                                          "RETRIEVE_MAX_CHUNKS_PER_PAGE:3",
                        "RERANK_ENABLED": "false", "RERANK_BASE_URL": "http://rerank.invalid"}) == []
    assert site_errors({"SITE_EVAL_ARMS": "RESEARCH_MAX_ROUNDS:1", "RESEARCH_MODE_ENABLED": "TRUE",
                        "REQUEST_DEADLINE_S": "270"}) == []


def test_config_sh_help_and_argument_errors(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    env = {"PATH": system_path(tmp_path / "bin")}
    r_help = _run_config_sh(tmp_path, env, "--help")
    assert r_help.returncode == 0
    assert "usage:" in r_help.stdout
    for bad_args in ((), ("unknown",), ("show", "check")):
        r_bad = _run_config_sh(tmp_path, env, *bad_args)
        assert r_bad.returncode == 2
        assert "FAIL:" in r_bad.stderr


def test_airgap_config_task_runs_show_and_check_with_cli_precedence(tmp_path):
    env_file = tmp_path / "task.env"
    env_file.write_text(
        "INTERNAL_REGISTRY=reg.task.internal/rag\n"
        "NAMESPACE=file-ns\n"
        "STORAGE_CLASS=gp3-csi\n"
        "EMBED_BASE_URL=https://gw.task.internal/v1\n"
        "EMBED_MODEL=embed-v1\n"
        "DENSE_DIM=4096\n"
        "EMBED_MODEL_REVISION=rev-1\n"
        "OPENWEBUI_ENABLED=false\n"
        "QDRANT_SHARD_NUMBER=1\n"
        "QDRANT_REPLICATION_FACTOR=1\n"
        "QDRANT_WRITE_CONSISTENCY_FACTOR=1\n",
        encoding="utf-8",
    )
    r_show = subprocess.run(
        [
            "sh",
            "scripts/tools/run-task.sh",
            "airgap:config",
            f"AIRGAP_ENV={env_file}",
            "NAMESPACE=cli-task-ns",
            "--",
            "show",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_show.returncode == 0, r_show.stdout + r_show.stderr
    assert "NAMESPACE = cli-task-ns  [set (env)]" in r_show.stdout
    assert "INTERNAL_REGISTRY = reg.task.internal/rag  [set (file)]" in r_show.stdout

    r_check = subprocess.run(
        ["sh", "scripts/tools/run-task.sh", "airgap:config", f"AIRGAP_ENV={env_file}", "--", "check"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_check.returncode == 0, r_check.stdout + r_check.stderr
    assert "OK:" in r_check.stdout


def test_unchanged_airgap_env_renders_byte_identical_values_and_manifests(tmp_path):
    """Same inputs via airgap.env (file-only) or exported env: identical values and manifests."""
    from tests.helpers_airgap import install_rendering_helm

    def _render_pair(workdir: Path, *, via_file: bool) -> dict[str, bytes]:
        workdir.mkdir(parents=True, exist_ok=True)
        make_bin_tree(workdir, ["common.sh", "deploy.sh", "ingest.sh"])
        copy_chart(workdir)
        for name in ("skopeo", "kubectl", "oc"):
            write_stub(workdir / "bin" / name, STUB_TOOL)
        write_stub(workdir / "bin" / "helm", STUB_TOOL)
        install_rendering_helm(workdir)
        shutil.copy2(REPO / "images.txt", workdir / "images.txt")
        shutil.copy2(REPO / "charts/qdrant-openshift.values.yaml", workdir / "charts/qdrant-openshift.values.yaml")
        for tgz in (REPO / "charts").glob("qdrant-*.tgz"):
            shutil.copy2(tgz, workdir / "charts" / tgz.name)
        cfg = {
            "IMAGE_SHA": "a" * 40,
            "INTERNAL_REGISTRY": "registry.example.internal/rosetta",
            "NAMESPACE": "mainframe-rag",
            "STORAGE_CLASS": "gp3-csi",
            "CORPUS_PVC": "corpus-pvc",
            "EMBED_MODEL": "ibm-granite/granite-embedding-278m-multilingual",
            "DENSE_DIM": "768",
            "EMBED_MODEL_REVISION": "dryrun-rev-1",
            "EMBED_BASE_URL": "http://vllm.inference.svc.cluster.local:8000/v1",
            "OPENWEBUI_ENABLED": "false",
            "QDRANT_SHARD_NUMBER": "6",
            "QDRANT_REPLICATION_FACTOR": "3",
            "QDRANT_WRITE_CONSISTENCY_FACTOR": "2",
            "QDRANT_PEER_URLS": "http://qdrant-0.qdrant-headless:6333,http://qdrant-1.qdrant-headless:6333",
        }
        env = {"PATH": system_path(workdir / "bin"), "AIRGAP_DRYRUN": "1"}
        if via_file:
            env_file = workdir / "unchanged.env"
            env_file.write_text("\n".join(f"{k}={v}" for k, v in cfg.items()) + "\n", encoding="utf-8")
            env["AIRGAP_ENV"] = str(env_file)
        else:
            empty = workdir / "empty.env"
            empty.write_text("", encoding="utf-8")
            env["AIRGAP_ENV"] = str(empty)
            env.update(cfg)
        r_dep = run_sh(workdir / "scripts/airgap/deploy.sh", env, workdir)
        assert r_dep.returncode == 0, r_dep.stderr
        r_ing = run_sh(workdir / "scripts/airgap/ingest.sh", env, workdir)
        assert r_ing.returncode == 0, r_ing.stderr
        return {
            name: (workdir / "dist" / name).read_bytes()
            for name in (
                "rosetta-release-values.yaml",
                "rosetta-ingest-values.yaml",
                "agent-rendered.yaml",
                "ingest-rendered.yaml",
                "ingest-work-rendered.yaml",
            )
        }

    from_file = _render_pair(tmp_path / "from_file", via_file=True)
    from_env = _render_pair(tmp_path / "from_env", via_file=False)
    assert from_file == from_env


def test_registry_defaults_match_values_yaml_and_settings(tmp_path):
    """values.yaml when the chart sets the key, else `Settings()` (the pod inherits its
    runtime default)."""
    import yaml
    from scripts.airgap.operator_keys import OPERATOR_KEYS, OPERATOR_KEYS_BY_NAME

    from rosetta.config import Settings

    settings = Settings()
    values = yaml.safe_load((REPO / "charts" / "rosetta" / "values.yaml").read_text(encoding="utf-8"))

    # Required/placeholder or list-encoded env keys whose values.yaml placeholder
    # is not a runtime default.
    skip_values_yaml = {
        "INTERNAL_REGISTRY",
        "STORAGE_CLASS",
        "IMAGE_SHA",
        "EMBED_BASE_URL",
        "EMBED_MODEL",
        "DENSE_DIM",
        "EMBED_MODEL_REVISION",
        "AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES",
        "OPENWEBUI_IDP_EGRESS_CIDRS",
        # Comma-separated strings in airgap.env, lists in values.yaml.
        "SPLUNK_EGRESS_CIDRS",
        "GITLAB_GATEWAY_EGRESS_CIDRS",
        # Comma-separated strings in airgap.env, lists or a FIRST-LAST object in values.yaml.
        "ZOS_READ_DATASET_ALLOWLIST",
        "ZOS_READ_LIBRARY_ALLOWLIST",
        "ZOS_READ_ENABLED_TOOLS",
        "ZOS_READ_JES_JOBNAME_PREFIXES",
        "ZOS_READ_JES_OWNER_PREFIXES",
        "ZOS_READ_SPOOL_DDS",
        "ZOS_FTP_PASSIVE_PORTS",
        "ZOS_BRIDGE_NODES",
        "TOOL_RESEARCH_TOOLS",
        # name=value strings in airgap.env, objects under toolResearch.splunk.smf (no default).
        "TOOL_RESEARCH_SPLUNK_SMF30",
        "TOOL_RESEARCH_SPLUNK_SMF14_15",
        "TOOL_RESEARCH_SPLUNK_SMF62_64",
        "INGEST_RETIRE_DOCS",
        "OPENOBSERVE_RUN_AS_ID",
        "SERVICEMONITOR_ENABLED",
        "OPENWEBUI_RATINGS_ENABLED",
        "LLM_EXTRA_BODY",
    }

    def _lookup(doc: dict, dotted: str) -> tuple[bool, object]:
        cur: object = doc
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return False, None
            cur = cur[part]
        return True, cur

    assert OPERATOR_KEYS_BY_NAME["LLM_STREAM"].default is False
    for entry in OPERATOR_KEYS:
        if "mapper" not in entry.surfaces or entry.name in skip_values_yaml or not entry.helm_path:
            continue
        present, chart_val = _lookup(values, entry.helm_path)
        if present:
            assert entry.default == chart_val, (
                f"{entry.name}: registry default {entry.default!r} != values.yaml {entry.helm_path}={chart_val!r}"
            )
        else:
            field_name = entry.name.lower()
            assert hasattr(settings, field_name), f"{entry.name}: absent from values.yaml and Settings"
            runtime_val = getattr(settings, field_name)
            assert entry.default == runtime_val, (
                f"{entry.name}: registry default {entry.default!r} != Settings().{field_name}={runtime_val!r}"
            )

    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    empty = tmp_path / "empty.env"
    empty.write_text("", encoding="utf-8")
    r = _run_config_sh(tmp_path, {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(empty)}, "show")
    assert r.returncode == 0, r.stderr
    assert "LLM_STREAM = false  [default]" in r.stdout


def test_config_check_matches_map_values_for_metrics_enabled_spelling(tmp_path):
    """map_values.py enables metrics only on exact `true`; config check rejects
    METRICS_ENABLED=1 with SERVICEMONITOR_ENABLED=true like validate.sh/deploy.sh."""
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    bad_file = tmp_path / "metrics_one.env"
    bad_file.write_text(
        "OPENWEBUI_ENABLED=false\n"
        "METRICS_ENABLED=1\n"
        "SERVICEMONITOR_ENABLED=true\n",
        encoding="utf-8",
    )
    r_bad = _run_config_sh(
        tmp_path,
        {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(bad_file)},
        "check",
    )
    assert r_bad.returncode != 0
    assert "SERVICEMONITOR_ENABLED=true requires METRICS_ENABLED=true" in r_bad.stdout + r_bad.stderr

    good_file = tmp_path / "metrics_true.env"
    good_file.write_text(
        "OPENWEBUI_ENABLED=false\n"
        "METRICS_ENABLED=true\n"
        "SERVICEMONITOR_ENABLED=true\n",
        encoding="utf-8",
    )
    r_good = _run_config_sh(
        tmp_path,
        {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(good_file)},
        "check",
    )
    assert r_good.returncode == 0, r_good.stdout + r_good.stderr


def test_a_tool_added_to_the_one_list_reaches_every_copy_outside_python(tmp_path):
    """A line of src/rosetta/tool_names.py and `operator_keys.py --write` give a new tool's name (a stub
    here) to the chart, its schema, the wrapper's list and the example file; `--check` names each until then."""
    copy_repo_files(tmp_path, *MODEL_CONFIG_FILES, *CHECKED_FILES, "scripts/airgap/operator_keys.py", "scripts/airgap/env_file.py")
    names, registry = tmp_path / "src/rosetta/tool_names.py", tmp_path / "scripts/airgap/operator_keys.py"
    last = '    "dataset_lines": "zos",\n'
    names.write_text(names.read_text(encoding="utf-8").replace(last, last + '    "zos_stub": "zos",\n'), encoding="utf-8")
    copies = ["scripts/airgap/common.sh", "charts/rosetta/templates/_helpers.tpl", "charts/rosetta/values.schema.json", "airgap.env.example"]
    checked = _run_isolated_py(registry, "--check")
    assert checked.returncode == 1
    assert [path for path in copies if f"{path}: the tools' names differ" not in checked.stdout + checked.stderr] == []
    assert _run_isolated_py(registry, "--write").returncode == 0
    assert _run_isolated_py(registry, "--check").returncode == 0
    assert [path for path in copies if "zos_stub" not in (tmp_path / path).read_text(encoding="utf-8")] == []


# ------------------------------------------------------------------ Models file (models.yaml)

SUPPLIED = "supplied-text-never-shown"
MODEL_A = "models:\n  big:\n    model: model-a\n    window: 1048576\n"


def _models_show(tmp_path: Path, operator: str, text: str | bytes | None, *, name: str = "models.yaml",
                 **env: str) -> subprocess.CompletedProcess[str]:
    """airgap:config show over an operator file with a models file beside it, outside the checkout."""
    tree = tmp_path / "tree"
    if not tree.exists():
        tree.mkdir()
        make_bin_tree(tree, ["common.sh", "config.sh"])
    site = tmp_path / "site"
    site.mkdir(exist_ok=True)
    (site / "airgap.env").write_text(operator, encoding="utf-8")
    if text is not None:
        (site / name).write_bytes(text.encode() if isinstance(text, str) else text)
    return _run_config_sh(tree, {"PATH": system_path(tree / "bin"), "AIRGAP_ENV": str(site / "airgap.env"), **env},
                          "show")


def test_the_models_file_is_the_one_source_of_the_model_settings(tmp_path):
    """The file's values are the effective ones, byte for byte; another file leaves nothing of the
    first; the operator file's own keys stay its own."""
    big = """\
models:
  big:
    label: 'Deep: analysis'
    model: "model $HOME $(id) 'a'"   # a comment
    window: 1048576
    output: {ceiling: 65536}
    reasoning:
      efforts: [high, low]
      standard: {simple: low, complex: high}
    request:
      extra_body:
        chat_template_kwargs: {enable_thinking: true}
        stop: ["on", plain text]
        top_p: 0.95
        seed: null
""".replace("\n", "\r\n")
    site = "NAMESPACE=site-ns\nREQUEST_MAX_CONCURRENT=2\nLLM_MODELS_FILE=models.yaml\n"
    first = _models_show(tmp_path, site, big)
    assert first.returncode == 0, first.stderr
    body = '{"chat_template_kwargs":{"enable_thinking":true},"stop":["on","plain text"],"top_p":0.95,"seed":null}'
    for line in ("LLM_MODEL_REASONING = model $HOME $(id) 'a'", "LLM_MAX_MODEL_LEN = 1048576",
                 "LLM_ANSWER_OUTPUT_CEILING = 65536", "LLM_REASONING_EFFORTS = high,low",
                 "LLM_REASONING_EFFORT_COMPLEX = high", f"LLM_EXTRA_BODY = {body}"):
        assert f"  {line}  [set (models.yaml)]\n" in first.stdout
    assert "  REQUEST_MAX_CONCURRENT = 2  [set (file)]\n" in first.stdout
    # The short form of a standard effort; an empty list says none, which no list does not say.
    short = _models_show(tmp_path, site, big.replace("{simple: low, complex: high}", "high\r\n      thorough: low").replace(
        "    request:", "    tools: []\r\n    request:"))
    for line in ("LLM_REASONING_EFFORT_SIMPLE = high", "LLM_REASONING_EFFORT_COMPLEX = high",
                 "LLM_REASONING_EFFORT_THOROUGH = low", "LLM_TOOLS = none"):
        assert f"  {line}  [set (models.yaml)]\n" in short.stdout, short.stderr
    second = _models_show(tmp_path, site, "models: {small: {model: model-b, window: 262144}}\n")
    assert second.returncode == 0, second.stderr
    assert "  LLM_MODEL_REASONING = model-b  [set (models.yaml)]\n" in second.stdout
    assert re.search(r"LLM_ANSWER_OUTPUT_CEILING = \S+  \[default\]\n", second.stdout)
    assert "  LLM_REASONING_EFFORT_COMPLEX = medium  [default]\n" in second.stdout
    # A stage started by a stage inherits the resolved keys, and resolves to the same.
    inherited = _models_show(tmp_path, site, None, LLM_MODEL_REASONING="model-b", LLM_MAX_MODEL_LEN="262144")
    assert inherited.returncode == 0, inherited.stderr


# What makes a model's settings no plain settings: the line after MODEL_A's, and what the refusal says.
NOT_PLAIN = [
    # What the file does not take: site keys, unknown and repeated fields.
    (f"    api_key: {SUPPLIED}", "line 5: a field that models.big does not take"),
    (f"    LLM_BASE_URL: https://user:{SUPPLIED}@gw.example/v1", "line 5: a field that models.big does not take"),
    (f"    output: {{{SUPPLIED}: 1}}", "line 5: a field that models.big.output does not take"),
    ("    window: 4096", "line 5: a field of models.big is written twice"),
    ("    request: {extra_body: {a: 1, a: 2}}", "line 5: a field of models.big.request.extra_body (LLM_EXTRA_BODY) is written twice"),
    # YAML beyond plain mappings, lists and scalars.
    ("    label: &a text", "line 5: an anchor or alias"),
    ("    label: *a", "line 5: an anchor or alias"),
    ("    <<: {window: 4096}", "line 5: a field name under models.big must be plain text"),
    (f"    label: !!python/name:os.{SUPPLIED} ''", "line 5: a YAML tag"),
    (f"---\nmodels: {SUPPLIED}", "line 5: a second document"),
    (f"    label: [{SUPPLIED}", "not valid YAML"),
    ("    label: " + "[" * 40 + "]" * 40, "line 5: nested too deeply"),
    # A value whose type is not the field's, or that the text only suggests.
    ("    output: {ceiling: 1e5}", "line 5: models.big.output.ceiling (LLM_ANSWER_OUTPUT_CEILING) must be a whole number from 1 to 131072"),
    ("    output: {ceiling: 0100}", "must be a whole number from 1 to 131072"),
    ('    output: {ceiling: "100"}', "must be a whole number from 1 to 131072"),
    ("    output: {ceiling: 131073}", "must be a whole number from 1 to 131072"),
    ("    output: {ceiling: }", "has no value: remove the line to keep the default"),
    ("    images: {enabled: on}", "line 5: models.big.images.enabled (CHAT_IMAGES_ENABLED) must be true or false"),
    ("    label: no", "line 5: models.big.label must be text: put it in quotes"),
    ("    label: 1e6", "line 5: models.big.label must be text: put it in quotes"),
    ('    label: "a\\nb"', "line 5: models.big.label must be one line of 1 to 60 characters"),
    ("    request: {extra_body: {stop: off}}", "write true, false, null or a plain decimal number, or quote the text"),
    ("    reasoning: {efforts: low}", "models.big.reasoning.efforts (LLM_REASONING_EFFORTS) must be a list"),
    ("    reasoning: {efforts: [low, low]}", "(LLM_REASONING_EFFORTS) repeats an entry"),
    (f"    reasoning: {{efforts: [{SUPPLIED}]}}", "must be one of low, medium, high, xhigh"),
    ("    reasoning: low", "line 5: models.big.reasoning must be a mapping of fields"),
    (f"    reasoning: {{standard: {SUPPLIED}}}", "line 5: models.big.reasoning.standard must be one of low, medium, high, xhigh"),
    ("    temperature: 2.1", "line 5: models.big.temperature (LLM_TEMPERATURE) must be a number from 0 to 2"),
    ('    temperature: "0.5"', "must be a number from 0 to 2, written in digits without quotes"),
    ("    temperature: 1e-1", "must be a number from 0 to 2, written in digits without quotes"),
    ("    enabled: no", "line 5: models.big.enabled must be true or false"),
    ("    enabled: false", "every model has enabled: false"),
    ("  other: {model: m, window: 4096, label: big}", "models.big and models.other have the same label"),
    (f"    description: <b>{SUPPLIED}</b>", "line 5: models.big.description must be plain text"),
    ("    modes: [live_tools]", "must be one of research, coding"),
    ("    tools: manuals_search", "line 5: models.big.tools (LLM_TOOLS) must be a list"),
    (f"    tools: [{SUPPLIED}]", "must be one of dataset_read, manuals_search"),
    ("#" + "x" * 65536, "larger than 65536 bytes"),
]
# Whole files that hold not one complete model.
NOT_COMPLETE = [
    ("", "the file is empty"),
    ("models: {}\n", "line 1: models must map each model's id to its settings"),
    ("models: {a: {model: m, window: 4096}}\nsite: {}\n", "line 1: the file must hold models and may hold levels and menu, and nothing else"),
    ("models: {a: {model: m, window: 4096}}\nlevels: {low: {model: b}}\n",
     "line 2: levels.low.model must be the id of a served model of the models file"),
    ("models: {a: {model: m, window: 4096}}\nmenu:\n  a: {low: , medium: {live: 1}}\n",
     "line 3: menu.a.medium takes effort and plan_steps, each optional, and nothing else"),
    ("models: {../a: {model: m, window: 4096}}\n", "line 1: a model's id must be 1 to 32 of a-z 0-9 and -"),
    ("models: {a: {model: m}}\n", "line 1: models.a must set window"),
    (b"models: \xff\n", "not UTF-8 text"),
]


def test_a_models_file_that_is_not_plain_settings_or_has_no_complete_model_is_refused(tmp_path):
    """The program that common.sh runs, asked itself. That a refusal of it stops the scripts, and with which output, is claimed by
    test_a_model_setting_outside_the_models_file_is_refused."""
    from scripts.airgap import models_file

    for text, says in [*((f"{MODEL_A}{line}\n", says) for line, says in NOT_PLAIN), *NOT_COMPLETE]:
        (tmp_path / "models.yaml").write_bytes(text.encode() if isinstance(text, str) else text)
        with pytest.raises(ValueError, match="^models[.]yaml") as refused:
            models_file.assignments(str(tmp_path / "airgap.env"), "models.yaml", {}, [])
        said = str(refused.value)
        assert says in said and SUPPLIED not in said and "\n" not in said, (text[-80:], said)


@pytest.mark.parametrize(("operator", "env", "says"), [
    # A setting left from the former model, which the file does not set.
    ("LLM_ANSWER_OUTPUT_CEILING=9000\n", {}, "LLM_ANSWER_OUTPUT_CEILING is set in the operator file"),
    ("LLM_MODEL_REASONING=model-a\n", {}, "LLM_MODEL_REASONING is set in the operator file"),
    ("", {"LLM_MAX_MODEL_LEN": "4096"}, "LLM_MAX_MODEL_LEN is set in the environment"),
])
def test_a_model_setting_outside_the_models_file_is_refused(tmp_path, operator, env, says):
    done = _models_show(tmp_path, f"LLM_MODELS_FILE=models.yaml\n{operator}", MODEL_A, **env)
    assert (done.returncode, done.stdout) == (1, "")
    assert says in done.stderr and "Move it into that file, or remove it" in done.stderr


@pytest.mark.parametrize("case", ["stray", "broken link", "missing", "directory", "link out", "path", "other name"])
def test_a_models_file_counts_only_by_its_key_and_only_beside_the_operator_file(tmp_path, case):
    site = tmp_path / "site"
    site.mkdir()
    (tmp_path / "outside.yaml").write_text(MODEL_A, encoding="utf-8")
    if case == "directory":
        (site / "models.yaml").mkdir()
    elif case == "link out":
        (site / "models.yaml").symlink_to(tmp_path / "outside.yaml")
    elif case == "broken link":
        (site / "models.yaml").symlink_to(tmp_path / "gone.yaml")
    name = {"stray": "", "broken link": "", "path": "../outside.yaml", "other name": "site.yaml"}.get(case, "models.yaml")
    done = _models_show(tmp_path, f"LLM_MODELS_FILE={name}\n", MODEL_A if case == "stray" else None)
    assert (done.returncode, done.stdout) == (1, "")
    stray = "models.yaml is beside the operator file but LLM_MODELS_FILE is not set"
    form = "LLM_MODELS_FILE must be the name of a models*.yaml file beside the operator file, not a path"
    assert {"stray": stray, "broken link": stray, "path": form, "other name": form,
            }.get(case, "models.yaml is not a readable regular file beside the operator file") in done.stderr


@pytest.mark.parametrize(("name", "text", "says"), [
    ("site-map.yaml", None, ""),
    ("site-map-new.yaml", "systems: {SYSA: }\nroles: {parmlib: {libraries: [A.&NONE..LIB, A.B]}}\nnaming: [{libraries: ['A.<kind>'], kinds: {exec: }}]\n",
     "WARN: SITE_MAP_FILE: roles.parmlib.libraries entry 1 on SYSA"),
    ("site-map.yaml", "systems: {SYSA: }\nroles: {parmlib: {libraries: [A.PRIVATE.*]}}\n",
     "FAIL: SITE_MAP_FILE: roles.parmlib.libraries entry 1 must be"),
    ("site-map-gone.yaml", None, "FAIL: SITE_MAP_FILE: not a readable UTF-8 file"),
    ("../site-map.yaml", None, "must be the name of a site-map*.yaml file"),
    ("map.yaml", None, "must be the name of a site-map*.yaml file"),
])
def test_the_site_map_is_checked_on_the_bastion_and_handed_to_the_mapper(tmp_path, name, text, says):
    make_bin_tree(tmp_path, ["common.sh"])
    write_stub(tmp_path / "bin" / "helm", "#!/bin/sh\necho v4.3.0+g0000000\n")
    seen, site = tmp_path / "seen.json", tmp_path / "site"
    (tmp_path / "scripts" / "airgap" / "map_values.py").write_text(
        f"import os\nopen({str(seen)!r}, 'w').write(os.environ['AIRGAP_SITE_MAP'])\n", encoding="utf-8")
    (tmp_path / "src/rosetta").mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "src/rosetta/site_map.py", tmp_path / "src/rosetta/site_map.py")
    site.mkdir()
    example = (REPO / "docs/site-map.example.yaml").read_text(encoding="utf-8")
    if "gone" not in name and "/" not in name:
        (site / name).write_text(text or example, encoding="utf-8")
    (site / "airgap.env").write_text(f"SITE_MAP_FILE={name}\n", encoding="utf-8")
    harness = tmp_path / "scripts" / "airgap" / "probe.sh"
    harness.write_text('#!/bin/sh\n. "$(dirname -- "$0")/common.sh"\nmap_app_values --without-ingest-job\n', encoding="utf-8")
    done = run_sh(harness, {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(site / "airgap.env")}, tmp_path)
    assert says in done.stderr and "PRIVATE" not in done.stderr
    assert (done.returncode == 0) is (not says or says.startswith("WARN")) is seen.exists()
    if seen.exists():
        import yaml

        assert json.loads(seen.read_text(encoding="utf-8")) == yaml.load(text or example, yaml.BaseLoader)


def test_config_check_names_what_the_site_does_not_allow_the_first_model(tmp_path):
    make_bin_tree(tmp_path, ["common.sh", "config.sh"])
    (tmp_path / "airgap.env").write_text("LLM_MODELS_FILE=models.yaml\n", encoding="utf-8")
    (tmp_path / "models.yaml").write_text(MODEL_A + "    tools: [manuals_search]\n    modes: [research]\n", encoding="utf-8")
    done = _run_config_sh(tmp_path, {"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(tmp_path / "airgap.env")},
                          "check")
    shown = done.stdout + done.stderr
    assert done.returncode != 0
    assert "tools (LLM_TOOLS) names manuals_search, which this site does not allow" in shown
    assert "modes (LLM_MODES) names research, which this site has off (RESEARCH_MODE_ENABLED)" in shown


def test_a_host_without_pyyaml_is_told_so(tmp_path):
    real = shutil.which("python3", path=system_path())
    front = tmp_path / "front"
    front.mkdir()
    (front / "python3").write_text(f'#!/bin/sh\nexec {real} -S "$@"\n', encoding="utf-8")  # no site-packages
    (front / "python3").chmod(0o755)
    done = _models_show(tmp_path, "LLM_MODELS_FILE=models.yaml\n", MODEL_A, PATH=system_path(front))
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr == ("FAIL: LLM_MODELS_FILE needs PyYAML (the yaml module) installed for this host's python3; "
                           "a per-user install does not count (docs/install_and_ops.md)\n")


def test_every_field_of_the_models_file_is_one_model_setting(tmp_path):
    """One dictionary: each registry entry with a field is reachable in the file and no other key
    is; none is a secret, an address, a path or a key of another pod; the example offers them all."""
    import yaml
    from scripts.airgap import models_file, tunables
    from scripts.airgap.operator_keys import OPERATOR_KEYS_BY_NAME, model_keys

    schema = json.loads((REPO / "scripts/airgap/models.schema.json").read_text(encoding="utf-8"))
    keys = model_keys()
    assert sorted(models_file.model_keys(schema)) == sorted(keys)
    # The settings an operator must change by hand from one model to the next.
    assert {"LLM_MODEL_REASONING", "LLM_MAX_MODEL_LEN", "LLM_RESERVED_OUTPUT_TOKENS",
            "LLM_THINKING_RESERVE_TOKENS_SIMPLE", "LLM_THINKING_RESERVE_TOKENS_COMPLEX", "LLM_ANSWER_OUTPUT_CEILING",
            "LLM_REASONING_EFFORTS", "LLM_REASONING_EFFORT_SIMPLE", "LLM_REASONING_EFFORT_COMPLEX",
            "LLM_EFFORT_TRANSPORT", "LLM_EXTRA_BODY", "LLM_TOKEN_COUNT_SOURCE", "CHAT_IMAGES_ENABLED",
            "LLM_IMAGE_TOKEN_RESERVE", "ANSWER_HIT_LIMIT"} <= set(keys)
    for name in keys:
        entry = OPERATOR_KEYS_BY_NAME[name]
        assert not entry.sensitive and entry.key_type not in ("secret-ref", "path"), name
        assert not re.search(r"URL|KEY|SECRET|TOKEN$|PASSWORD|HOST|CIDR|INGEST|QDRANT|EMBED|ZOS|STORAGE", name), name
        assert name not in tunables.BY_NAME or tunables.BY_NAME[name].pods == ("agent",), name
    # Uncommented, less the fields that have no default to show, the example sets every other key
    # to its default: the values and the types are the registry's.
    text = re.sub(r"(?m)^    # ", "    ", (REPO / "models.yaml.example").read_text(encoding="utf-8"))
    without = re.findall(r"(?m)^ +\w+:   # ([A-Z_]+)", text)
    models, blocks = models_file.load(re.sub(r"(?m)^ +\w+:   # .*\n", "", text), schema)
    assert {name: model.settings.get("LLM_MAX_MODEL_LEN") for name, model in models.items()} == {
        "large": "1048576", "small": "262144"}
    for model in models.values():
        assert set(model.settings) | set(without) == set(keys)
        assert {key: value for key, value in model.settings.items() if key != "LLM_MAX_MODEL_LEN"
                and value != tunables.shown(OPERATOR_KEYS_BY_NAME[key].default)} == {
            "LLM_MODEL_REASONING": "model-name-in-the-gateway", "LLM_EXTRA_BODY": "{}"}
    assert list(yaml.safe_load(text)["models"]) == ["large", "small"] and blocks == {}


# ------------------------------------------------------------------ Settings preset (SETTINGS_PRESET)


@pytest.mark.parametrize(("operator", "models", "env", "shown"), [
    # The shell and the operator's own line win, each for its own key; an empty line counts as no line.
    ("SETTINGS_PRESET=recommended\nANSWER_NEAR_TOKENS=0\nRETRIEVE_SPLIT_MERGE=\n", None, {"ANSWER_SELECT_CANDIDATES": "60"},
     ["ANSWER_NEAR_TOKENS = 0  [set (file)]", "ANSWER_SELECT_CANDIDATES = 60  [set (env)]",
      "RETRIEVE_SPLIT_MERGE = by_evidence  [set (preset recommended)]",
      "RETRIEVE_MAX_CHUNKS_PER_DOC = 10  [set (preset recommended)]", "ANSWER_HIT_LIMIT = 16  [default]"]),
    ("SETTINGS_PRESET=deep-reading\nLLM_MODELS_FILE=models.yaml\n", MODEL_A + "    evidence: {per_manual: 4}\n", {},
     ["RETRIEVE_MAX_CHUNKS_PER_DOC = 4  [set (models.yaml)]", "ANSWER_NEAR_TOKENS = 12000  [set (preset deep-reading)]",
      "RETRIEVE_SPLIT_MERGE = by_evidence  [set (preset deep-reading)]"]),
    ("SETTINGS_PRESET=recommended+deep-tools\nTOOL_RESEARCH_MAX_STEPS=9\n", None, {},
     ["TOOL_RESEARCH_MAX_STEPS = 9  [set (file)]", "ANSWER_NEAR_TOKENS = 6000  [set (preset recommended+deep-tools)]",
      "TOOL_RESEARCH_STAGE_BUDGET_S = 66  [set (preset recommended+deep-tools)]"]),
], ids=["operator file and shell", "models file", "two lists"])
def test_a_preset_fills_only_what_the_operator_left_out_and_config_show_names_it(tmp_path, operator, models, env, shown):
    done = _models_show(tmp_path, operator, models, **env)
    assert done.returncode == 0, done.stderr
    assert [line for line in shown if f"  {line}\n" not in done.stdout] == []


def test_a_misspelt_preset_stops_with_the_list_of_names(tmp_path):
    done = _models_show(tmp_path, "SETTINGS_PRESET=recomended\n", None)
    assert (done.returncode, done.stdout, done.stderr) == (
        1, "", ("FAIL: SETTINGS_PRESET must be one of recommended, deep-reading, deep-tools, recommended+deep-tools, "
                "deep-reading+deep-tools; remove the line for the shipped settings\n"))


@pytest.mark.parametrize(("preset", "operator", "models", "says"), [
    ("recommended", "", None, "none overridden"),
    ("recommended", "ANSWER_NEAR_TOKENS=0\nRETRIEVE_SPLIT_MERGE=by_document\n", None,
     "2 overridden (RETRIEVE_SPLIT_MERGE, ANSWER_NEAR_TOKENS)"),
    # Each list has its line; the times that the preset fits to the site are its own, not overridden ones.
    ("recommended+deep-tools", "TOOL_RESEARCH_MAX_ZOS_CALLS=4\n", None,
     "none overridden\n==> Preset deep-tools: 11 keys, 1 overridden (TOOL_RESEARCH_MAX_ZOS_CALLS)"),
    # A field that one model writes counts for that model only: the other gets the preset's value.
    ("recommended", "LLM_MODELS_FILE=models.yaml\n",
     MODEL_A + "  small: {model: model-b, window: 262144, evidence: {near_tokens: 0}}\n",
     "1 overridden (ANSWER_NEAR_TOKENS for models.small)"),
], ids=["none", "two", "two lists", "one model"])
def test_a_stage_that_a_stage_started_holds_the_preset_and_says_what_is_overridden(tmp_path, preset, operator, models, says):
    """validate and deploy print the line through this function, by themselves and below pipeline or apply."""
    make_bin_tree(tmp_path, ["common.sh", "preflight.sh"])
    (tmp_path / "airgap.env").write_text(f"SETTINGS_PRESET={preset}\n{operator}", encoding="utf-8")
    if models:
        (tmp_path / "models.yaml").write_text(models, encoding="utf-8")
    stage = tmp_path / "scripts" / "airgap" / "probe.sh"
    stage.write_text('#!/bin/sh\n. "$(dirname -- "$0")/common.sh"\n. "$(dirname -- "$0")/preflight.sh"\nexport_operator_env\n'
                     '[ -z "${OUTER:-}" ] || OUTER="" exec sh scripts/airgap/probe.sh\ndescribe_tunables "==> "\n',
                     encoding="utf-8")
    done = run_sh(stage, {"PATH": system_path(tmp_path / "bin"), "OUTER": "1"}, tmp_path)
    assert done.returncode == 0, done.stderr
    assert "ANSWER_SELECT_CANDIDATES=80" in done.stdout
    assert done.stdout.endswith(f"\n==> Preset recommended: 5 keys, {says}\n")
