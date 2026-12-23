"""limits.yaml from the operator's file to the processes that hold each limit (docs/deploy.md#limits-file).

The table is src/rosetta/limits.py. That each limit moves where it bites is tested with the behaviour
it limits; here: the defaults are the owners' constants, the file is read strictly, and a changed
limit reaches exactly the pods that read it."""

from __future__ import annotations

import ast
import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts import extension_surface as surface
from scripts.airgap import limits_file, operator_keys

from rosetta import limits
from rosetta.config import Settings
from rosetta.mcp import __main__ as mcp_main
from tests.helpers_airgap import REPO, make_bin_tree, system_path
from tests.helpers_openwebui import docs_pipe, fresh_docs_pipe
from tests.test_cross_process_contracts import _base_zos_env, _helm_render, _run_mapper

SUPPLIED = "supplied-text-never-shown"


def _constant(owner: str) -> object:
    """The value the source gives `file:CONSTANT` or `file:Class.field`, read and not imported."""
    path, name = owner.split(":")
    if name.startswith("Settings."):
        return Settings.model_fields[name.partition(".")[2]].default
    for node in ast.parse((REPO / path).read_text(encoding="utf-8")).body:
        target = node.targets[0] if isinstance(node, ast.Assign) else getattr(node, "target", None)
        if isinstance(target, ast.Name) and target.id == name:
            return ast.literal_eval(node.value)  # type: ignore[attr-defined]
    raise AssertionError(f"{owner} does not exist")


def test_every_default_is_what_the_release_holds() -> None:
    for entry in limits.LIMITS:
        held = [_constant(owner) for owner in entry.owners]
        assert held and all(value == entry.default for value in held), entry.name
        for owner in (owner for owner in entry.owners if "Settings." in owner):
            bounds = {type(item).__name__: item for item in Settings.model_fields[owner.partition("Settings.")[2]].metadata}
            assert bounds["Ge"].ge <= entry.minimum and entry.maximum <= bounds["Le"].le, entry.name
    message = limits.BY_NAME["chat.message_max_chars"]
    for raw, held in ((str(message.minimum), message.minimum), (str(message.maximum), message.maximum)):
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("X", raw)
            assert docs_pipe._deployed_limit(message.name, "X", 1000, 500000) == held
    # A rule judges an unset key at the value a deploy gives it.
    for rule in limits.RULES:
        for key, default in rule.keys.items():
            assert operator_keys.OPERATOR_KEYS_BY_NAME[key].default == default, key


def _show(tmp_path: Path, text: str | bytes | None, operator: str = "LIMITS_FILE=limits.yaml\n", *,
          name: str = "limits.yaml", **env: str) -> subprocess.CompletedProcess[str]:
    """airgap:config show over an operator file with a limits file beside it, outside the checkout."""
    tree, site = tmp_path / "tree", tmp_path / "site"
    if not tree.exists():
        tree.mkdir()
        make_bin_tree(tree, ["common.sh", "config.sh"])
    site.mkdir(exist_ok=True)
    (site / "airgap.env").write_text(operator, encoding="utf-8")
    if text is not None:
        (site / name).write_bytes(text.encode() if isinstance(text, str) else text)
    return subprocess.run(["sh", str(tree / "scripts/airgap/config.sh"), "show"], cwd=tree, capture_output=True, text=True,
                          env={"PATH": system_path(tree / "bin"), "AIRGAP_ENV": str(site / "airgap.env"), **env}, check=False)


@pytest.mark.parametrize(("text", "says"), [
    (f"splunk:\n  {SUPPLIED}: 1\n", "line 2: not a limit of this release; limits.yaml.example lists every one"),
    ("splunk:\n  max_template: 40\n", ("line 2: not a limit of this release (did you mean splunk.max_templates?); "
                                      "limits.yaml.example lists every one")),
    ("splunkk:\n  max_templates: 40\n", ("line 1: not a limit of this release (did you mean splunk?); "
                                        "limits.yaml.example lists every one")),
    # A key of the operator file, by its own name and by its last words.
    ("ZOWE_MCP_TIMEOUT_S: 60\n", ("line 1: ZOWE_MCP_TIMEOUT_S is a key of the operator file (airgap.env): set it "
                                 "there, not in this file")),
    ("reads:\n  listing_rows: 60\n", ("line 2: TOOL_RESEARCH_LISTING_ROWS is a key of the operator file (airgap.env): "
                                     "set it there, not in this file")),
    ("splunk:\n  max_templates: 201\n", ("line 2: splunk.max_templates must be a whole number from 1 to 200, written "
                                        "in digits without quotes")),
    (f"splunk:\n  max_templates: {SUPPLIED}\n", ("line 2: splunk.max_templates must be a whole number from 1 to 200, "
                                                "written in digits without quotes")),
    ("splunk:\n  max_templates: 40\n  max_templates: 41\n", "line 3: a field of splunk is written twice"),
    ("splunk:\n# max_templates: 40\n", "line 1: splunk must hold its limits, indented below it"),
    ("splunk: &a {max_templates: 40}\n", "line 1: an anchor or alias, which this file does not take: write the value out"),
    (f"- {SUPPLIED}\n", "line 1: the file must hold groups of limits, each limit below its group's name"),
])
def test_a_file_that_is_not_plain_known_limits_is_refused(tmp_path: Path, text: str, says: str) -> None:
    done = _show(tmp_path, text)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr == f"FAIL: limits.yaml {says}\n"


