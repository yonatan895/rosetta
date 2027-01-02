"""Every site tunable (scripts/airgap/tunables.py) keeps the registry's rules, and every
Settings field has a stated place.

A new entry needs no test of its own. What every row must hold is one check over the whole
registry: its Setting exists with the same default and a Field range that holds the operator
range; alone, it starts the agent with the value validate took; a refused value is refused at
validate, in the mapper and at render by a message that names the key and never the supplied
text; unset renders nothing; a set value reaches exactly the declared pods and changes nothing
else; airgap:config lists and bounds it; validate and deploy say what is set. What a text means
is one case per kind of row (one_of_each), not one per row."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable
from pathlib import Path

import annotated_types
import pytest
import yaml
from pydantic import ValidationError
from scripts.airgap import config_tool, model_config, operator_keys, presets, tunables

from rosetta import limits
from rosetta.config import Settings
from tests import helpers_helm
from tests.helpers_airgap import (
    CHECKED_FILES,
    copy_repo_files,
    make_bin_tree,
    run_main,
    system_path,
    write_stub,
)

REPO = Path(__file__).resolve().parent.parent
CHART = REPO / "charts" / "rosetta"
AIRGAP = REPO / "scripts" / "airgap"
BASE = {
    "IMAGE_SHA": "a" * 40, "INTERNAL_REGISTRY": "registry.example.internal/rosetta",
    "NAMESPACE": "mainframe-rag", "STORAGE_CLASS": "block", "CORPUS_PVC": "corpus", "EMBED_MODEL": "m",
    "DENSE_DIM": "768", "EMBED_MODEL_REVISION": "rev-1", "EMBED_BASE_URL": "http://embed.example.invalid/v1",
    "OPENWEBUI_ENABLED": "false", "QDRANT_SHARD_NUMBER": "6", "QDRANT_REPLICATION_FACTOR": "3",
    "QDRANT_WRITE_CONSISTENCY_FACTOR": "2", "PATH": "/usr/bin:/bin",
}
NAMES = {entry.name for entry in tunables.TUNABLES}
# The ones the operator file takes: the others are set per model in the models file only.
SITE_KEYS = [entry for entry in tunables.TUNABLES if not entry.models_only]
SUPPLIED = "zz-supplied-text-zz"
# The template whose pod each name in tunables.PODS is, and the rendered object it becomes.
# The agent's env list is the shared template the Deployment (and the site-evaluation CronJob) includes.
POD_TEMPLATES = {"agent": ("_agent-env.tpl", "Deployment/rag-agent"), "ingest": ("ingest-job.yaml", "Job/ingest")}
# A closed choice held apart from the live entries, so that type's parser, message and schema stay
# held whatever the live choices become.
CHOICE = tunables.Tunable("SAMPLE_CHOICE", "enum", "first", ("agent",), "operational", "A sample closed choice.",
                          choices=("first", "second"))


# Lists of group names as a directory writes them: any script, a backslash, blanks inside a name and
# a semicolon, which every other list of names refuses.
GROUP_KEYS = {"ZOS_TOOL_GROUPS", "SPLUNK_TOOL_GROUPS", "GITLAB_TOOL_GROUPS", "SITE_TOOL_GROUPS", "SITE_TOOL_AUTHOR_GROUPS"}
# Texts one list of names refuses beyond what every list refuses, written out per entry.
MORE_REFUSED = {"QUERY_HEBREW_PREFIXES": ["true", "1", "\u05d4\u05d4\u05d4", "\u05d4a"]}


def is_number(entry: tunables.Tunable) -> bool:
    return entry.kind in ("int", "float")


def parsed_as(entry: tunables.Tunable) -> tuple:
    """What the tooling's parser, message and schema branch on."""
    zero = is_number(entry) and entry.minimum <= 0 <= entry.maximum
    return entry.kind, entry.pattern, bool(entry.most), bool(entry.id_chars), entry.lifted_by, zero


def read_as(entry: tunables.Tunable) -> tuple:
    """That, and what decides how the agent reads the key: its Setting's type and each rule of the
    field but its bounds, which every row is held to."""
    field = Settings.model_fields[entry.setting]
    bounds = (annotated_types.Ge, annotated_types.Gt, annotated_types.Le, annotated_types.Lt)
    validators = [name for name, found in Settings.__pydantic_decorators__.field_validators.items()
                  if entry.setting in found.info.fields]
    return *parsed_as(entry), str(field.annotation), *validators, *(
        type(rule).__name__ for rule in field.metadata if not isinstance(rule, bounds))


def one_of_each(shape: Callable[[tunables.Tunable], tuple], entries: Iterable[tunables.Tunable]) -> pytest.MarkDecorator:
    """One case per kind of row, the first entry of each `shape`: a new entry of a known shape adds no
    case, and one of a new shape adds its own."""
    first: dict[tuple, tunables.Tunable] = {}
    for entry in entries:
        first.setdefault(shape(entry), entry)
    return pytest.mark.parametrize("entry", first.values(), ids=lambda entry: entry.name)


def supplied(entry: tunables.Tunable) -> str:
    """SUPPLIED as text the entry refuses: with blanks for a list of names, which takes it, with
    slashes for a sentence, which takes blanks too, and with a "$" for group names, which take both."""
    if entry.name in GROUP_KEYS:
        return f"{SUPPLIED}$"
    return SUPPLIED.replace("-", " " if entry.most else "/") if entry.kind == "str" else SUPPLIED


def ends(entry: tunables.Tunable) -> tuple[tunables.Value, tunables.Value]:
    """The two ends of what the operator may set."""
    if entry.kind == "bool":
        return False, True
    if entry.kind == "enum":
        return entry.choices[0], entry.choices[-1]
    if entry.kind == "str":
        # A sentence (no list) ends at its longest: 400 characters.
        return entry.example, ",".join([entry.example] * entry.most) if entry.most else "A" * 400
    return entry.minimum, entry.maximum  # type: ignore[return-value]


def sample(entry: tunables.Tunable) -> tunables.Value:
    """An accepted value that is not the default; a fraction where the type has one."""
    low, high = ends(entry)
    if entry.kind == "float" and low != high:
        return float(low) + 0.5
    return high if entry.default != high else low


def expectations(entry: tunables.Tunable) -> tuple[dict[str, tunables.Value], list[str]]:
    """(texts the one parsing rule accepts, with their value; texts it refuses). Written
    out per type, apart from the parser: right spellings, near misses, and spellings only
    the agent's own parser would take."""
    low, high = ends(entry)
    if entry.kind == "bool":
        return {"true": True, "false": False}, [
            SUPPLIED, " ", "True", "FALSE", "yes", "no", "on", "off", " true", "false ", "1", "0"]
    if entry.kind == "enum":
        return {choice: choice for choice in entry.choices}, [
            SUPPLIED, " ", str(low).capitalize(), f" {low}", f"{low} ", "true", "1"]
    if entry.kind == "str" and not entry.most:
        # What sh, YAML or the prompt's own form could read as more than text is refused.
        return {low: low, high: high, "A": "A"}, [  # type: ignore[dict-item]
            supplied(entry), " ", ",", f" {low}", f"{low} ", f"{low}\n", f"{low}\nQuery", f"{high}A",
            *[f"a{mark}b" for mark in "\"'$`\\:;#&|<>(){}*?!~=%\t\xe9"]]
    if entry.name in GROUP_KEYS:
        names = ["CORP\\Mainframe Team", "צוות מערכת,CORP\\équipe", "a;b", "A" * 120]
        return {low: low, high: high, **{text: text for text in names}}, [  # type: ignore[dict-item]
            supplied(entry), " ", f"{low},", f",{low}", f"{low},,{low}", f"{low}, {low}", f"{low} ,{low}", f" {low}",
            f"{low} ", f"{low}\n", ",".join([str(low)] * 9), "A" * 121, *[f"a{mark}b" for mark in "\"'$\t\n"]]
    if entry.kind == "str":
        longest = ["A" * entry.id_chars] if entry.id_chars else []
        return {low: low, high: high, **{text: text for text in longest}}, [  # type: ignore[dict-item]
            supplied(entry), " ", f"{low},", f",{low}", f"{low},,{low}", f"{low}, {low}", f"{low};{low}",
            f" {low}", f"{low} ", f"{low}\n", ",".join([str(low)] * (entry.most + 1)),
            *[f"{text}A" for text in longest], *MORE_REFUSED.get(entry.name, [])]
    accepted: dict[str, tunables.Value] = {}
    refused = [SUPPLIED, " ", "true", "1_0", "1e1", "0x10", ".5", "٣", "NaN", "inf", "--1", "9" * 19,
               tunables.shown(low - 1), tunables.shown(high + 1)]  # type: ignore[operator]
    for end in (low, high):
        plain = tunables.shown(end)
        accepted |= {plain: end, f"0{plain}": end}
        refused += [f"+{plain}", f" {plain}", f"{plain} ", f"{plain}\n", f"{plain}e0", f"{plain}.", f"{plain}_0", f"{plain},0"]
        if plain != "0":
            refused.append(f"-{plain}")
        if entry.kind == "float":
            accepted[f"{plain}.0"] = end
        else:
            refused += [f"{plain}.0", f"{plain}.5"]
    if entry.kind == "float":
        refused.append(f"{tunables.shown(high)}.5")
        if low < high:  # type: ignore[operator]
            accepted |= {f"{tunables.shown(low)}.5": low + 0.5, f"{tunables.shown(low)}.25": low + 0.25}  # type: ignore[operator]
    if low <= 0 <= high:  # type: ignore[operator]
        accepted["-0"] = 0
    else:
        refused.append("-0")
    return accepted, refused


