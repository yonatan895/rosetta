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
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts import extension_surface as surface
from scripts.airgap import limits_file, model_config, operator_keys

from rosetta import limits
from rosetta.agent import (
    answer,
    answer_tools,
    chat_compact,
    gitlab_tool,
    splunk_tool,
    user_message,
)
from rosetta.agent import app as app_mod
from rosetta.agent.source_result import SourceRead
from rosetta.agent.tokenizer import FallbackTokenizer
from rosetta.config import Settings
from rosetta.gateways import common as gateways_common
from rosetta.gateways import gitlab, splunk
from rosetta.ports import ChatMessage
from rosetta.retrieve import rerank
from rosetta.retrieve.query import SearchHit
from tests.helpers_airgap import REPO, make_bin_tree, system_path
from tests.helpers_helm import parsed
from tests.test_cross_process_contracts import _base_zos_env, _helm_render, _run_mapper

SUPPLIED = "supplied-text-never-shown"


def _constant(owner: str) -> object:
    """The value the source gives `file:CONSTANT` or `file:Class.field`, read and not imported: of a
    limit the process reads itself, the default in `limits.held(name, default)`."""
    path, name = owner.split(":")
    text = (REPO / path).read_text(encoding="utf-8")
    if name.startswith("Settings."):
        return Settings.model_fields[name.partition(".")[2]].default
    if path.endswith("values.yaml"):
        held = yaml.safe_load(text)
        for part in name.split("."):
            held = held[part]
        return held
    if not path.endswith(".py"):  # the shell's ${NAME:-default}, a template's dig "NAME" default
        found = re.search(rf'^{name}=\${{{name}:-(\d+)}}|"{name}" "?(\w+)"? ', text, re.MULTILINE)
        assert found, owner
        value = found[1] or found[2]
        return int(value) if value.isdigit() else value
    body: list[ast.stmt] = ast.parse(text).body
    owning, _, name = name.rpartition(".")
    if owning:
        body = next(node.body for node in body if isinstance(node, ast.ClassDef) and node.name == owning)
    for node in body:
        target = node.targets[0] if isinstance(node, ast.Assign) else getattr(node, "target", None)
        if isinstance(target, ast.Name) and target.id == name:
            value = node.value  # type: ignore[attr-defined]
            if isinstance(value, ast.Call):
                assert ast.unparse(value.func) == "limits.held", owner
                value = value.args[1]
            return eval(ast.unparse(value), {"__builtins__": {}})
    raise AssertionError(f"{owner} does not exist")