@pytest.mark.parametrize(("text", "operator", "env", "says"), [
    ("splunk: {max_templates: 40}\n", "NAMESPACE=x\n", {}, "limits.yaml is beside the operator file but LIMITS_FILE is not set"),
    (None, "LIMITS_FILE=limits.yaml\n", {}, "LIMITS_FILE: limits.yaml is not a readable regular file beside the operator file"),
    (None, "LIMITS_FILE=../limits.yaml\n", {}, "LIMITS_FILE must be the name of a limits*.yaml file beside the operator file, not a path"),
    # The one place for a limit: neither the operator file nor the environment, with or without the file.
    (None, "TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES=40\n", {},
     "TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES is a limit, not a key of the operator file or the environment: set it in limits.yaml"),
    ("splunk: {max_templates: 40}\n", "LIMITS_FILE=limits.yaml\n", {"TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES": "41"},
     ("TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES is set outside limits.yaml (or the file changed while a stage ran): "
     "splunk.max_templates in that file is the one place for it")),
])
def test_a_limits_file_counts_only_by_its_key_and_is_the_one_place(tmp_path: Path, text: str | None, operator: str,
                                                                   env: dict[str, str], says: str) -> None:
    done = _show(tmp_path, text, operator, **env)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr.startswith(f"FAIL: {says}")


def test_a_file_that_changes_nothing_counts_as_none(tmp_path: Path) -> None:
    """The example as it is copied, and every limit of it at its default: nothing for a pod."""
    example = (REPO / "limits.yaml.example").read_text(encoding="utf-8")
    uncommented = re.sub(r"(?m)^# (?=[a-z_]+:$|  )", "", example.partition("\n\n")[2])
    written = yaml.safe_load(uncommented)
    assert {f"{group}.{name}": value for group, below in written.items() for name, value in below.items()} == {
        entry.name: entry.default for entry in limits.LIMITS}
    for text in (example, uncommented):
        done = _show(tmp_path, text)
        assert done.returncode == 0, done.stderr
        assert re.search(r"(?m)^Limits from limits.yaml \(sha256 [0-9a-f]{64}\): none changed$", done.stdout)
        (tmp_path / "limits.yaml").write_text(text, encoding="utf-8")
        assert limits_file.chart_values(_resolved(tmp_path)) == {}


def _resolved(tmp_path: Path) -> dict[str, str]:
    """What common.sh exports for the limits.yaml in this directory."""
    lines = limits_file.assignments(str(tmp_path / "airgap.env"), "limits.yaml", {}, [])
    return dict(word.split("=", 1) for word in shlex.split(lines) if "=" in word)


def _changed(entry: limits.Limit) -> limits.Number:
    """A value of the range that is not the default, the most where the default is not that."""
    return entry.minimum if entry.only_lowered else entry.maximum


def _site_with_every_reader() -> dict[str, str]:
    """The operator settings that switch on every pod that reads a limit."""
    files = {"ROUTE_DESTINATION_CA_FILE": surface.ROUTE_CA,
             "SPLUNK_GATEWAY_CONFIG_FILE": surface.SPLUNK_CONFIG, "SPLUNK_GATEWAY_CA_FILE": surface.IDP_CA,
             "GITLAB_GATEWAY_CONFIG_FILE": surface.GITLAB_CONFIG, "GITLAB_GATEWAY_CA_FILE": surface.IDP_CA,
             "ZOS_FTP_CA_FILE": surface.IDP_CA}
    return {**surface.MAXIMAL_INPUT, **surface.ZOS_INPUT, **{key: str(REPO / path) for key, path in files.items()},
            "LLM_MAX_MODEL_LEN": "1048576"}