# Keys an entry's whole range needs beside it, written out per entry: an effort word stands only
# when the served set lists it (model_config.require_plan_effort_sent and Settings refuse it
# otherwise: test_a_planning_effort_the_pod_would_refuse_... and test_config hold that rule). The
# auto-compact threshold's top needs the largest window (test_a_compact_threshold_...).
COMPANIONS = {name: {"LLM_REASONING_EFFORTS": "low,medium,high,xhigh"} for name in (
    "TOOL_RESEARCH_PLAN_EFFORT", "LLM_REASONING_EFFORT_QUICK", "LLM_REASONING_EFFORT_THOROUGH")}
COMPANIONS["CHAT_COMPACT_AT_TOKENS"] = COMPANIONS["LLM_GOAL_WINDOW_TOKENS"] = {"LLM_MAX_MODEL_LEN": "1048576"}
COMPANIONS["LLM_GOAL_COMPACT_AT_TOKENS"] = {"LLM_MAX_MODEL_LEN": "1048576", "LLM_GOAL_WINDOW_TOKENS": "1000000"}
# The store the keys add to: the operator's keys, and what the chart then gives the agent.
COMPANIONS["FEEDBACK_LIVE_AND_FAILED_ENABLED"] = COMPANIONS["FEEDBACK_REPLAY_ENABLED"] = {
    "FEEDBACK_ENABLED": "true", "FEEDBACK_SECRET": "feedback", "FEEDBACK_URL": "http://rag-feedback:8080",
    "FEEDBACK_API_KEY": "synthetic"}
# The Job of limits.yaml, which must outlive the longest wait (common.sh gives the file as this text).
COMPANIONS["INGEST_SWAP_INDEX_WAIT_S"] = {"AIRGAP_LIMITS": json.dumps(
    {"file": "limits.yaml", "limits": {"ingest.job_deadline_s": {"value": 604800, "line": 2}}})}
# What the operator sets beside all the site keys at once: the window the highest threshold needs, the store
# and the Job's deadline.
BESIDE = {**COMPANIONS["CHAT_COMPACT_AT_TOKENS"], **COMPANIONS["INGEST_SWAP_INDEX_WAIT_S"],
          "FEEDBACK_ENABLED": "true", "FEEDBACK_SECRET": "feedback"}


def together(pick: Callable[[tunables.Tunable], tunables.Value]) -> dict[str, tunables.Value]:
    """Every site key at once with the value `pick` gives it, but for one pair no pod starts with:
    the reading window gives way to the near passages
    (test_near_passages_beside_the_reading_window_are_refused_...)."""
    chosen = {entry.name: pick(entry) for entry in SITE_KEYS}
    return {**chosen, "ANSWER_WINDOW_ENABLED": False} if chosen["ANSWER_NEAR_TOKENS"] else chosen


def companion(entry: tunables.Tunable) -> dict[str, str]:
    """The key a dependent switch needs, set true (test_a_switch_that_needs_another_...), and the
    keys COMPANIONS gives the entry."""
    return {**({entry.needs: "true"} if entry.needs else {}), **COMPANIONS.get(entry.name, {})}


def agent_reads(monkeypatch: pytest.MonkeyPatch, entry: tunables.Tunable, text: str) -> object:
    """The Setting as the agent starts with it when its pod holds `text` under the key (and
    the key it needs, if any, true)."""
    with monkeypatch.context() as scoped:
        scoped.setattr(os, "environ", {**companion(entry), entry.name: text})
        return getattr(Settings(_env_file=None), entry.setting)