def test_every_default_is_what_the_release_holds() -> None:
    for entry in limits.LIMITS:
        held = [_constant(owner) for owner in entry.owners]
        assert held and all(value == entry.default and type(value) is type(entry.default) or (
            isinstance(entry.default, float) and value == entry.default) for value in held), (entry.name, held)
        assert limits.amount(entry.minimum) <= limits.amount(entry.default) <= limits.amount(entry.maximum), entry.name
        for owner in (owner for owner in entry.owners if "Settings." in owner):
            bounds = {type(item).__name__: item for item in Settings.model_fields[owner.partition("Settings.")[2]].metadata}
            assert "Ge" not in bounds or bounds["Ge"].ge <= entry.minimum, entry.name
            assert "Le" not in bounds or entry.maximum <= bounds["Le"].le, entry.name
    # What protects the shared z/OS user is never raised.
    assert {entry.name for entry in limits.LIMITS if entry.not_raised} == {
        "zos.max_refused_names", "zos.max_refused_names_per_person", "tracing.sample_ratio"}
    # A rule and a notice judge an unset key at the value a deploy gives it (0: a key without a default).
    registry = operator_keys.OPERATOR_KEYS_BY_NAME
    for rule in limits.RULES:
        for key, default in rule.keys.items():
            if key not in limits.GATEWAY_FIELDS:
                shipped = registry[key].default
                assert limits.amount(shipped or 0) == default or key == "INGEST_TIMEOUT", key
    assert all(bool(registry[key].default) is on for entry in limits.LIMITS for key, on in entry.needs.items())
    for field, default in limits.GATEWAY_FIELDS.items():
        section, _, name = field.partition(" ")[2].partition(".")
        own = {("limits", True): gateways_common.Limits, ("backend", True): splunk.SplunkBackend,
               ("backend", False): gitlab.GitLabBackend}.get((section, field.startswith(limits.SPLUNK_FILE)))
        assert (getattr(own, name) if own else gitlab.LONG_TEXT_LIMIT_DEFAULTS[name]) == default, field
    # What the texts of search.embed_wait_s and the sum of a turn's waits are computed from.
    assert app_mod.HEALTHZ_TIMEOUT_S == limits.READINESS_ENDS_S
    assert Settings.model_fields["embed_timeout_s"].default == limits._EMBED_TIMEOUT_S
    assert limits.BY_NAME["chat.kept_names_chars"].default == chat_compact.USUAL_NAMES_CHARS
    assert limits.BY_NAME["chat.kept_citations"].default == chat_compact.USUAL_CITED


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
    ("splunk:\n  max_templates: 201\n", ("line 2: splunk.max_templates must be a whole number from 1 to 200, "
                                        "in digits without quotes")),
    (f"splunk:\n  max_templates: {SUPPLIED}\n", ("line 2: splunk.max_templates must be a whole number from 1 to 200, "
                                                "in digits without quotes")),
    ("openobserve:\n  storage_size: 10GB\n", ("line 2: openobserve.storage_size must be a size from 5Gi to 10Ti, "
                                               "written as a whole number and Mi, Gi or Ti")),
    ("zos:\n  max_refused_names: 13\n",
     "line 2: zos.max_refused_names must be a whole number from 0 to 12, cannot be raised, in digits without quotes"),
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


def _changed(entry: limits.Limit) -> limits.Value:
    """The end of the range that is not the default: the most, or the least of what only goes down."""
    return entry.minimum if entry.not_raised else entry.maximum


def _site_with_every_reader() -> dict[str, str]:
    """The operator settings that switch on every pod that reads a limit."""
    files = {"ROUTE_DESTINATION_CA_FILE": surface.ROUTE_CA,
             "SPLUNK_GATEWAY_CONFIG_FILE": surface.SPLUNK_CONFIG, "SPLUNK_GATEWAY_CA_FILE": surface.IDP_CA,
             "GITLAB_GATEWAY_CONFIG_FILE": surface.GITLAB_CONFIG, "GITLAB_GATEWAY_CA_FILE": surface.IDP_CA,
             "ZOS_FTP_CA_FILE": surface.IDP_CA}
    return {**surface.MAXIMAL_INPUT, **surface.ZOS_INPUT, **{key: str(REPO / path) for key, path in files.items()},
            "LLM_MAX_MODEL_LEN": "1048576"}