def _templates(values: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each rendered workload's pod template by the name of the workload."""
    shown = _helm_render(values)
    assert shown.returncode == 0, shown.stderr
    return {doc["metadata"]["name"]: doc["spec"]["template"] for doc in yaml.safe_load_all(shown.stdout)
            if doc and doc["kind"] in ("Deployment", "StatefulSet", "Job")}


def test_a_changed_limit_reaches_its_pods_and_restarts_no_other(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Through common.sh's resolver, the mapper and helm, every limit changed at once: each pod template
    gains exactly the variables of the limits that pod reads, so one limit alone restarts exactly those."""
    document: dict[str, dict[str, Any]] = {}
    for entry in limits.LIMITS:
        group, _, name = entry.name.partition(".")
        document.setdefault(group, {})[name] = _changed(entry)
    (tmp_path / "limits.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    env, out = _site_with_every_reader(), tmp_path / "values.yaml"
    seen = []
    for more in ({}, _resolved(tmp_path)):
        mapped = _run_mapper({**env, **more}, out, "--without-ingest-job")
        assert mapped.returncode == 0, mapped.stderr
        seen.append(_templates(yaml.safe_load(out.read_text(encoding="utf-8"))))
    before, after = seen
    assert before.keys() == after.keys()
    for pod, workload in limits.PODS.items():
        first, second = before.pop(workload)["spec"]["containers"][0], after.pop(workload)["spec"]["containers"][0]
        want = {entry.env[pod]: limits.shown(_changed(entry)) for entry in limits.LIMITS if pod in entry.env}
        assert want, pod
        assert {item["name"]: item["value"] for item in second["env"] if item not in first["env"]} == want
        assert [item for item in second.pop("env") if item["name"] not in want] == first.pop("env")
        assert first == second
        if pod == "agent":
            held = Settings(_env_file=None, llm_max_model_len=1048576, **{key.lower(): text for key, text in want.items()})  # type: ignore[arg-type]
            known = {key.lower() for key in want} & Settings.model_fields.keys()
            assert {key: limits.shown(getattr(held, key)) for key in known} == {
                key.lower(): text for key, text in want.items() if key.lower() in known}
        for key, text in want.items():
            monkeypatch.setenv(key, text)
    assert before == after  # and no other workload
    # What the processes with their own reading of the environment then hold.
    monkeypatch.setenv("MCP_FTP_TRANSPORT_MODE", "ftps")
    assert mcp_main._config_from_env().listing_max_lines == 50000
    assert fresh_docs_pipe().DEPLOYED_MAX_BODY_CHARS == 500000


@pytest.mark.parametrize(("text", "keys", "says"), [
    ("reads: {planner_chars: 9558}\n", {"LLM_MAX_MODEL_LEN": "32768"},
     ("the 6 live reads one answer may make would fill more than half of the model's window; with this "
     "LLM_MAX_MODEL_LEN and these call limits it can be at most 9557")),
    ("reads: {planner_chars: 9557}\n", {"LLM_MAX_MODEL_LEN": "32768"}, ""),
    # The default is never judged: a site without a changed limit is refused nothing.
    ("reads: {planner_chars: 4000}\n", {"LLM_MAX_MODEL_LEN": "8192"}, ""),
])
def test_a_limit_that_contradicts_another_setting_is_refused_by_the_deploy_and_by_the_pod(
    tmp_path: Path, text: str, keys: dict[str, str], says: str
) -> None:
    (tmp_path / "limits.yaml").write_text(text, encoding="utf-8")
    env = {**keys, **_resolved(tmp_path)}
    held = {name.lower(): value for name, value in env.items() if name.lower() in Settings.model_fields}
    mapped = _run_mapper({**_base_zos_env(tmp_path), **env}, tmp_path / "values.yaml", "--without-ingest-job")
    if not says:
        assert mapped.returncode == 0, mapped.stderr
        Settings(_env_file=None, **held)  # type: ignore[arg-type]
        return
    assert (mapped.returncode, mapped.stderr) == (1, f"FAIL: limits.yaml line 1: reads.planner_chars: {says}\n")
    with pytest.raises(ValueError, match=re.escape(f"reads.planner_chars (limits.yaml): {says}")):
        Settings(_env_file=None, **held)  # type: ignore[arg-type]


def test_a_limit_another_setting_makes_useless_is_a_notice(tmp_path: Path) -> None:
    (tmp_path / "limits.yaml").write_text("reads:\n  planner_chars: 5000\n", encoding="utf-8")
    assert limits_file.notices({**_resolved(tmp_path), "TOOL_RESEARCH_LISTING_ROWS": "84"}) == [
        ("limits.yaml line 2: reads.planner_chars: a member list of TOOL_RESEARCH_LISTING_ROWS rows, at about 60 "
        "characters each, is cut to this limit")]
    assert limits_file.notices({**_resolved(tmp_path), "TOOL_RESEARCH_LISTING_ROWS": "83"}) == []


def test_a_pod_names_its_changed_limits_and_no_value_at_start() -> None:
    env = {"CHAT_MAX_BODY_CHARS": "200000", "MCP_FTP_LISTING_MAX_LINES": "20000", "TOOL_RESEARCH_PLAN_OBSERVATION_CHARS": "4000"}
    assert json.loads(limits.startup_line("agent", env)) == {"action": "limits_changed", "limits": ["chat.message_max_chars"]}
    assert limits.startup_line("splunkGateway", env) == ""
    with pytest.raises(ValueError, match=r"^zos\.max_listing_lines \(limits\.yaml\) must be a whole number from 1000 to 50000$"):
        limits.startup_line("zosBridge", {"MCP_FTP_LISTING_MAX_LINES": "999"})