def run_tool(script: str, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """One operator script with the base keys and `env`."""
    return run_main(script, *args, env={**BASE, **env})


def helm_template(values: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return helpers_helm.helm("template", "x", CHART, "-f", values, *extra)


def render(tmp_path: Path, env: dict[str, str]) -> tuple[str, list[dict]]:
    """(values text, rendered objects) of the mapper then helm for one operator environment."""
    out = tmp_path / "values.yaml"
    done = run_tool("map_values.py", "--out", str(out), env=env)
    assert done.returncode == 0, done.stderr
    shown = helm_template(out)
    assert shown.returncode == 0, shown.stderr
    return out.read_text(encoding="utf-8"), [doc for doc in yaml.safe_load_all(shown.stdout) if doc]


def object_name(doc: dict) -> str:
    return f"{doc['kind']}/{doc['metadata']['name']}"


def containers(doc: dict) -> list[dict]:
    spec = doc.get("spec", {}).get("template", {}).get("spec", {})
    return [*spec.get("initContainers", []), *spec.get("containers", [])]


def without_tunables(docs: list[dict]) -> list[dict]:
    """The objects with every tunable env entry taken out of every container."""
    plain = yaml.safe_load(yaml.safe_dump(docs))
    for doc in plain:
        for container in containers(doc):
            if "env" in container:
                container["env"] = [item for item in container["env"] if item["name"] not in NAMES]
    return plain


def tunable_env(docs: list[dict]) -> dict[str, dict[str, str]]:
    """Per rendered object, the tunable env entries of its containers."""
    found: dict[str, dict[str, str]] = {}
    for doc in docs:
        held = {item["name"]: item["value"] for container in containers(doc)
                for item in container.get("env", []) if item["name"] in NAMES}
        if held:
            found[object_name(doc)] = held
    return found


def test_the_registry_is_well_formed():
    assert len(NAMES) == len(tunables.TUNABLES), "a tunable is declared twice"
    for entry in tunables.TUNABLES:
        assert entry.kind in tunables.KINDS and entry.klass in tunables.CLASSES, entry.name
        assert entry.pods and set(entry.pods) <= set(tunables.PODS) and len(set(entry.pods)) == len(entry.pods)
        assert entry.description.strip() and "\n" not in entry.description, entry.name
        assert (entry.kind == "enum") == bool(entry.choices), entry.name
        assert (entry.kind == "str") == bool(entry.pattern and entry.shape), entry.name
        assert is_number(entry) == (entry.minimum is not None and entry.maximum is not None), entry.name
        if is_number(entry):
            assert entry.minimum <= entry.maximum, entry.name
    # One list: every declaration is an operator key built from it, set in the file or the
    # environment (the Task bridge does not carry it), and none is also written by hand.
    for entry in tunables.TUNABLES:
        key = operator_keys.OPERATOR_KEYS_BY_NAME[entry.name]
        assert key.surfaces == {"shell_snapshot", "preflight", "tunable"} | (
            set() if entry.models_only else {"example"}), entry.name
        assert not entry.models_only or entry.model_field, entry.name
        assert (key.key_type, key.min_value, key.max_value, key.allowed_values, key.description) == (
            entry.kind, entry.minimum, entry.maximum, entry.choices, entry.description)
        assert key.default == (None if entry.unset_means else entry.default)
        # The birth rule holds for the declaration itself, not only for the registry --check reads.
        assert (key.lifecycle, key.exit_evidence, key.review_by) == (
            entry.lifecycle, entry.exit_evidence, entry.review_by)
        assert operator_keys.lifecycle_findings((key,)) == [], entry.name
    assert [key.name for key in operator_keys.OPERATOR_KEYS if "tunable" in key.surfaces] == [
        entry.name for entry in tunables.TUNABLES]
    assert NAMES.isdisjoint(operator_keys.task_bridge_keys())
    assert set(tunables.PODS) == set(POD_TEMPLATES)
    # The pod environment comes from the one block: no template names a key, and the block
    # is included once in each listed pod's template and in no other.
    for path in sorted([*(CHART / "templates").glob("*.yaml"), *(CHART / "templates").glob("*.tpl")]):
        text = path.read_text(encoding="utf-8")
        assert not [name for name in NAMES if f"name: {name}\n" in text], path.name
        pods = [pod for pod, (template, _) in POD_TEMPLATES.items() if template == path.name]
        assert text.count('include "rosetta.tunablesEnv"') == len(pods), path.name
        for pod in pods:
            assert f'include "rosetta.tunablesEnv" (dict "pod" "{pod}" "ctx" $)' in text


def test_every_setting_has_the_default_and_a_range_that_holds_the_operator_range():
    for entry in tunables.TUNABLES:
        field = Settings.model_fields[entry.setting]
        assert field.default == entry.default and type(field.default) is type(entry.default), entry.name
        if not is_number(entry):
            continue
        for bound in field.metadata:
            assert not isinstance(bound, annotated_types.Ge) or entry.minimum >= bound.ge, entry.name
            assert not isinstance(bound, annotated_types.Gt) or entry.minimum > bound.gt, entry.name
            assert not isinstance(bound, annotated_types.Le) or entry.maximum <= bound.le, entry.name
            assert not isinstance(bound, annotated_types.Lt) or entry.maximum < bound.lt, entry.name
        # The default is in the operator range, or the entry says what unset does and no
        # operator value reaches it: a default that means "none" is reachable only by unset.
        assert bool(entry.unset_means) != (entry.minimum <= entry.default <= entry.maximum), entry.name


def test_every_key_alone_starts_the_agent_with_the_value_validate_took(monkeypatch):
    """Both ends of each range and a value between, beside the keys the entry needs (COMPANIONS): a rule
    between Settings that one of them breaks would stop the pod after a passed validate."""
    for entry in tunables.TUNABLES:
        for value in {*ends(entry), sample(entry)}:
            text = tunables.shown(value)
            started = agent_reads(monkeypatch, entry, text)
            assert entry.parse(text) == value == started and type(started) is type(entry.parse(text)), (entry.name, text)
            if not entry.models_only:
                done = run_tool("model_config.py", env={**companion(entry), entry.name: text})
                assert (done.returncode, done.stderr) == (0, ""), (entry.name, text)


@one_of_each(parsed_as, [*tunables.TUNABLES, CHOICE])
def test_one_parsing_rule_takes_the_plain_spelling_and_refuses_every_other_with_the_fixed_message(entry):
    accepted, refused = expectations(entry)
    for text, value in accepted.items():
        assert entry.parse(text) == value and type(entry.parse(text)) is type(entry.default), text
    for text in refused:
        with pytest.raises(ValueError) as caught:
            entry.parse(text)
        assert str(caught.value) == entry.message(), text
    low, high = ends(entry)
    family = {"int": f"an integer from {low} to {high}", "bool": "true/false",
              "enum": "one of " + ", ".join(entry.choices), "str": entry.shape,
              "float": f"a number from {tunables.shown(low)} to {tunables.shown(high)}"}
    # The one dependent range names the key that lifts it (ADR-0017 D6).
    lifted = {"TOOL_RESEARCH_DEADLINE_S": " without LONG_ANSWER_CHECK_PASSED=true (1 to 3599 with it)"}
    assert entry.message() == f"{entry.name} must be {family[entry.kind]}{lifted.get(entry.name, '')}"


def test_a_closed_choice_gets_a_closed_schema():
    assert CHOICE.schema() == {"type": "string", "enum": ["first", "second"]}
    assert CHOICE.message() == "SAMPLE_CHOICE must be one of first, second"


def test_the_dense_quantization_key_takes_its_two_forms_and_refuses_any_other_at_validate(tmp_path):
    message = "FAIL: DENSE_QUANTIZATION must be one of scalar_int8, turboquant_bits4\n"
    for text in ("turbo4", "bits4", "int8", "TURBOQUANT_BITS4", "turboquant_bits8"):
        done = run_tool("model_config.py", env={"DENSE_QUANTIZATION": text})
        assert (done.returncode, done.stdout, done.stderr) == (1, "", message), text
    for text in ("scalar_int8", "turboquant_bits4"):
        assert run_tool("model_config.py", env={"DENSE_QUANTIZATION": text}).returncode == 0, text


@one_of_each(read_as, tunables.TUNABLES)
def test_the_tooling_and_the_agent_read_one_text_as_one_value(entry, monkeypatch):
    """Both directions: what the tooling accepts the agent reads as the same value, from the
    operator's text and from the pod's; what the agent would refuse at start-up the tooling
    has refused."""
    accepted, refused = expectations(entry)
    agent_refused = 0
    for text in [*accepted, *refused]:
        try:
            value = entry.parse(text)
        except ValueError:
            value = None
        try:
            started = agent_reads(monkeypatch, entry, text)
        except ValidationError:
            agent_refused += 1
            assert value is None, f"the agent refuses {text!r}, the tooling took it"
            continue
        if value is not None:
            assert started == value and type(started) is type(value), text
            assert agent_reads(monkeypatch, entry, tunables.shown(value)) == value, text
    assert agent_refused, "no text the agent refuses was tried"


def test_a_switch_that_needs_another_is_refused_true_alone_everywhere(monkeypatch, tmp_path):
    """The one dependent switch: true without the key it needs is refused with the same
    names-only message at validate and in the mapper, and the agent refuses to start; with
    the key it needs, or false, it is accepted. Unset, it is off where the key it needs is
    set off, so one line switches both off. A malformed value is still the entry's own
    refusal, before any rule between keys."""
    dependent = [entry for entry in tunables.TUNABLES if entry.needs]
    assert [(entry.name, entry.needs) for entry in dependent] == [
        ("TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED", "ANSWER_OBSERVATION_EVIDENCE_ENABLED")]
    entry = dependent[0]
    message = "TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED=true needs ANSWER_OBSERVATION_EVIDENCE_ENABLED=true"
    assert entry.needs_message() == message
    out = tmp_path / "values.yaml"
    for alone in ({entry.name: "true", entry.needs: "false"},):
        with pytest.raises(ValueError) as caught:
            tunables.effective(alone)
        assert str(caught.value) == message
        for done in (run_tool("model_config.py", env=alone), run_tool("map_values.py", "--out", str(out), env=alone)):
            assert (done.returncode, done.stderr, done.stdout) == (1, f"FAIL: {message}\n", "") and not out.exists()
        with monkeypatch.context() as scoped:
            for name in NAMES:
                scoped.delenv(name, raising=False)
            for name, value in alone.items():
                scoped.setenv(name, value)
            with pytest.raises(ValidationError) as refused:
                Settings(_env_file=None)
            assert message in str(refused.value)
    for accepted, on in (({entry.name: "true", entry.needs: "true"}, True), ({entry.name: "true"}, True), ({}, True),
                         ({entry.name: "false"}, False), ({entry.needs: "false"}, False)):
        assert run_tool("model_config.py", env=accepted).returncode == 0
        assert tunables.effective(accepted)[entry.setting] is on, accepted
        with monkeypatch.context() as scoped:
            for name in NAMES:
                scoped.delenv(name, raising=False)
            for name, value in accepted.items():
                scoped.setenv(name, value)
            assert getattr(Settings(_env_file=None), entry.setting) is on, accepted
    with pytest.raises(ValueError) as caught:
        tunables.effective({entry.name: "yes"})
    assert str(caught.value) == entry.message()


SERVED_AND_SENT = {"LLM_REASONING_EFFORTS": "low,medium,high", "LLM_EFFORT_TRANSPORT": "top_level"}


@pytest.mark.parametrize(("env", "message", "cure"), [
    ({"TOOL_RESEARCH_PLAN_EFFORT": "high"}, "TOOL_RESEARCH_PLAN_EFFORT must be one of LLM_REASONING_EFFORTS or lowest",
     SERVED_AND_SENT),
    ({"TOOL_RESEARCH_PLAN_EFFORT": "medium", "LLM_EFFORT_TRANSPORT": "none"},
     ("TOOL_RESEARCH_PLAN_EFFORT other than lowest needs LLM_EFFORT_TRANSPORT top_level or chat_template: "
      "with none no effort is sent"), SERVED_AND_SENT),
    ({"CALLER_MODEL_KEYS_ENABLED": "true", "LLM_MODEL_REASONING": "m", "LLM_BASE_URL": "http://llm.example.invalid/v1"},
     ("CALLER_MODEL_KEYS_ENABLED=true needs an https:// LLM_BASE_URL (or GATEWAY_BASE_URL): the model keys of users "
      "and departments would cross the network unencrypted. Set the gateway's https:// address, with "
      "GATEWAY_CA_CONFIGMAP for a site CA, or CALLER_MODEL_KEYS_ENABLED=false"),
     {"LLM_BASE_URL": "https://llm.example.invalid/v1"}),
], ids=["effort-not-listed", "effort-not-sent", "callers-keys-in-plain"])
def test_a_combination_the_pod_would_refuse_stops_validate_the_mapper_and_config_check(
    env, message, cure, tmp_path, monkeypatch
):
    """The agent's start-up rules between keys, restated: the same names-only message at validate,
    in the mapper, in airgap:config check and from the agent; with the cure it passes."""
    from scripts.airgap.config_tool import check_config

    out = tmp_path / "values.yaml"
    for done in (run_tool("model_config.py", env=env), run_tool("map_values.py", "--out", str(out), env=env)):
        assert (done.returncode, done.stderr, done.stdout) == (1, f"FAIL: {message}\n", "") and not out.exists()
    assert message in check_config({"OPENWEBUI_ENABLED": "false", **env})[0]
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError) as refused:
        Settings(_env_file=None)
    assert message in str(refused.value)
    assert run_tool("model_config.py", env={**env, **cure}).returncode == 0


@pytest.mark.parametrize(("env", "most"), [
    ({}, 251264),
    ({"LLM_MAX_MODEL_LEN": "1000000"}, 989120),
    ({"LLM_RESERVED_OUTPUT_TOKENS": "16384", "LLM_THINKING_RESERVE_TOKENS_COMPLEX": "32768"}, 212864),
])
def test_a_compact_threshold_the_pod_would_refuse_stops_validate_the_mapper_and_config_check(env, most, tmp_path, monkeypatch):
    """The highest threshold a window holds beside the reserves, the larger thinking reserve and
    the margin: one more is refused by the agent and by the three operator checks, which name the
    number that fits."""
    from scripts.airgap.config_tool import check_config

    out = tmp_path / "values.yaml"
    fits, over = ({**env, "CHAT_COMPACT_AT_TOKENS": str(most + extra)} for extra in (0, 1))
    assert run_tool("model_config.py", env=fits).returncode == 0
    message = (f"CHAT_COMPACT_AT_TOKENS must be at most {most}: LLM_MAX_MODEL_LEN less LLM_RESERVED_OUTPUT_TOKENS, "
               "the larger thinking reserve and a margin of 128 tokens")
    for done in (run_tool("model_config.py", env=over), run_tool("map_values.py", "--out", str(out), env=over)):
        assert (done.returncode, done.stderr, done.stdout) == (1, f"FAIL: {message}\n", "") and not out.exists()
    assert message in check_config({"OPENWEBUI_ENABLED": "false", **over})[0]
    for name in env:
        monkeypatch.setenv(name, env[name])
    assert Settings(_env_file=None, chat_compact_at_tokens=most).chat_compact_at_tokens == most
    with pytest.raises(ValueError, match="must not exceed LLM_MAX_MODEL_LEN"):
        Settings(_env_file=None, chat_compact_at_tokens=most + 1)


_MODEL = {"LLM_MODEL_REASONING": "m", "LLM_BASE_URL": "http://vllm:8000/v1"}


@pytest.mark.parametrize(("env", "outcome"), [
    ({"LLM_MAX_MODEL_LEN": "11279"}, "refused"),  # 2560 + 8192 + 128 + 399
    ({"LLM_MAX_MODEL_LEN": "11280"}, "leaves 400 tokens for the question"),
    ({"LLM_MAX_MODEL_LEN": "17880"}, None),
    ({"LLM_MAX_MODEL_LEN": "16384", "LLM_THINKING_RESERVE_TOKENS_COMPLEX": "16384"},
     "leaves no room for a complex question"),
    ({"LLM_MAX_MODEL_LEN": "4096", "LLM_MODEL_REASONING": ""}, None),  # no model: nothing to answer with
])
def test_a_window_its_reserves_fill_stops_validate_the_mapper_config_check_and_the_start(env, outcome, tmp_path):
    """From 400 tokens of room on there is a notice only: a window that answers is never refused
    (test_served_models.py holds the 400 below the agent's shortest prompt)."""
    from scripts.airgap.config_tool import check_config

    from rosetta.agent.served_models import require_answer_window

    env = {**_MODEL, **env}
    out = tmp_path / "values.yaml"
    model = Settings(_env_file=None, llm_model_id="m1", **{key.lower(): value for key, value in env.items()})
    checked = run_tool("model_config.py", env=env)
    mapped = run_tool("map_values.py", "--without-ingest-job", "--out", str(out), env=env)
    errors = check_config({"OPENWEBUI_ENABLED": "false", **env})[0]
    if outcome == "refused":
        numbers = ("LLM_MAX_MODEL_LEN is 11279, and the reserves leave no room in it for a question, whose "
                   "instructions take at least 400 tokens: LLM_RESERVED_OUTPUT_TOKENS 2560, "
                   "LLM_THINKING_RESERVE_TOKENS_SIMPLE 8192, LLM_THINKING_RESERVE_TOKENS_COMPLEX 8192 and a "
                   "margin of 128. Set LLM_MAX_MODEL_LEN to the window the model is served with, or lower the "
                   "reserves")
        assert checked.stderr == mapped.stderr == f"FAIL: {numbers}\n" and not out.exists()
        assert numbers in errors
        with pytest.raises(RuntimeError) as refused:
            require_answer_window([model])
        assert str(refused.value) == f"model m1: {numbers}"
        other = {"id": "b", "label": "B", "settings": env}
        several = run_tool("model_config.py", env={**_MODEL, tunables.MODELS_ENV: json.dumps(
            {"keys": sorted(env), "models": [{**other, "id": "a", "settings": _MODEL}, other]})})
        assert several.stderr == f"FAIL: models.b: {numbers}\n"
        disabled = run_tool("model_config.py", env={**_MODEL, tunables.MODELS_ENV: json.dumps(
            {"keys": sorted(env), "models": [{**other, "id": "a", "settings": _MODEL}], "disabled": [other]})})
        assert (disabled.returncode, disabled.stdout) == (
            0, f"    WARNING: models.b is disabled and would be refused if it were enabled: {numbers}\n")
    else:
        assert checked.returncode == mapped.returncode == 0, checked.stderr + mapped.stderr
        require_answer_window([model])
        assert not [error for error in errors if "LLM_MAX_MODEL_LEN" in error]
        assert (f"Notice: LLM_MAX_MODEL_LEN {outcome}" in checked.stdout) if outcome else "Notice" not in checked.stdout


def test_unset_writes_no_values_and_no_environment(tmp_path):
    values, docs = render(tmp_path, {})
    assert "tunables" not in values and tunable_env(docs) == {}
    # KEY= is unset, as for every operator key.
    out = tmp_path / "empty.yaml"
    assert run_tool("map_values.py", "--out", str(out), env=dict.fromkeys(NAMES, "")).returncode == 0
    assert out.read_text(encoding="utf-8") == values


def zero_led(value: tunables.Value) -> str:
    """A number with leading zeros, which the one rule takes; any other value as shown."""
    number = isinstance(value, int | float) and not isinstance(value, bool)
    return f"00{tunables.shown(value)}" if number and value >= 0 else tunables.shown(value)  # type: ignore[operator]


@pytest.mark.parametrize("pick", [lambda entry: ends(entry)[0], lambda entry: ends(entry)[1], sample],
                         ids=["lowest", "highest", "sample"])
def test_set_values_reach_exactly_the_declared_pods_and_change_nothing_else(pick, tmp_path):
    chosen = together(pick)
    values, docs = render(tmp_path, {**BESIDE, **{name: tunables.shown(value) for name, value in chosen.items()}})
    _, plain = render(tmp_path, BESIDE)
    assert yaml.safe_load(values)["tunables"] == {
        pod: {entry.name: chosen[entry.name] for entry in SITE_KEYS if pod in entry.pods}
        for pod in tunables.PODS}
    # The pod's text is the value in its one plain spelling, however the operator wrote it.
    assert tunable_env(docs) == {
        POD_TEMPLATES[pod][1]: {entry.name: tunables.shown(chosen[entry.name])
                                for entry in SITE_KEYS if pod in entry.pods}
        for pod in tunables.PODS}
    out = tmp_path / "zeros.yaml"
    assert run_tool("map_values.py", "--out", str(out),
                    env={**BESIDE, **{name: zero_led(value) for name, value in chosen.items()}}).returncode == 0
    assert out.read_text(encoding="utf-8") == values
    # A stopped agent pod outlives its longest turn, so TOOL_RESEARCH_DEADLINE_S moves these two
    # (test_agent_pod_outlives_its_longest_turn holds their values).
    for doc in (*docs, *plain):
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "rag-agent":
            del doc["spec"]["progressDeadlineSeconds"], doc["spec"]["template"]["spec"]["terminationGracePeriodSeconds"]
    assert without_tunables(docs) == plain
    # In name order after the pod's own entries, so a new key never moves an existing one.
    for doc in docs:
        for container in containers(doc):
            held = [item["name"] for item in container.get("env", [])]
            tail = [name for name in held if name in NAMES]
            assert tail == sorted(tail) and held[len(held) - len(tail):] == tail


def test_the_generations_job_gets_no_tunable_and_a_refused_value_still_stops_it(tmp_path):
    out = tmp_path / "generations.yaml"
    env = {name: tunables.shown(value) for name, value in together(sample).items()}
    env |= BESIDE
    done = run_tool("map_values.py", "--out", str(out), "--generations-arg", "list", env=env)
    assert done.returncode == 0, done.stderr
    assert "tunables" not in out.read_text(encoding="utf-8")
    shown = helm_template(out, "--show-only", "templates/ingest-job.yaml")
    assert shown.returncode == 0, shown.stderr
    docs = [doc for doc in yaml.safe_load_all(shown.stdout) if doc]
    assert [object_name(doc) for doc in docs] == ["Job/generations"] and tunable_env(docs) == {}
    out.unlink()
    entry = tunables.TUNABLES[0]
    refused = run_tool("map_values.py", "--out", str(out), "--generations-arg", "list", env={entry.name: SUPPLIED})
    assert refused.returncode == 1 and refused.stderr == f"FAIL: {entry.message()}\n" and not out.exists()


def test_a_key_of_one_model_is_refused_outside_the_models_file():
    one = next(entry for entry in tunables.TUNABLES if entry.models_only)
    done = run_tool("model_config.py", env={one.name: tunables.shown(sample(one))})
    assert done.returncode == 1 and done.stderr == (
        f"FAIL: {one.name} is set in the models file only, as {one.model_field} of a model "
        "(LLM_MODELS_FILE, docs/deploy.md#models-file)\n")


def test_a_refused_value_of_any_key_stops_validate_and_the_mapper_before_any_values_file(tmp_path):
    out = tmp_path / "values.yaml"
    for entry in SITE_KEYS:
        low, high = ends(entry)
        others = [tunables.shown(high + 1), tunables.shown(low - 1)] if is_number(entry) else [
            "," if entry.kind == "str" else "1"]
        for text in [supplied(entry), *others]:
            for done in (run_tool("model_config.py", env={entry.name: text}),
                         run_tool("map_values.py", "--out", str(out), env={entry.name: text})):
                assert (done.returncode, done.stdout, done.stderr) == (1, "", f"FAIL: {entry.message()}\n"), (entry.name, text)
                assert not out.exists(), (entry.name, text)


@pytest.mark.parametrize("fault", ["another type or place", "above the range", "below the range"])
def test_the_chart_refuses_what_the_mapper_would_never_write(fault, tmp_path):
    """Someone who bypasses the mapper is stopped at render, which names every wrong value at once: one
    of another type or outside the range (a lifted one: its widest, the template holds the rest), a
    key that is not declared and a key under a pod that does not read it."""
    values, wrong = tmp_path / "values.yaml", tmp_path / "wrong.json"
    assert run_tool("map_values.py", "--out", str(values), env={}).returncode == 0
    numbers = [entry for entry in tunables.TUNABLES if is_number(entry)]
    named = {"another type or place": {entry: supplied(entry) for entry in tunables.TUNABLES},
             "above the range": {entry: (entry.lifted_maximum or entry.maximum) + 1 for entry in numbers},
             "below the range": {entry: entry.minimum - 1 for entry in numbers}}[fault]
    chosen = {pod: {entry.name: value for entry, value in named.items() if pod in entry.pods} for pod in tunables.PODS}
    misplaced = {pod: {entry.name: sample(entry) for entry in tunables.TUNABLES if pod not in entry.pods} | {"NOT_A_TUNABLE": 1}
                 for pod in tunables.PODS} if fault == "another type or place" else {}
    wrong.write_text(json.dumps({"tunables": {
        **{pod: {**chosen[pod], **misplaced.get(pod, {})} for pod in tunables.PODS},
        **({"not-a-pod": {}} if misplaced else {})}}), encoding="utf-8")
    done = helm_template(values, "-f", str(wrong))
    assert done.returncode != 0
    assert set(re.findall(r"at '/tunables/(.+?)/(.+?)':", done.stderr)) == {
        (pod, name) for pod in tunables.PODS for name in chosen[pod]}
    assert {pod: set(re.findall(r"'(.+?)'", names)) for pod, names in re.findall(
        r"at '/tunables/?(.*?)': additional properties (.+) not allowed", done.stderr)} == {
        **{pod: set(names) for pod, names in misplaced.items()}, **({"": {"not-a-pod"}} if misplaced else {})}


def test_a_lifted_range_holds_only_while_its_key_is_true():
    """ADR-0017 D6 as decided 2026-12-10: the paced-check record lifts the mode deadline's range
    to the second below the route timeout's ceiling, at validate, in the mapper and in
    airgap:config check; without it the range and its message are the entry's own."""
    entry = tunables.BY_NAME["TOOL_RESEARCH_DEADLINE_S"]
    assert (entry.lifted_by, entry.lifted_maximum) == ("LONG_ANSWER_CHECK_PASSED", 3599)
    paced = {"LONG_ANSWER_CHECK_PASSED": "true", "ROUTE_TIMEOUT_S": "3600"}
    assert tunables.effective({**paced, entry.name: "3599"})["tool_research_deadline_s"] == 3599
    lifted = f"{entry.name} must be a number from 1 to 3599 with LONG_ANSWER_CHECK_PASSED=true"
    unlifted = (f"{entry.name} must be a number from 1 to 299 without LONG_ANSWER_CHECK_PASSED=true "
                "(1 to 3599 with it)")
    assert entry.message() == unlifted
    for values, message in [({entry.name: "300"}, unlifted),
                            ({**paced, "LONG_ANSWER_CHECK_PASSED": "TRUE", entry.name: "3600"}, lifted),
                            ({**paced, entry.name: "3599.5"}, lifted)]:
        with pytest.raises(ValueError) as caught:
            tunables.effective(values)
        assert str(caught.value) == message, values
        errors, _ = config_tool.check_config({**BASE, **values})
        assert message in errors, values
    errors, _ = config_tool.check_config({**BASE, **paced, entry.name: "3599"})
    assert not [error for error in errors if entry.name in error]


def test_airgap_config_lists_and_bounds_every_tunable_from_the_registry(tmp_path):
    shown = config_tool.render_show({}, cli_keys=set())
    assert f"[{tunables.SECTION}]" in shown
    for entry in SITE_KEYS:
        default = "<unset>" if entry.unset_means else tunables.shown(entry.default)
        assert f"  {entry.name} = {default}  [default]\n" in shown
    chosen = {name: tunables.shown(value) for name, value in together(sample).items()}
    shown = config_tool.render_show(chosen, cli_keys=set(chosen))
    for name, text in chosen.items():
        assert f"  {name} = {text}  [set (env)]\n" in shown
    errors, _ = config_tool.check_config({**BASE, **BESIDE, **chosen})
    assert not [error for error in errors if any(name in error for name in NAMES)]
    # One message per refused key, the registry's own, with the looser spellings of the
    # older keys ("1" for a boolean) refused too.
    refused = {entry.name: "1" if entry.kind == "bool" else supplied(entry) for entry in SITE_KEYS}
    errors, _ = config_tool.check_config({**BASE, **refused})
    assert [error for error in errors if any(name in error for name in NAMES)] == [
entry.message() for entry in SITE_KEYS]
    assert SUPPLIED not in "\n".join(errors)
    # A key in the operator file is known, not an "unknown key".
    env_file = tmp_path / "airgap.env"
    env_file.write_text("".join(f"{name}={text}\n" for name, text in chosen.items()), encoding="utf-8")
    errors, _ = config_tool.check_config({**BASE, **chosen}, env_file=env_file)
    assert not [error for error in errors if "unknown key" in error]


def test_what_is_set_is_described_and_measured_keys_away_from_the_default_are_named():
    assert tunables.describe({}) == [] and tunables.off_baseline({}) == []
    assert tunables.describe(dict.fromkeys(NAMES, "")) == []
    assert run_tool("tunables.py", "--describe", "==> ", env={}).stdout == ""
    measured = [entry for entry in SITE_KEYS if entry.klass == "measured"]
    operational = [entry for entry in SITE_KEYS if entry.klass == "operational"]
    assert measured and operational
    # At its default a measured key is set and not named; an operational key is never named.
    # A default outside the operator range (unset_means) is reached only by unset.
    at_default = {entry.name: tunables.shown(entry.default) for entry in measured if not entry.unset_means}
    moved = {entry.name: tunables.shown(sample(entry)) for entry in SITE_KEYS}
    assert tunables.off_baseline({**at_default, **{entry.name: moved[entry.name] for entry in operational}}) == []
    assert tunables.off_baseline(moved) == sorted(entry.name for entry in measured)
    one = next(entry for entry in measured if entry.name in at_default)
    assert tunables.describe({one.name: at_default[one.name]}) == [f"Site tunables set: {one.name}={at_default[one.name]}"]
    done = run_tool("tunables.py", "--describe", "==> ", env=moved)
    assert done.returncode == 0 and done.stderr == ""
    assert done.stdout == (
        "==> Site tunables set: " + ", ".join(f"{name}={moved[name]}" for name in sorted(moved)) + "\n"
        "==> Measured site tunables away from their default: " + ", ".join(sorted(entry.name for entry in measured))
        + " (not the configuration the release was evaluated with)\n")
    # A refused value is shown nowhere.
    done = run_tool("tunables.py", "--describe", "==> ", env={**moved, one.name: SUPPLIED})
    assert (done.returncode, done.stdout, done.stderr) == (1, "", f"FAIL: {one.message()}\n")


def test_effective_gives_every_tunable_setting_as_the_pods_will_hold_it():
    assert tunables.effective({}) == {entry.setting: entry.default for entry in tunables.TUNABLES}
    assert tunables.effective({}) == {entry.setting: Settings.model_fields[entry.setting].default
                                      for entry in tunables.TUNABLES}
    moved = {entry.name: sample(entry) for entry in SITE_KEYS}
    assert tunables.effective({name: tunables.shown(value) for name, value in moved.items()}) == {
        **{entry.setting: entry.default for entry in tunables.TUNABLES},
        **{name.lower(): value for name, value in moved.items()}}
    with pytest.raises(ValueError, match="must be"):
        tunables.effective({tunables.TUNABLES[0].name: SUPPLIED})


# What no preset holds by decision, though the rules below would let it in: a behaviour without a measured gain, a
# value whose right size depends on the window, or a fallback that can hide a fault at a deploy.
KEPT_OUT_OF_PRESETS = {
    "ANSWER_DOCUMENT_FRONT_CHUNKS", "ANSWER_HIT_LIMIT", "ANSWER_NOT_FILED_ENABLED", "ANSWER_SELECT_BY_NEED_ENABLED",
    "ANSWER_WINDOW_ENABLED", "CHAT_COMPACT_AT_TOKENS", "CHAT_FOLLOWUP_TOPIC_ENABLED",
    "RETRIEVE_HEADING_ENTRIES_ENABLED", "WORD_SEARCH_FALLBACK_ENABLED",
}


def documented_preset(name: str, column: str) -> dict[str, str]:
    """One column of the table in docs/deploy.md#settings-preset that lists the preset `name`, by key."""
    section = (REPO / "docs/deploy.md").read_text(encoding="utf-8").partition('<a id="settings-preset"></a>')[2]
    for table in re.findall(r"(?:^\|.*\n)+", section.partition("\n<a id=")[0], re.MULTILINE):
        rows = [[cell.strip(" `") for cell in line.strip("|").split("|")] for line in table.splitlines()]
        if name in rows[0]:
            return {row[0]: row[rows[0].index(column)] for row in rows[2:]}
    raise AssertionError(f"no table lists {name}")


@pytest.mark.parametrize("name", presets.PRESETS)
def test_a_preset_holds_only_what_may_stand_in_one(name):
    """An operator takes a list without weighing each key. So it holds only what the agent alone reads and one
    line undoes, and nothing that the site alone knows or decides."""
    from rosetta.agent.answer import build_messages
    from rosetta.retrieve.query import SearchHit

    held = {**presets.chosen({presets.SELECT_KEY: name})}
    shipped = {}
    for key, value in held.items():
        entry = operator_keys.OPERATOR_KEYS_BY_NAME[key]
        # The other classes: an address, a Secret, a group, a model's name; a guard; a whole subsystem.
        assert entry.lifecycle in ("capacity", "rollout"), key
        assert entry.key_type in ("bool", "int", "float", "enum") and not entry.sensitive, key
        # The agent alone: no key of the ingest changes what is stored, so going back is one deploy.
        assert (tunables.BY_NAME[key].pods == ("agent",) if key in tunables.BY_NAME
                else (entry.helm_path or "").startswith("models.reasoning.")), key
        shipped[key] = getattr(tunables.BY_NAME.get(key), "unset_means", "") or tunables.shown(entry.default)  # type: ignore[arg-type]
        assert value != shipped[key], key
    assert not KEPT_OUT_OF_PRESETS & set(held)
    assert not [key for key in held if key.startswith(("QUERY_HEBREW_", "RERANK_"))]
    # Accepted alone on a window of 262144 without a word, also with each key back at its shipped value.
    alone = {**_MODEL, "LLM_MAX_MODEL_LEN": "262144", **held}
    for values in (alone, *({**alone, key: text} for key, text in shipped.items() if " " not in text)):
        idle = operator_keys.keys_without_effect(values) if name == presets.TOOLS else []  # no live tool is on here
        assert config_tool.check_config({**BASE, **values}) == ([], idle)
    checked = run_tool("model_config.py", env=alone)
    assert (checked.returncode, checked.stdout, checked.stderr) == (0, "", "")
    # What the model is told stays the release's own text.
    hit = SearchHit(chunk_id="a", score=1.0, cite="Sample, p. 1", heading="", text="IEA500I: a message.", doc_id="d",
                    title="Sample", page_label="1", chunk_type="message", message_ids=("IEA500I",))
    said = [build_messages("What does IEA500I mean?", [hit], settings=Settings(
        _env_file=None, **{key.lower(): value for key, value in values.items()})).messages for values in ({}, held)]
    assert said[0] == said[1]
    assert documented_preset(name, name) == presets.PRESETS[name]
    assert documented_preset(name, "as shipped") == shipped


@pytest.mark.parametrize(("site", "deadline", "stage"), [
    ({}, 299, 66),                                                        # the shipped route, no long-answer check
    ({"ROUTE_TIMEOUT_S": "900"}, 299, 66),
    ({"ROUTE_TIMEOUT_S": "302", "LONG_ANSWER_CHECK_PASSED": "true"}, 301, 68),
    ({"ROUTE_TIMEOUT_S": "900", "LONG_ANSWER_CHECK_PASSED": "true"}, 540, 300),
    ({"ROUTE_TIMEOUT_S": "900", "TOOL_RESEARCH_SPLUNK_PACED_CHECK": "yes"}, 540, 300),
    # What the operator wrote stands, and the other value follows it.
    ({"ROUTE_TIMEOUT_S": "900", "LONG_ANSWER_CHECK_PASSED": "true", "TOOL_RESEARCH_DEADLINE_S": "400"}, 400, 167),
    ({"ROUTE_TIMEOUT_S": "900", "LONG_ANSWER_CHECK_PASSED": "true", "REQUEST_DEADLINE_S": "700"}, 700, 300),
    ({"ROUTE_TIMEOUT_S": "900", "LONG_ANSWER_CHECK_PASSED": "true", "TOOL_RESEARCH_ANSWER_RESERVE_S": "298.5"}, 540, 240),
    ({"TOOL_RESEARCH_STAGE_BUDGET_S": "30"}, 299, 30),
])
def test_the_live_tools_preset_fits_its_times_to_the_site_and_the_agent_starts(site, deadline, stage):
    """Kills: a time that only a site with a long route and the check can hold, and one that takes the answer's reserve."""
    chosen = {presets.SELECT_KEY: "deep-tools", "TOOL_RESEARCH_ENABLED": "true", **site}
    filled = {**presets.chosen(chosen), **chosen}
    assert (filled["TOOL_RESEARCH_DEADLINE_S"], filled["TOOL_RESEARCH_STAGE_BUDGET_S"]) == (str(deadline), str(stage))
    # A stage that a stage started inherits them all, and gets the same again.
    assert {**presets.chosen(filled), **filled} == filled
    model_config.require(filled, model_config.rule(model_config._research_starts), *model_config.REQUEST_CHECKS)
    Settings(_env_file=None, **{name.lower(): value for name, value in filled.items() if name in NAMES},
             tool_research_enabled=True, request_deadline_s=float(site.get("REQUEST_DEADLINE_S", "270")),
             tool_research_splunk_paced_check=tunables.long_answers_allowed(filled))


def test_the_live_tools_preset_names_itself_where_its_time_and_the_operators_do_not_fit():
    values = {presets.SELECT_KEY: "recommended+deep-tools", "TOOL_RESEARCH_ENABLED": "true", "ROUTE_TIMEOUT_S": "900",
              "LONG_ANSWER_CHECK_PASSED": "true", "TOOL_RESEARCH_STAGE_BUDGET_S": "400"}
    with pytest.raises(ValueError, match=r"needs TOOL_RESEARCH_DEADLINE_S above 632: .*\. SETTINGS_PRESET=recommended\+deep-tools sets "
                                         r"TOOL_RESEARCH_DEADLINE_S=540; a value that you write yourself wins$"):
        model_config.require({**presets.chosen(values), **values}, model_config.rule(model_config._research_starts))


def test_the_numbers_a_preset_repeats_are_the_registrys():
    """presets.py reads no registry, so it holds the shipped times itself."""
    assert {name: operator_keys.OPERATOR_KEYS_BY_NAME[name].default for name in presets.SHIPPED_S} == presets.SHIPPED_S
    assert presets.WITHOUT_THE_CHECK_S == model_config.OPERATION_DEADLINE_INTERIM_S
    assert presets.CHECK_KEYS == (tunables.LONG_ANSWER_KEY, tunables.LONG_ANSWER_FIRST_NAME)


def _stage(tmp_path: Path, script: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    """One stage script in a hermetic copy of the operator scripts, dry run, tools stubbed."""
    if not (tmp_path / "scripts").exists():
        make_bin_tree(tmp_path, sorted(path.name for path in AIRGAP.glob("*.sh")))
        (tmp_path / "empty.env").write_text("", encoding="utf-8")
        shutil.copy(REPO / "charts/qdrant-openshift.values.yaml", tmp_path / "charts")
    return subprocess.run(["sh", str(tmp_path / "scripts/airgap" / script), *args], cwd=tmp_path, check=False,
                          env={"PATH": system_path(tmp_path / "bin"), "AIRGAP_ENV": str(tmp_path / "empty.env"),
                               "AIRGAP_DRYRUN": "1", **env},
                          capture_output=True, text=True)


def _config_show(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return _stage(tmp_path, "config.sh", "show", **env)


def _not_carried(entry: tunables.Tunable) -> str:
    return (f"FAIL: {entry.name} is a site tunable, which the task command line does not carry: "
            "set it in the operator file (airgap.env) or the environment\n")


def test_every_key_the_task_bridge_drops_is_refused_by_its_own_message():
    messages = {entry.name: _not_carried(entry) for entry in tunables.TUNABLES} | {
        name: f"FAIL: {name} is not carried by the task command line: set it in the operator file (airgap.env) or the environment\n"
        for name in tunables.FILE_ONLY_KEYS}
    for name, message in messages.items():
        with pytest.raises(ValueError) as caught:
            tunables.refuse_task_variables(f"NAMESPACE {name}")
        assert message == f"FAIL: {caught.value}\n"


def test_a_tunable_named_on_the_task_command_line_is_refused_not_dropped(tmp_path):
    """The runner wrapper passes the names of the KEY=value arguments it saw. Every stage
    refuses a tunable among them in the first check it makes (the one that refuses retired
    keys), and airgap:config before it prints anything. Slow: each stage is a script of its own
    and has to run."""
    plain = _config_show(tmp_path)
    assert plain.returncode == 0 and plain.stderr == ""
    # Names the Task bridge carries pass, and text that is no key name is never printed back.
    carried = _config_show(tmp_path, **{tunables.TASK_VARIABLES_ENV: f"NAMESPACE PY OUT {SUPPLIED} * $(id)"})
    assert (carried.returncode, carried.stdout, carried.stderr) == (0, plain.stdout, "")
    entry = tunables.BY_NAME["HTTP_CONNECT_RETRIES"]
    for command in ("show", "check"):
        done = _stage(tmp_path, "config.sh", command, **{tunables.TASK_VARIABLES_ENV: f"NAMESPACE {entry.name}"})
        assert (done.returncode, done.stdout, done.stderr) == (1, "", _not_carried(entry)), command
    # Every stage, the ones that read no tunable included: none runs without the key. A stage is a script
    # that sources common.sh, so one that loses the check is still run here.
    stages = sorted(path.name for path in AIRGAP.glob("*.sh")
                    if re.search(r'^\. .*/common\.sh"$', path.read_text(encoding="utf-8"), re.MULTILINE))
    stages.remove("config.sh")  # asked above
    stages.remove("auto_deploy.sh")  # it stops at its missing mark before any setting is read
    assert {"validate.sh", "deploy.sh", "ingest.sh", "generations.sh", "pipeline.sh", "smoke.sh", "pack.sh",
            "load.sh"} <= set(stages)
    for stage in stages:
        # generations.sh reads its command first; the others take none.
        args = ("list",) if stage == "generations.sh" else ()
        done = _stage(tmp_path, stage, *args, **{tunables.TASK_VARIABLES_ENV: f"NAMESPACE {entry.name}"})
        # The proof ends every refusal with its own fixed line naming where it stopped.
        closing = {"prove.sh": "NOT PROVED: stopped at the inputs (before any check)\n",
                   "drift.sh": "NOT COMPARED: stopped at the inputs\n",
                   "long_answer_check.sh": "LONG ANSWER CHECK NOT DONE: stopped at the inputs. This says nothing about "
                                           "long answers.\n"}.get(stage, "")
        code = 2 if stage in ("drift.sh", "long_answer_check.sh") else 1
        assert (done.returncode, done.stdout, done.stderr) == (code, "", _not_carried(entry) + closing), stage
    # The same key from the environment is honoured.
    text = tunables.shown(sample(entry))
    assert f"  {entry.name} = {text}  [set (env)]\n" in _config_show(tmp_path, **{entry.name: text}).stdout


def test_the_runner_wrapper_refuses_a_tunable_given_as_a_task_variable(tmp_path):
    """Through scripts/tools/run-task.sh and the pinned runner, as an operator types it:
    KEY=value for a tunable stops the stage with the fixed message, which shows no value,
    where Task alone would run without the key. The operator file and the environment
    carry it, and a key the bridge carries still crosses."""
    env_file, names = tmp_path / "task.env", tmp_path / "names"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in BASE.items() if key != "PATH"), encoding="utf-8")
    write_stub(tmp_path / "python3", (f"#!/bin/sh\nprintf %s \"${tunables.TASK_VARIABLES_ENV}\" > '{names}'\n"
                                      f"exec '{shutil.which('python3')}' \"$@\"\n"))

    def show(*variables: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["sh", "scripts/tools/run-task.sh", "airgap:config", f"AIRGAP_ENV={env_file}",
                               *variables, "--", "show"], cwd=REPO, capture_output=True, text=True, check=False,
                              env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", **env})

    # Every name at once: the wrapper keeps none back, and the stage refuses the first.
    done = show("NAMESPACE=cli-task-ns", *(f"{entry.name}={SUPPLIED}" for entry in tunables.TUNABLES))
    said = done.stdout + done.stderr
    assert names.read_text(encoding="utf-8").split() == [
        "AIRGAP_ENV", "NAMESPACE", *(entry.name for entry in tunables.TUNABLES)]
    assert done.returncode != 0
    assert _not_carried(tunables.TUNABLES[0]) in said
    assert SUPPLIED not in said and "NAMESPACE = " not in said
    entry = tunables.BY_NAME["HTTP_CONNECT_RETRIES"]
    text = tunables.shown(sample(entry))
    # The next ordinary invocation runs; a name left in the environment by an outer call is not trusted.
    crossed = show("NAMESPACE=cli-task-ns", **{entry.name: text, tunables.TASK_VARIABLES_ENV: entry.name})
    assert crossed.returncode == 0, crossed.stdout + crossed.stderr
    assert "  NAMESPACE = cli-task-ns  [set (env)]\n" in crossed.stdout
    assert f"  {entry.name} = {text}  [set (env)]\n" in crossed.stdout
    env_file.write_text(env_file.read_text(encoding="utf-8") + f"{entry.name}={text}\n", encoding="utf-8")
    assert f"  {entry.name} = {text}  [set (file)]\n" in show().stdout


def test_write_regenerates_what_an_entry_owns_and_check_fails_on_drift(tmp_path):
    copy_repo_files(tmp_path, *CHECKED_FILES)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    assert operator_keys.check_sync(tmp_path) == []
    operator_keys.write_generated(tmp_path)
    assert {path: path.read_bytes() for path in before} == before, "the committed regions are not what --write gives"
    example = tmp_path / "airgap.env.example"
    schema = tmp_path / "charts/rosetta/values.schema.json"
    entry = next(item for item in tunables.TUNABLES if is_number(item))
    example.write_text(example.read_text(encoding="utf-8").replace(
        f"# {entry.name}=", f"# {entry.name}=9", 1), encoding="utf-8")
    schema.write_text(schema.read_text(encoding="utf-8").replace(
        f'"{entry.name}": {{"type"', f'"{entry.name}": {{"description": "edited", "type"', 1), encoding="utf-8")
    findings = operator_keys.check_sync(tmp_path)
    assert len(findings) == 2 and all("run operator_keys.py --write" in finding for finding in findings), findings
    # A new entry needs two generators; each drift line names both, in the order to run them.
    assert all(finding.endswith(" (run operator_keys.py --write, then scripts/extension_surface.py --write)")
               for finding in findings), findings
    operator_keys.write_generated(tmp_path)
    assert {path: path.read_bytes() for path in before} == before
    # What --write does not regenerate is the key fixture: its drift line names its own generator.
    fixture = tmp_path / "tests/fixtures/extension-surface.json"
    surface = json.loads(fixture.read_text(encoding="utf-8"))
    surface["current"]["airgap_env_keys"].remove(entry.name)
    fixture.write_text(json.dumps(surface), encoding="utf-8")
    operator_keys.write_generated(tmp_path)
    findings = operator_keys.check_sync(tmp_path)
    assert len(findings) == 1 and entry.name in findings[0], findings
    assert findings[0].endswith(" (run scripts/extension_surface.py --write)"), findings


def test_the_zos_read_timeout_never_goes_below_the_bridges_copy():
    """The bridge keeps its own copy of the agent's call timeout and holds its spool stream
    time below it, so the operator range starts at that copy: the key may only raise it."""
    from rosetta.mcp import bridge

    entry = tunables.BY_NAME["ZOWE_MCP_TIMEOUT_S"]
    assert entry.minimum == entry.default == bridge.AGENT_CALL_TIMEOUT_DEFAULT_S


# Every Settings field has one stated place: an operator key written by hand, a tunable,
# or a row here with a class and a reason. A new Setting is one name added to a row (or a
# new row); a Setting that gets a key or an entry loses its name here.
#   wiring      set by the chart or a Secret reference, never typed by an operator as a value
#   not viable  a key would change stored data, hold unbounded text or switch a guard off
#               (one exception, tunables.py: STATE_OF_PLAY_ZOS_STRIP_ENABLED)
#   pending     viable and not keyed yet; the row says its class
UNKEYED: dict[tuple[str, str], tuple[str, ...]] = {
    ("wiring", "set by the chart from the deployment's structure or from another key"): (
        "qdrant_url", "feedback_url", "feedback_store_path",
        "ingest_parse_tmp_dir", "bm25_cache_dir", "zowe_mcp_enabled", "zowe_mcp_base_url",
        "zowe_mcp_dry_run", "zowe_mcp_security_product_decides", "zowe_mcp_spool_dds", "zowe_mcp_program_reader", "zowe_mcp_java_reader", "zowe_mcp_program_map", "zowe_mcp_program_c", "context_cache_path", "tool_research_splunk_url",
        "tool_research_listed_libraries", "tool_research_listed_datasets", "tool_research_site_map",
        "tool_research_gitlab_url", "site_tools_url", "zos_systems", "manual_access", "department_keys_path", "llm_model_id", "llm_models",
        "llm_levels", "llm_menu", "goals_url", "goals_store_path", "goals_search_url", "goals_keep_reads", "goals_model",
    ),
    ("wiring", "a secret: the chart wires a Secret reference, never a value"): (
        "qdrant_api_key", "feedback_api_key", "feedback_service_token", "zowe_mcp_auth_token",
        "zowe_mcp_pipe_secret", "tool_research_entry_secret", "group_statement_key", "previous_group_statement_key",
        "embed_api_key", "llm_api_key", "rerank_api_key",
        "context_llm_api_key", "goals_token",
    ),
    ("not viable", "stored content or the identity of what is stored; changing it needs a re-embed"): (
        "qdrant_collection", "bm25_model", "bm25_weights_revision", "context_max_chars",
    ),
    ("not viable", "holds a line end the operator file cannot carry; DENSE_QUERY_INSTRUCTION sets its sentence"): (
        "dense_query_prefix",
    ),
    ("not viable", "a guard: hash mode never runs in production"): (
        "allow_hash_mode",
    ),
    ("pending", "operational; gets an entry in a later slice"): (
        "answer_timeout_s", "query_max_chars", "llm_token_safety_margin",
        "llm_tokenize_timeout_s", "chat_image_types", "chat_image_read_max_tokens",
        "chat_image_read_max_chars", "chat_image_read_timeout_s", "feedback_queue_size",
        "feedback_timeout_s", "feedback_drain_timeout_s", "feedback_purge_first_delay_s",
        "feedback_purge_interval_s", "ingest_max_pdf_bytes", "ingest_max_doc_pages",
        "ingest_max_doc_chunks", "http_max_connections", "http_max_keepalive_connections",
        "health_qdrant_timeout_s", "health_rerank_timeout_s",
        "health_rerank_ttl_s", "representation_cache_ttl_s", "log_level",
        "otel_export_queue_size", "otel_export_timeout_ms", "batch_size",
        "ingest_copy_request_bytes", "evidence_max_bytes",
        "evidence_timeout_s",
        "context_llm_timeout_s",
    ),
    ("pending", "measured; gets an entry in a later slice"): (
        "prompt_max_context_chars", "prompt_max_context_chars_complex", "prompt_max_chunk_chars",
        "prompt_max_chunk_chars_complex", "splunk_context_max_chars",
        "llm_max_chunk_tokens_narrative",
    ),
}


def test_every_settings_field_is_an_operator_key_a_tunable_or_listed_with_a_class_and_a_reason():
    hand_written = [key for key in operator_keys.OPERATOR_KEYS if "tunable" not in key.surfaces]
    env_names = {key.name for key in hand_written} | {name for key in hand_written for name in key.chart_env}
    fields = set(Settings.model_fields)
    keyed = {field for field in fields if field.upper() in env_names}
    declared = {entry.setting for entry in tunables.TUNABLES}
    limited = {name.lower() for entry in limits.LIMITS for name in entry.env.values()} & fields
    listed = [field for row in UNKEYED.values() for field in row]
    assert all(klass in ("wiring", "not viable", "pending") and reason.strip() for klass, reason in UNKEYED)
    assert len(listed) == len(set(listed)), "a Settings field is listed twice"
    assert declared <= fields, "a tunable names no Settings field"
    assert set(listed) <= fields, sorted(set(listed) - fields)
    # Exactly one place each: nothing unclassified, nothing in two places.
    assert not keyed & declared, sorted(keyed & declared)
    assert not keyed & set(listed), sorted(keyed & set(listed))
    assert not declared & set(listed), sorted(declared & set(listed))
    assert not limited & (keyed | declared | set(listed)), sorted(limited & (keyed | declared | set(listed)))
    assert fields == keyed | declared | limited | set(listed), sorted(fields - keyed - declared - limited - set(listed))


# Keys under a switch, by their name, section or description, that no line has to name while the switch is off,
# and why. A new key that has neither a condition for its switch (acts_with) nor a place here fails below.
NEEDS_NO_LINE = {
    **dict.fromkeys(("CONTEXT_LLM_BASE_URL", "RERANK_BASE_URL"),
                    "validate and deploy fill it in from GATEWAY_BASE_URL, so the operator may not have set it"),
    "CONTEXT_LLM_MODEL": "part of what the index is built with, on or off: a change asks for a re-embed",
    "LONG_ANSWER_CHECK_PASSED": "lifts a refusal",
    "TOOL_RESEARCH_SPLUNK_PACED_CHECK": "the same key by its first name",
    **dict.fromkeys(("RETRIEVE_NAME_PHRASE_ENABLED", "NAME_SWEEP_ENABLED"),
                    "need what an ingest run left in the index, which no setting shows"),
    **dict.fromkeys(("TOOL_RESEARCH_GUIDANCE_ENABLED", "TOOL_RESEARCH_MAX_ZOS_CALLS"),
                    "act with that other switch on or off"),
    **dict.fromkeys(("AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES", "ANSWER_NEAR_TOKENS", "FEEDBACK_ENABLED",
                     "FEEDBACK_LIVE_AND_FAILED_ENABLED", "FEEDBACK_REPLAY_ENABLED", "GITLAB_GATEWAY_ENABLED", "LLM_MODES",
                     "LLM_TOOLS", "OPENWEBUI_RATINGS_ENABLED", "OPENWEBUI_REFERENCES_ENABLED", "SERVICEMONITOR_ENABLED", "SITE_MAP_FILE",
                     "SPLUNK_GATEWAY_ENABLED", "TOOL_RESEARCH_PLAN_EFFORT"), "refused, not idle"),
}


def test_every_key_under_a_switch_has_the_condition_it_acts_with_or_a_reason_for_none():
    keys = operator_keys.OPERATOR_KEYS_BY_NAME
    asks = {name: {entry.needs for entry in tunables.TUNABLES if entry.name == name} - {""} for name in keys}
    switches = {name for name, key in keys.items() if key.key_type == "bool"}
    for name, key in keys.items():
        for form in operator_keys.acts_with(key).replace("|", " ").split():
            needed, _, words, above = operator_keys.FORM.fullmatch(form).groups()
            asks[name] |= {needed, *(part for part in (above or "").split("+") if part and not part.isdigit())}
            assert asks[name] <= {*keys}, name
            may_be = {"true", *keys[needed].allowed_values, *re.findall(r"\w+", keys[needed].description)}
            assert {*(words or "true").split("/")} <= may_be, f"{name}: {form}"
            switches |= set() if above else {needed}  # a list or a word that some key waits for
    unexplained = set()
    for name, key in keys.items():
        over = {switch for switch in switches if re.match(re.sub("S?(_MODE)?_ENABLED$", "", switch) + "S?_", name)}
        over |= switches & {*re.findall(r"\w+", f"{operator_keys.SECTION_ACTS_WITH.get(key.section)} {key.description}")}
        if over - asks[name] - {name}:
            unexplained.add(name)
    new = sorted(unexplained - {*NEEDS_NO_LINE})
    assert not new, f"say in acts_with what they wait for, or in NEEDS_NO_LINE why no line has to name them: {new}"
    assert {*NEEDS_NO_LINE} == unexplained


def test_each_tool_makes_the_keys_of_its_source_act():
    """Kills: a new tool of a source, and the keys of that source said to have no effect beside it."""
    counts = {"zos": "TOOL_RESEARCH_MAX_ZOS_CALLS", "splunk": "TOOL_RESEARCH_MAX_SPLUNK_CALLS",
              "gitlab": "TOOL_RESEARCH_MAX_GITLAB_CALLS", "manuals": "TOOL_RESEARCH_MAX_SEARCHES"}
    for tool, source in model_config.TOOL_RESEARCH_TOOL_SOURCES.items():
        listed = "splunk_search,splunk_explore" if tool == "splunk_explore" else tool  # refused alone
        values = {"TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": listed, "INVESTIGATION_READS": "5",
                  **dict.fromkeys(counts.values(), "1")}
        idle = {line.split()[0] for line in operator_keys.keys_without_effect(values)}
        live = {"INVESTIGATION_READS"} if source == "manuals" else set()
        assert idle == {*counts.values()} - {counts[source]} | live, tool


def test_a_preset_for_live_tools_is_silent_on_the_sources_a_site_lacks_and_says_once_that_none_is_on():
    """Kills: a notice for each limit that the operator never wrote, and silence where the whole list does nothing."""
    values = {presets.SELECT_KEY: "deep-tools", "TOOL_RESEARCH_ENABLED": "true", "TOOL_RESEARCH_TOOLS": "manuals_search"}
    filled = {**presets.chosen(values), **values}
    assert operator_keys.keys_without_effect(filled) == []
    own = operator_keys.keys_without_effect({**filled, "TOOL_RESEARCH_MAX_ZOS_CALLS": "7"})
    assert [line.split()[0] for line in own] == ["TOOL_RESEARCH_MAX_ZOS_CALLS"]
    assert operator_keys.keys_without_effect({**filled, "TOOL_RESEARCH_ENABLED": "false", "TOOL_RESEARCH_TOOLS": ""}) == [
        "SETTINGS_PRESET deep-tools has no effect on the service: TOOL_RESEARCH_ENABLED is off"]
    assert operator_keys.keys_without_effect({**filled, "TOOL_RESEARCH_ENABLED": "maybe"}) == []  # its owner refuses it