def _every_limit(tmp_path: Path) -> dict[str, str]:
    """The environment of a run whose limits.yaml changes every limit."""
    document: dict[str, dict[str, Any]] = {}
    for entry in limits.LIMITS:
        group, _, name = entry.name.partition(".")
        document.setdefault(group, {})[name] = _changed(entry)
    (tmp_path / "limits.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    return _resolved(tmp_path)


def _wanted(pod: str) -> dict[str, str]:
    return {entry.env[pod]: limits.shown(_changed(entry)) for entry in limits.LIMITS if pod in entry.env}


def _held_env(container: dict[str, Any], pod: str) -> dict[str, str]:
    """Take the variables of the pod's limits out of a container and give them."""
    found = {item["name"]: item["value"] for item in container["env"] if item["name"] in _wanted(pod)}
    container["env"] = [item for item in container["env"] if item["name"] not in found]
    return found


@pytest.mark.parametrize("render", ["release", "ingest"])
def test_a_changed_limit_reaches_its_pods_and_restarts_no_other(tmp_path: Path, render: str) -> None:
    """Through common.sh's resolver, the mapper and helm, every limit changed at once: each pod template
    gains exactly the variables of the limits that pod reads, so one limit alone restarts exactly those."""
    ingest = render == "ingest"
    env = {**_site_with_every_reader(), **({"CORPUS_PVC": "corpus"} if ingest else {})}
    seen = []
    for case, more in (("without", {}), ("with", _every_limit(tmp_path))):
        out = tmp_path / f"{case}-values.yaml"
        mapped = _run_mapper({**env, **more}, out, *([] if ingest else ["--without-ingest-job"]))
        assert mapped.returncode == 0, mapped.stderr
        shown = _helm_render(yaml.safe_load(out.read_text(encoding="utf-8")))
        assert shown.returncode == 0, shown.stderr
        seen.append(parsed(shown.stdout))
    before, after = seen
    assert before.keys() == after.keys()
    for pod in limits.INGEST_PODS[:1] if ingest else ("agent", "openwebui", "splunkGateway", "gitlabGateway", "zosBridge"):
        kind = ("Job", "ingest") if ingest else ("Deployment", limits.PODS[pod])
        first, second = (side[kind]["spec"]["template"]["spec"]["containers"][0] for side in (before, after))
        assert _held_env(first, pod) == {} and _held_env(second, pod) == _wanted(pod) != {}
    if ingest:
        job = before["Job", "ingest"]["spec"], after["Job", "ingest"]["spec"]
        assert [(spec.pop("activeDeadlineSeconds"), spec.pop("backoffLimit")) for spec in job] == [(86400, 1), (604800, 10)]
    else:
        store = ("PersistentVolumeClaim", "openobserve-data"), ("Deployment", "openobserve")
        asked = [(side[store[0]]["spec"]["resources"]["requests"].pop("storage"),
                  side[store[1]]["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"].pop("memory"))
                 for side in (before, after)]
        assert asked == [("10Gi", "2Gi"), ("10Ti", "32Gi")]
        # deploy.rollout_wait_s: no Deployment is called failed while the deploy still waits, and no pod restarts for it.
        patience = [{name: doc["spec"].pop("progressDeadlineSeconds", 600) for (kind, name), doc in side.items()
                     if kind == "Deployment"} for side in (before, after)]
        assert set(patience[1].values()) == {72000} and min(patience[0].values()) == 600 and len(patience[0]) >= 7
        # chat.message_max_chars: the proxy takes the longest message four times over, in Hebrew.
        proxy = [(side.pop(("ConfigMap", "rag-openwebui-proxy"))["data"]["nginx.conf"],
                  side["Deployment", "rag-openwebui"]["spec"]["template"]["metadata"]["annotations"].pop("checksum/proxy-config"))
                 for side in (before, after)]
        for (conf, _), characters in zip(proxy, (131072, 500000), strict=True):
            takes = {int(size) * 2**20 for size in re.findall(r"client_max_body_size (\d+)m;", conf)}
            assert min(takes) >= 4 * len((chr(0x5D0) * characters).encode())
        assert proxy[0][0].replace("size 1m;", "size 4m;").replace("size 55m;", "size 58m;") == proxy[1][0] != proxy[0][0]
        # The night's evaluation runs the agent of the release, limits included; nothing of it restarts.
        assert before.pop(("CronJob", "rag-site-eval")) != after.pop(("CronJob", "rag-site-eval"))
    assert before == after  # and nothing else


def test_every_process_holds_the_value_of_its_variable(tmp_path: Path) -> None:
    """The constants of the code, in a process started as a pod is: the environment decides once."""
    constants = {owner: entry for entry in limits.LIMITS for owner in entry.owners
                 if owner.startswith("src/") and "." not in owner.partition(":")[2] and "LIMIT_" in str(entry.env)}
    code = "import importlib, json, sys\nprint(json.dumps({o: getattr(importlib.import_module(" \
           "o.partition(':')[0][4:-3].replace('/', '.')), o.partition(':')[2]) for o in sys.argv[1:]}))"
    env = {key: value for key, value in _every_limit(tmp_path).items() if key in limits_file.env_names()}
    done = subprocess.run([sys.executable, "-c", code, *constants], cwd=tmp_path, capture_output=True, text=True, check=False,
                          env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO / "src"), "ORT_DISABLE_TELEMETRY": "1", **env})
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {owner: _changed(entry) for owner, entry in constants.items()}
    bad = subprocess.run([sys.executable, "-c", code, "src/rosetta/mcp/refused_names.py:BRIDGE_MAX"], cwd=tmp_path,
                         env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO / "src"), "LIMIT_ZOS_MAX_REFUSED_NAMES": "13"},
                         capture_output=True, text=True, check=False)
    assert bad.returncode == 1 and bad.stderr.endswith(
        "ValueError: zos.max_refused_names (limits.yaml) must be a whole number from 0 to 12, cannot be raised\n")


def _framed(source: str, body: dict[str, Any]) -> dict[str, Any]:
    shown = f'<tool-output tool="{source}">\n{json.dumps(body, ensure_ascii=False)}\n</tool-output>'
    return {"content": [{"type": "text", "text": shown}]}


def test_each_limit_of_the_agent_moves_what_it_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """At the default and at another value, through the function that cuts: what still gets through."""
    alef = chr(0x5D0)  # two bytes
    hits = [SearchHit(chunk_id=f"h{n}", doc_id="M", title="Manual", heading="H", page_start=1, page_label="1",
                      chunk_type="narrative", text="x" * 12_000, score=1.0, cite=f"Manual p. {n}", message_ids=())
            for n in range(70)]
    settings = Settings(_env_file=None)
    pasted = "\n".join(f"12.00.{n % 60:02d} STC00001  IEF{n:03d}I STEP ENDED" for n in range(100, 230))
    rows = {"rows": [{"JOB": f"J{n:07d}", "TEXT": alef * 480} for n in range(1200)], "truncated": False}
    long = {"text": f"{alef * 3} line\n" * 150_000, "truncated": False}
    names = [f"USER.LIB{n:05d}.DATA" for n in range(3000)]
    cited = [ChatMessage(role="assistant", content="An answer.\n\n**Citations:**\n" + "\n".join(
        f"- SA22-{n:04d}-00 Synthetic Reference, Chapter 2 > IEA500I, p. 1-6" for n in range(at, at + 15))) for at in range(10, 70, 15)]
    seen = tuple(gitlab_tool.GitLabObservation("read_file", f"project=t/a file=f{n}", "complete", None,
                                               "2026-12-23T10:00:00Z", "y" * 400_000, 400_000, n) for n in range(1, 5))

    def planned() -> str:
        return answer_tools.build_plan_messages(searched=("q",), catalogue=("dataset_read",), observations=[], hits=hits)[1].content

    def of_the_window() -> int:
        held = answer.build_chat_messages([ChatMessage(role="user", content="Why?")], hits[:1], settings=settings,
                                          tokenizer=FallbackTokenizer(), zos=seen)  # type: ignore[arg-type]
        return held.messages[-1].content.count("y") // 10_000

    cases: tuple[tuple[Any, str, Callable[[], int], dict[Any, int]], ...] = (
        (answer_tools, "PLAN_MAX_EXCERPTS", lambda: planned().count("Manual p. "), {8: 8, 64: 64}),
        (answer_tools, "PLAN_EXCERPT_CHARS", lambda: max(map(len, re.findall("x+", planned()))), {1000: 1000, 8000: 8000}),
        (answer, "ZOS_WINDOW_SHARE", of_the_window, {0.25: 6, 0.6: 14}),
        (user_message, "MAX_DERIVED_IDENTIFIERS",
         lambda: len(set(re.findall(r"IEF\d{3}I", user_message.derive_retrieval_query(pasted, settings)))), {12: 12, 100: 100}),
        (splunk_tool, "MAX_BYTES", lambda: splunk_tool.observation_from_result(
            SourceRead("splunk_search", "t", {"parameters": {"days": 1}}), _framed("t", rows)).rows,
         {65536: 66, 262144: 200}),
        (gitlab_tool, "MAX_BYTES", lambda: gitlab_tool.observation_from_result(SourceRead("read_file", "f"), _framed("t", long)).byte_count
         // 1024, {65536: 63, 1048576: 1023}),
        (chat_compact, "MAX_NAMES_CHARS", lambda: sum(len(one) + 2 for one in chat_compact._carried_names(
            (), [f"I use the library {one} now" for one in names])) // 100, {2000: 20, 20000: 200}),
        (chat_compact, "MAX_CITED", lambda: len(chat_compact.carry(
            chat_compact.Carried((), (), ()), cited, [one.content for one in cited]).cited),
         {40: 40, 55: 55}),
        (rerank, "RERANK_PASSAGE_MAX_CHARS", lambda: len(rerank.format_rerank_text(hits[0])), {3000: 3000, 10000: 10000}),
    )
    for module, constant, measure, wanted in cases:
        for number, through in wanted.items():
            with monkeypatch.context() as patched:
                patched.setattr(module, constant, number)
                assert measure() == through, (constant, number)


@pytest.mark.parametrize(("text", "keys", "says"), [
    ("reads: {planner_chars: 8225}\n", {"LLM_MAX_MODEL_LEN": "32768"},
     ("reads.planner_chars: plan.excerpts times plan.excerpt_chars, and reads.planner_chars for each of the 6 live reads "
     "one answer may make, are together more than 57344 characters, half of the model's window (LLM_MAX_MODEL_LEN); "
     "lower one of them")),
    ("reads: {planner_chars: 8224}\n", {"LLM_MAX_MODEL_LEN": "32768"}, ""),
    ("chat: {message_max_chars: 300000}\n", {"REQUEST_MAX_BODY_BYTES": "1199999"},
     ("chat.message_max_chars: REQUEST_MAX_BODY_BYTES must be at least 4 bytes for each character of a message: raise it, "
      "or lower this limit")),
    ("chat: {message_max_chars: 300000}\n", {"REQUEST_MAX_BODY_BYTES": "1200000"}, ""),
    # The default is never judged: a site without a changed limit is refused nothing.
    ("reads: {planner_chars: 4000}\n", {"LLM_MAX_MODEL_LEN": "8192"}, ""),
    ("search: {qdrant_timeout_s: 60}\n", {"REQUEST_DEADLINE_S": "60", "TOOL_RESEARCH_ENABLED": "false"},
     "search.qdrant_timeout_s: it must be below REQUEST_DEADLINE_S, the time of one whole answer"),
    ("zos: {max_refused_names: 3}\n", {},
     "zos.max_refused_names: zos.max_refused_names_per_person must not be higher than zos.max_refused_names, where 0 is no limit"),
    ("zos: {max_refused_names_per_person: 0}\n", {},
     "zos.max_refused_names_per_person: zos.max_refused_names_per_person must not be higher than zos.max_refused_names, where 0 is no limit"),
    ("zos: {max_refused_names: 0}\n", {}, ""),
    ("ingest: {index_build_wait_s: 86400}\n", {}, ("ingest.index_build_wait_s: ingest.index_build_wait_s must be below "
     "ingest.job_deadline_s: the cluster would stop the Job while it waits")),
    # An operator key raised above what the limit leaves is refused also without a file.
    ("", {"INGEST_SWAP_INDEX_WAIT_S": "86400"},
     "INGEST_SWAP_INDEX_WAIT_S must be below ingest.job_deadline_s: the cluster would stop the Job while it waits"),
])
def test_a_limit_that_contradicts_another_setting_is_refused_by_the_deploy_and_by_the_pod(
    tmp_path: Path, text: str, keys: dict[str, str], says: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "limits.yaml").write_text(text, encoding="utf-8")
    env = {**keys, **(_resolved(tmp_path) if text else {})}
    mapped = _run_mapper({**_base_zos_env(tmp_path), **env}, tmp_path / "values.yaml", "--without-ingest-job")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    if not says:
        assert mapped.returncode == 0, mapped.stderr
        Settings(_env_file=None)  # type: ignore[call-arg]
        return
    where = "limits.yaml line 1: " if text else ""
    assert (mapped.returncode, mapped.stderr) == (1, f"FAIL: {where}{says}\n")
    name = says.partition(": ")[0]
    judge = next((rule.pods for rule in limits.RULES if name in rule.limits and rule.pods), ())
    if judge == ("agent",):
        with pytest.raises(ValueError, match=re.escape(says.replace(": ", " (limits.yaml): ", 1))):
            Settings(_env_file=None)  # type: ignore[call-arg]
    elif judge:
        with pytest.raises(ValueError, match=re.escape("zos.max_refused_names_per_person must not be higher")):
            limits.startup_line(judge[0], env)


def test_a_longer_wait_for_qdrant_counts_in_the_time_of_research_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The deploy and the agent add the same seconds, at the edge where the release's own wait still fits."""
    def both(**more: str) -> list[str]:
        env = {"RESEARCH_MODE_ENABLED": "true", "REQUEST_DEADLINE_S": "200", **more}
        said = []
        with monkeypatch.context() as patched:
            for key, value in env.items():
                patched.setenv(key, value)
            for judge in (lambda: model_config.require_research_mode_starts(env), lambda: Settings(_env_file=None)):  # type: ignore[call-arg]
                try:
                    judge()
                except ValueError as refused:
                    said.append(str(refused))
        return said

    (tmp_path / "limits.yaml").write_text("search:\n  qdrant_timeout_s: 120\n", encoding="utf-8")
    assert both() == []
    deploy, agent = both(**_resolved(tmp_path))
    assert "RESEARCH_MODE_ENABLED=true needs REQUEST_DEADLINE_S above" in deploy and "REQUEST_DEADLINE_S" in agent


def test_what_makes_a_limit_useless_or_costly_is_a_notice(tmp_path: Path) -> None:
    """One file, judged against a site where every one of its limits has no or only part of its effect."""
    files = {}
    for name, fields in (("splunk", {"backend": {"max_rows": 100}, "limits": {"max_rows": 1000, "max_result_bytes": 65536}}),
                         ("gitlab", {"limits": {}})):
        files[name] = tmp_path / f"{name}.json"
        files[name].write_text(json.dumps(fields), encoding="utf-8")
    (tmp_path / "limits.yaml").write_text(
        "chat:\n  kept_citations: 80\ngitlab:\n  max_read_bytes: 1048576\ningest:\n  job_deadline_s: 172800\n"
        "  scan_page_size: 10000\nopenobserve:\n  storage_size: 20Gi\nreads:\n  planner_chars: 5000\n"
        "search:\n  embed_wait_s: 30\n  qdrant_timeout_s: 100\nsplunk:\n  max_rows: 500\n", encoding="utf-8")
    keys = {"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_LISTING_ROWS": "100", "INGEST_COPY_STREAMS": "8",
            "REQUEST_DEADLINE_S": "180",
            "SPLUNK_GATEWAY_CONFIG_FILE": str(files["splunk"]), "GITLAB_GATEWAY_CONFIG_FILE": str(files["gitlab"]),
            "TOOL_RESEARCH_MAX_ZOS_CALLS": "20", "TOOL_RESEARCH_MAX_GITLAB_CALLS": "8",
            "INGEST_TIMEOUT": "3600", "INGEST_SEAL_READERS": "16", "INGEST_MEMORY_LIMIT": "8Gi",
            "OPENOBSERVE_RETENTION_DAYS": "90"}
    said = limits_file.notices({**keys, **_resolved(tmp_path)})
    assert said.pop(0) == (
        "TOOL_RESEARCH_MAX_ZOS_CALLS is above TOOL_RESEARCH_MAX_SOURCE_CALLS, the reads of all sources together, which ends "
        "the reads first: raise that too; TOOL_RESEARCH_MAX_GITLAB_CALLS is above what TOOL_RESEARCH_MAX_STEPS times "
        "TOOL_RESEARCH_READS_PER_STEP lets one answer read: raise one of them too")
    assert said == [f"limits.yaml line {line}: {text}" for line, text in (
        (11, ("reads.planner_chars: a member list of TOOL_RESEARCH_LISTING_ROWS rows, at about 60 characters each, is cut "
             "to this limit")),
        (4, ("gitlab.max_read_bytes: one such read is larger than the part of the model's window that all live reads of an "
            "answer share, so its end is cut all the same; raise reads.window_share or LLM_MAX_MODEL_LEN for it to have "
            "its effect")),
        (16, ("splunk.max_rows: the gateway gives less, so this has no effect above it: raise "
             "SPLUNK_GATEWAY_CONFIG_FILE backend.max_rows too")),
        (4, ("gitlab.max_read_bytes: the gateway gives less, so this has no effect above it: raise "
            "GITLAB_GATEWAY_CONFIG_FILE limits.max_result_bytes too")),
        (13, ("search.embed_wait_s: WORD_SEARCH_FALLBACK_ENABLED is off, so this is the wait of the readiness check alone, "
             "which ends after 11 seconds in all: a value above 10 changes nothing")),
        (14, ("search.qdrant_timeout_s: the longest waits of one answer for Qdrant, the embedding endpoint, the live reads "
             "are together 180 seconds, not less than REQUEST_DEADLINE_S: an answer that meets all of them ends with an "
             "error")),
        (6, ("ingest.job_deadline_s: the ingest command stops waiting after INGEST_TIMEOUT, while the Job may run on until "
            "this limit; raise INGEST_TIMEOUT to it")),
        (7, ("ingest.scan_page_size: each of the 8 INGEST_COPY_STREAMS reads such a page at the same time, together about "
            "4375 MiB in the ingest and as much again in Qdrant; watch the memory of both")),
        (7, ("ingest.scan_page_size: pages of this size, for INGEST_SEAL_READERS or INGEST_COPY_STREAMS readers at once, "
            "take more than half of INGEST_MEMORY_LIMIT; the ingest may run out of memory")),
        (9, ("openobserve.storage_size: OPENOBSERVE_RETENTION_DAYS keeps more days for this volume than the release's 14 "
            "days in 10Gi; a full volume drops new records without a message, so watch how full it is")),
        (2, "chat.kept_citations: it has no effect while CHAT_COMPACT_AT_TOKENS is off or not set"))]
    enough = {**keys, "TOOL_RESEARCH_LISTING_ROWS": "50", "LLM_MAX_MODEL_LEN": "1048576",
              "WORD_SEARCH_FALLBACK_ENABLED": "true", "INGEST_COPY_STREAMS": "1", "REQUEST_DEADLINE_S": "270",
              "INGEST_TIMEOUT": "172800", "INGEST_MEMORY_LIMIT": "32Gi", "OPENOBSERVE_RETENTION_DAYS": "28",
              "TOOL_RESEARCH_MAX_STEPS": "20", "TOOL_RESEARCH_MAX_SOURCE_CALLS": "28", "CHAT_COMPACT_AT_TOKENS": "100000"}
    files["splunk"].write_text('{"backend": {"max_rows": 500}, "limits": {"max_rows": 500}}', encoding="utf-8")
    files["gitlab"].write_text('{"limits": {"max_result_bytes": 1048576}}', encoding="utf-8")
    assert [one.partition(": ")[2].partition(":")[0] for one in limits_file.notices({**enough, **_resolved(tmp_path)})] == [
        "gitlab.max_read_bytes"]  # 1 MiB is a little more than a quarter of the 1M window
    # 80 pages need 2000 + 60 * 80 + 4000 tokens, a quarter of 43200.
    room = limits_file.notices({**enough, "CHAT_COMPACT_AT_TOKENS": "43199", **_resolved(tmp_path)})[-1]
    assert room == (
        "limits.yaml line 2: chat.kept_citations: the summary of a long chat gets a quarter of CHAT_COMPACT_AT_TOKENS in a "
        "prompt, here 10799 tokens, which cannot hold all that chat.kept_names_chars and chat.kept_citations allow: what goes "
        "beyond their defaults is then shown only in part. Raise CHAT_COMPACT_AT_TOKENS, or lower one of them")
    (tmp_path / "limits.yaml").write_text("ingest:\n  index_build_wait_s: 43200\n", encoding="utf-8")
    assert limits_file.notices({"INGEST_SWAP_INDEX_WAIT_S": "43200", **_resolved(tmp_path)}) == [
        ("limits.yaml line 2: ingest.index_build_wait_s: ingest.index_build_wait_s and INGEST_SWAP_INDEX_WAIT_S are together "
         "not less than ingest.job_deadline_s: the cluster can stop the Job in the second wait")]


def test_a_pod_names_its_changed_limits_and_no_value_at_start() -> None:
    env = {"CHAT_MAX_BODY_CHARS": "200000", "MCP_FTP_LISTING_MAX_LINES": "20000", "LIMIT_READS_PLANNER_CHARS": "4000",
           "QDRANT_TIMEOUT_S": "3"}  # older than the table: its Setting owns the range
    assert json.loads(limits.startup_line("agent", env)) == {
        "action": "limits_changed", "limits": ["chat.message_max_chars", "search.qdrant_timeout_s"]}
    assert limits.startup_line("splunkGateway", env) == ""
    # The bridge judges the pair of refused names itself.
    with pytest.raises(ValueError, match="zos.max_refused_names_per_person must not be higher"):
        limits.startup_line("zosBridge", {"LIMIT_ZOS_MAX_REFUSED_NAMES": "3"})


@pytest.mark.parametrize(("names_chars", "pages"), [(10000, 40), (2000, 400), (20000, 400)])
def test_a_longer_list_in_the_summary_never_costs_what_the_release_would_show(
    monkeypatch: pytest.MonkeyPatch, names_chars: int, pages: int
) -> None:
    """From a prompt too small for the release's own lists to one that holds the longest: every line, name and page of
    the summary at the defaults is still there, and what is left out is counted."""
    names = tuple(f"USER.LIB{n:05d}.DATA" for n in range(names_chars // 20))
    cited = tuple(f"SA22-{n:04d}-00 Synthetic Reference, Chapter 2 > IEA{n:03d}I, p. {n}-6" for n in range(pages))
    reads = tuple(f"dataset_read USER.PARMLIB(MEM{n:03d}) read from z/OS: complete" for n in range(12))
    written = "\n".join(f"The person set value {n} and asked what follows." for n in range(60))

    def entry(room: int, *held: tuple[str, ...]) -> str:
        return chat_compact.prompt_entry(f"{written}\n\n{chat_compact.Carried(*held).lines()}", room)[0]

    every = (*written.split("\n"), *names, *cited, *reads)

    cut = set()
    for room in (2000, 4000, 6000, 8000, 12000, 20000, 60000):
        usual = entry(room, names[-100:], cited[-40:], reads)
        with monkeypatch.context() as patched:
            patched.setattr(chat_compact, "MAX_NAMES_CHARS", names_chars)
            patched.setattr(chat_compact, "MAX_CITED", pages)
            longer = entry(room, names, cited, reads)
        assert {one for one in every if one in usual} <= {one for one in every if one in longer}, room
        kept = sum(one in longer for one in (*names, *cited))
        said = [int(found) for found in re.findall(r"(\d+) more, not shown", longer)]
        assert not said or sum(said) == len(names) + len(cited) - kept
        cut.add(bool(said))
    assert cut == {True, False}
