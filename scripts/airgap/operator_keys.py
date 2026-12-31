#!/usr/bin/env python3
"""What is generated from the table of operator keys (key_table.py), and the check that it all agrees.

Strictly stdlib-only (`python3 -I`-safe): runs on the air-gap bastion without
third-party packages or `rosetta` imports.

Generates/checks:
- `OPERATOR_ENV_KEYS` in `scripts/airgap/common.sh`
- `TASK_OP_KEYS` and `TASK_<KEY>` bridge lines in `taskfiles/airgap.yml`
- key coverage and section headers in `airgap.env.example`
- key coverage in `tests/fixtures/extension-surface.json`

The table is the one registry of operator keys; scripts/airgap/tunables.py is where a
new tunable is declared, and each declaration becomes an entry of that one registry
(OPERATOR_KEYS). `--write` rewrites what a tunable entry generates: the key list in
common.sh, the airgap.env.example block and the chart schema subtree; and the names of the
tools of tool research wherever a file outside Python holds them. The Task bridge
does not carry tunables, so `--write` never touches taskfiles/.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import textwrap
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from scripts.airgap import key_table as _key_table
    from scripts.airgap import limits_file as _limits_file
    from scripts.airgap import model_config as _model_config
    from scripts.airgap import presets as _presets
    from scripts.airgap import tunables as _tunables
    from scripts.airgap.env_file import ci_only_example_keys
    from scripts.airgap.model_config import RETIRED_KEYS
except ModuleNotFoundError:
    # Run as a file (`python3 -I`): search sibling after stdlib.
    sys.path.append(str(Path(__file__).resolve().parent))
    import key_table as _key_table  # type: ignore[no-redef]
    import limits_file as _limits_file  # type: ignore[no-redef]
    import model_config as _model_config  # type: ignore[no-redef]
    import presets as _presets  # type: ignore[no-redef]
    import tunables as _tunables  # type: ignore[no-redef]
    from env_file import ci_only_example_keys  # type: ignore[no-redef]
    from model_config import RETIRED_KEYS  # type: ignore[no-redef]

# The table under the names that its readers know.
OperatorKey = _key_table.OperatorKey
OPERATOR_KEYS, OPERATOR_KEYS_BY_NAME = _key_table.OPERATOR_KEYS, _key_table.OPERATOR_KEYS_BY_NAME
SECTIONS, SECTION_ACTS_WITH = _key_table.SECTIONS, _key_table.SECTION_ACTS_WITH
KEY_TYPES, VALID_SURFACES = _key_table.KEY_TYPES, _key_table.VALID_SURFACES
LIFECYCLES, ENDING_LIFECYCLES, DERIVED_KEYS = _key_table.LIFECYCLES, _key_table.ENDING_LIFECYCLES, _key_table.DERIVED_KEYS

# The preflight bounds tables (model_config) that must carry the registry range.
PREFLIGHT_BOUNDS_TABLES = (
    "REASONING_INTEGER_FIELDS", "REQUEST_INTEGER_FIELDS", "INGEST_INTEGER_FIELDS",
    "INGEST_SECONDS_FIELDS", "EMBEDDING_INTEGER_FIELDS", "SITE_EVAL_INTEGER_FIELDS",
    "SITE_EVAL_SECONDS_FIELDS",
)

_REVIEW_BY = re.compile(r"20[0-9]{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])")
FORM = re.compile(r"([A-Z0-9_]+)(?:([=!])([a-z0-9_/]+)|>([A-Z0-9_+]+))?")


def acts_with(entry: OperatorKey) -> str:
    return SECTION_ACTS_WITH.get(entry.section, "") if entry.acts_with is None else entry.acts_with


def _held(name: str, values: Mapping[str, str]) -> bool | int | str:
    """The operator's value of a key, else its default; ValueError for one that its owner refuses."""
    entry, raw = OPERATOR_KEYS_BY_NAME[name], values.get(name, "")
    if entry.key_type == "bool":
        return _tunables.parse_strict_bool(name, raw, bool(entry.default))
    if entry.key_type == "int":
        return int(raw or entry.default or 0)
    if raw and entry.allowed_values and raw not in entry.allowed_values:
        raise ValueError(name)
    return raw or str(entry.default or "")


def _fails(form: str, values: Mapping[str, str]) -> str:
    """Why one form of an `acts_with` does not hold; empty when it does."""
    name, sign, words, above = FORM.fullmatch(form).groups()  # type: ignore[union-attr]
    held = _held(name, values)
    if above:
        parts = {part: int(part) if part.isdigit() else int(_held(part, values)) for part in above.split("+")}
        shown = " + ".join(part if part.isdigit() else f"{part} ({size})" for part, size in parts.items())
        return "" if int(held) > sum(parts.values()) else f"{name} ({held}) is not above {shown}"
    found = words and not {*words.split("/")}.isdisjoint(re.split(r"[\s,]+", str(held).lower()))
    if found == (sign == "=") if words else held:
        return ""
    if isinstance(held, bool):
        return f"{name} is {'on' if held else 'off'}"
    if not held:
        return f"{name} is not set"
    if found or OPERATOR_KEYS_BY_NAME[name].allowed_values:
        return f"{name} is {held}"
    return f"{name} does not name " + re.sub("/(?=.*/)", ", ", words).replace("/", " or ")


def _idle(entry: OperatorKey, values: Mapping[str, str]) -> str:
    """Why a key changes nothing as the others stand; empty when it acts."""
    for term in acts_with(entry).split():
        reasons = [_fails(form, values) for form in term.split("|")]
        if all(reasons):
            return " and ".join(reasons)
    return ""


def keys_without_effect(values: Mapping[str, str]) -> list[str]:
    """One line for each key that is set and changes nothing in the service as the others stand
    (docs/deploy.md#no-effect). A switch that is on by its default counts too where another key's
    value stops it, not where the part it serves is off. Off, or 0, is no setting to speak of. A model's key is judged for each model, any other key for
    all of them together. Nothing is said of a value that its owner refuses. The live tools' preset names limits for
    sources that a site may lack: of what it set itself one line is said, and only when nothing of it acts."""
    models = [("", values), *((f"models.{name}: ", own) for name, own in _model_config.other_model_values(values))]
    lines: list[str] = []
    of_preset: list[str] = []
    chosen = values.get(_presets.SELECT_KEY, "") in _presets.CHOICES and _presets.TOOLS in values[_presets.SELECT_KEY]
    for entry in OPERATOR_KEYS:
        if chosen and entry.name in _presets.PRESETS[_presets.TOOLS] and _presets.origin(entry.name, values):
            with contextlib.suppress(ValueError):
                of_preset.append(_idle(entry, values))
            continue
        for group in [[model] for model in models] if entry.model_field else [models]:
            where, own = group[0]
            try:
                held = _held(entry.name, own)
                is_set = held and own.get(entry.name) or held is True and ">" in acts_with(entry)
                reasons = [_idle(entry, judged) for _, judged in group] if is_set else [""]
            except ValueError:
                continue
            if all(reasons):
                lines.append(f"{where}{entry.name} has no effect on the service: {reasons[0]}")
    if of_preset and all(of_preset):
        lines.append(f"{_presets.SELECT_KEY} {_presets.TOOLS} has no effect on the service: {of_preset[0]}")
    return lines


def lifecycle_findings(entries: tuple[OperatorKey, ...]) -> list[str]:
    """The birth rule, per entry: a lifecycle class, and for a rollout or compat key the evidence
    that ends it and a review date. Each finding names the entry, its file and every field it lacks."""
    findings: list[str] = []
    for entry in entries:
        where = "scripts/airgap/tunables.py" if "tunable" in entry.surfaces else "scripts/airgap/key_table.py"
        missing: list[str] = []
        if entry.lifecycle not in LIFECYCLES:
            missing.append(f"lifecycle (one of {', '.join(LIFECYCLES)})" if not entry.lifecycle
                           else f"lifecycle ({entry.lifecycle!r} is not one of {', '.join(LIFECYCLES)})")
        if entry.lifecycle in ENDING_LIFECYCLES:
            if not entry.exit_evidence.strip():
                missing.append("exit_evidence (the evidence that ends the key)")
            if _REVIEW_BY.fullmatch(entry.review_by) is None:
                missing.append("review_by (YYYY-MM-DD: the first release cut from that date reviews it)")
        elif entry.exit_evidence or entry.review_by:
            findings.append(f"{where}: {entry.name} carries exit_evidence or review_by but is not a "
                            f"{' or '.join(ENDING_LIFECYCLES)} key (remove them)")
        if entry.lifecycle == "derived" and entry.name not in DERIVED_KEYS:
            findings.append(f"{where}: {entry.name} is derived, and no key is born derived: derive the value"
                            " from its source key instead of adding a key")
        if missing:
            findings.append(f"{where}: {entry.name} lacks " + "; ".join(missing))
    return findings


SITE_SETS_BEGIN = "# >>> keys every site sets: generated by scripts/airgap/operator_keys.py --write, do not edit"
SITE_SETS_END = "# <<< keys every site sets"


def site_sets_keys() -> tuple[OperatorKey, ...]:
    return tuple(entry for entry in OPERATOR_KEYS if entry.site_sets)


def site_sets_block() -> str:
    """The short list at the top of airgap.env.example. Names only, never `KEY=`: each key's own
    line stays in its section, so the file still holds one line per key."""
    entries = site_sets_keys()
    width = max(len(entry.name) for entry in entries)
    lines = [SITE_SETS_BEGIN,
             f"# The {len(entries)} keys every site sets or checks (each one's line is in its section below);",
             "# every other key, the site tunables at the end included, may stay unset. The registry's",
             "# site_sets flag decides this list; `airgap:config show` prints it first."]
    lines += [f"#   {entry.name.ljust(width)}  {entry.section.split(' (')[0]}" for entry in entries]
    lines.append(SITE_SETS_END)
    return "\n".join(lines)


# --- models.yaml: the schema, the example and the documentation table, from `model_field`.
MODELS_SCHEMA = "scripts/airgap/models.schema.json"
MODELS_EXAMPLE = "models.yaml.example"
MODELS_DOC = "docs/deploy.md"
MODELS_DOC_BEGIN = "<!-- models.yaml fields: generated by operator_keys.py --write, do not edit -->"
MODELS_DOC_END = "<!-- end of the models.yaml fields -->"
# A guard against a pasted file, no limit of the design: each model costs the agent one client, one
# token counter and its Settings, and the user one more entry to choose from.
MAX_MODELS = 5
_MODEL_REQUIRED = ("LLM_MODEL_REASONING", "LLM_MAX_MODEL_LEN")
# Placeholder ids and names, one per window size; no quality value is suggested.
_EXAMPLE_MODELS = (("large", "Large window", 1048576), ("small", "Small window", 262144))


def model_entries() -> tuple[OperatorKey, ...]:
    """The keys models.yaml can set, in the order of its fields: the required two first."""
    entries = [entry for entry in OPERATOR_KEYS if entry.model_field]
    groups = list(dict.fromkeys(entry.model_field.split(".")[0] for entry in entries))
    return tuple(sorted(entries, key=lambda entry: groups.index(entry.model_field.split(".")[0])))


def model_keys() -> tuple[str, ...]:
    return tuple(entry.name for entry in model_entries())


def _model_default(entry: OperatorKey) -> str:
    tunable = _tunables.BY_NAME.get(entry.name)
    if tunable is not None and tunable.unset_means:
        return f"unset {tunable.unset_means}"
    if isinstance(entry.default, bool):
        return str(entry.default).lower()
    return "none" if entry.default in (None, "") else str(entry.default)


def _model_values(entry: OperatorKey) -> str:
    if entry.model_form == "list":
        return "list of " + ", ".join(entry.model_items)
    if entry.model_form == "mapping":
        return "mapping"
    if entry.allowed_values:
        return ", ".join(entry.allowed_values)
    if entry.key_type == "bool":
        return "true, false"
    return "text" if entry.min_value is None else f"{entry.min_value} to {entry.max_value}"


def _model_leaf(entry: OperatorKey) -> dict[str, object]:
    spec: dict[str, object] = {"x-key": entry.name, "description": entry.description}
    if entry.model_form == "list":
        # A list whose key is unset by default may be empty: that says "none", another thing.
        return {**spec, "type": "array", "minItems": 0 if entry.default is None else 1, "uniqueItems": True,
                "items": {"type": "string", "enum": list(entry.model_items)}}
    if entry.model_form == "mapping":
        return {**spec, "type": "object"}
    if entry.key_type == "bool":
        return {**spec, "type": "boolean"}
    if entry.key_type in ("int", "float"):
        return {**spec, "type": "integer" if entry.key_type == "int" else "number",
                "minimum": entry.min_value, "maximum": entry.max_value}
    if entry.allowed_values:
        return {**spec, "type": "string", "enum": list(entry.allowed_values)}
    return {**spec, "type": "string", "minLength": 1, "maxLength": 256}


def models_schema() -> str:
    """models.schema.json: what models_file.py enforces and an editor checks."""
    model: dict[str, object] = {
        "type": "object", "additionalProperties": False,
        "required": [entry.model_field for entry in model_entries() if entry.name in _MODEL_REQUIRED],
        "properties": {"label": {"type": "string", "minLength": 1, "maxLength": 60,
                                 "description": "The model's readable name; its id when left out."},
                       "description": {"type": "string", "minLength": 1, "maxLength": 200, "pattern": "^[^<>\\[\\]`*|\\\\]*$",
                                       "description": "One plain line about the model, shown by the deployment."},
                       "enabled": {"type": "boolean",
                                   "description": "false keeps the settings, checked, and serves nothing; default true."}},
    }
    for entry in model_entries():
        *groups, leaf = entry.model_field.split(".")
        place = model
        for group in groups:
            place = place["properties"].setdefault(  # type: ignore[attr-defined]
                group, {"type": "object", "additionalProperties": False, "properties": {}})
        place["properties"][leaf] = _model_leaf(entry)  # type: ignore[index]
    # `standard: medium` is short for the same effort on a simple and on a complex question.
    standard = model["properties"]["reasoning"]["properties"]["standard"]  # type: ignore[index]
    efforts = next(iter(standard["properties"].values()))["enum"]
    standard.update(type=["object", "string"], pattern=f"^({'|'.join(efforts)})$")
    rule = _level_rule()
    level = {"type": "object", "additionalProperties": False, "minProperties": 1, "properties": {
        "model": {"type": "string", "pattern": "^[a-z0-9][a-z0-9-]{0,31}$",
                  "description": "The id of a served model of this file; the first one when left out."},
        "effort": {"type": "string", "enum": list(rule.EFFORTS), "description": "Of the model's reasoning settings."},
        "plan_steps": {"type": "integer", "minimum": 1, "maximum": rule.PLAN_STEPS_MAX,
                       "description": "Planning calls of one question at most, within TOOL_RESEARCH_MAX_STEPS."}}}
    # Nothing after a level: as `levels` has it. Nothing after a model: at all three levels.
    offered = {"type": ["object", "null"], "additionalProperties": False,
               "properties": {name: level["properties"][name] for name in ("effort", "plan_steps")}}  # type: ignore[index]
    return json.dumps({
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$comment": "Generated by scripts/airgap/operator_keys.py --write, do not edit.",
        "type": "object", "additionalProperties": False, "required": ["models"],
        "properties": {"models": {
            "type": "object", "minProperties": 1, "maxProperties": MAX_MODELS,
            "propertyNames": {"pattern": "^[a-z0-9][a-z0-9-]{0,31}$"}, "additionalProperties": model},
            "levels": {"type": "object", "additionalProperties": False, "minProperties": 1,
                       "description": "What low, medium and high of the model picker mean.",
                       "properties": dict.fromkeys(rule.NAMES, level)},
            "menu": {"type": "object", "minProperties": 1, "maxProperties": MAX_MODELS,
                     "description": "The models a user chooses with /model, in this order, each with the levels of /effort.",
                     "propertyNames": {"pattern": "^[a-z0-9][a-z0-9-]{0,31}$"},
                     "additionalProperties": {"type": ["object", "null"], "additionalProperties": False,
                                              "required": ["medium"], "properties": dict.fromkeys(rule.NAMES, offered)}}},
    }, indent=1) + "\n"


def _level_rule() -> Any:
    try:
        from scripts.airgap import models_file
    except ModuleNotFoundError:
        import models_file  # type: ignore[no-redef]
    return models_file.level_rule


def models_example() -> str:
    """models.yaml.example: what a model must set, then every other field, commented out with its
    default. Uncommented as it stands, it is a valid file that changes nothing."""
    lines = [f"# yaml-language-server: $schema={MODELS_SCHEMA}",
             "# Generated by scripts/airgap/operator_keys.py --write, do not edit.",
             "# The served reasoning models and each one's settings (docs/deploy.md#models-file). Copy to",
             "# models.yaml beside airgap.env, fill in, and set LLM_MODELS_FILE=models.yaml there. The first",
             "# model is the default one; remove what you do not serve. A field left out keeps its default.",
             "# The site's addresses, Secrets and limits stay in airgap.env.", "models:"]
    for key, label, window in _EXAMPLE_MODELS:
        lines += [f"  {key}:", f"    label: {label}", "    # description:   # one plain line, shown by the deployment",
                  "    # enabled: true  # false keeps the settings and serves nothing"]
        shown: list[str] = []
        for entry in model_entries():
            *groups, leaf = entry.model_field.split(".")
            if entry.name in _MODEL_REQUIRED:
                value = "model-name-in-the-gateway" if entry.name == "LLM_MODEL_REASONING" else str(window)
                lines.append(f"    {leaf}: {value}  # {entry.name}")
                continue
            common = next((n for n, (a, b) in enumerate(zip(shown, groups)) if a != b), min(len(shown), len(groups)))  # noqa: B905
            lines += [f"    # {'  ' * depth}{groups[depth]}:" for depth in range(common, len(groups))]
            shown = groups
            default = "" if entry.default in (None, "") else _shown_default(entry)
            value = ("{}" if entry.model_form == "mapping"
                     else f"[{default.replace(',', ', ')}]" if default and entry.model_form == "list" else default)
            lines.append(f"    # {'  ' * len(groups)}{leaf}: {value}  # {entry.name}: {_model_values(entry)}")
    lines += ["# What low, medium and high of the model picker mean. A level can name one of the models above",
              "# (model: its id); without one the first answers. This is what they mean without the block:",
              "# levels:"]
    lines += [f"#   {level.name}: {{effort: {level.effort}" + (f", plan_steps: {level.plan_steps}" if level.plan_steps else "") + "}"
              for level in _level_rule().DEFAULTS.values()]
    lines += ["# Let users choose a model with /model, and low, medium or high with /effort (docs/deploy.md#model-menu).",
              "# A model alone has all three levels; a level alone is what it is above:",
              "# menu:", "#   large:", "#   small: {low: {plan_steps: 6}, medium: }"]
    return "\n".join(lines) + "\n"


def _shown_default(entry: OperatorKey) -> str:
    return str(entry.default).lower() if isinstance(entry.default, bool) else str(entry.default)


def models_doc() -> str:
    lines = [MODELS_DOC_BEGIN, "", "| Field | Sets | Values | Default |", "|---|---|---|---|",
             "| `label` | the model's readable name | text | its id |",
             "| `description` | one plain line about the model, shown by the deployment | text | none |",
             "| `enabled` | `false`: the settings are kept and checked, and the model is not served | true, false | true |"]
    lines += [f"| `{entry.model_field}` | `{entry.name}` | {_model_values(entry)} | "
              f"{'required' if entry.name in _MODEL_REQUIRED else _model_default(entry)} |" for entry in model_entries()]
    return "\n".join([*lines, "", MODELS_DOC_END])


def operator_env_keys() -> tuple[str, ...]:
    """Sorted canonical OPERATOR_ENV_KEYS list for `scripts/airgap/common.sh`."""
    return tuple(sorted(entry.name for entry in OPERATOR_KEYS if "shell_snapshot" in entry.surfaces))


def retired_key_names() -> tuple[str, ...]:
    """Sorted canonical retired key names (from `model_config.RETIRED_KEYS`)."""
    return tuple(sorted(key for key, _, _ in RETIRED_KEYS))


def task_bridge_keys() -> tuple[str, ...]:
    """Sorted canonical TASK_OP_KEYS list for `taskfiles/airgap.yml` (operator + retired keys)."""
    names = {entry.name for entry in OPERATOR_KEYS if "task_bridge" in entry.surfaces}
    names.update(retired_key_names())
    return tuple(sorted(names))


def example_keys() -> tuple[str, ...]:
    """Sorted operator keys documented in `airgap.env.example`."""
    return tuple(sorted(entry.name for entry in OPERATOR_KEYS if "example" in entry.surfaces))


def render_operator_env_keys() -> str:
    """Exact `OPERATOR_ENV_KEYS="..."` assignment for `scripts/airgap/common.sh`: one key a line, so that git
    merges two branches that each add a key."""
    return "\n".join(['OPERATOR_ENV_KEYS="', *operator_env_keys(), '"'])


def render_taskfile_bridge() -> str:
    """Exact `env: &operator_env` block for `taskfiles/airgap.yml` (mechanical Verifier diff)."""
    keys = task_bridge_keys()
    lines = [
        "    env: &operator_env",
        f'      TASK_OP_KEYS: "{" ".join(keys)}"',
    ]
    for key in keys:
        lines.append(f"      TASK_{key}: '{{{{.{key}}}}}'")
    return "\n".join(lines)


def check_sync(root: Path) -> list[str]:
    """Verify every declared surface matches this registry. Returns list of drift findings."""
    findings: list[str] = []

    # 1. common.sh OPERATOR_ENV_KEYS
    common_path = root / "scripts" / "airgap" / "common.sh"
    common_text = common_path.read_text(encoding="utf-8")
    m_common = re.search(r'^OPERATOR_ENV_KEYS="([^"]+)"', common_text, re.MULTILINE)
    if not m_common:
        findings.append("scripts/airgap/common.sh: missing OPERATOR_ENV_KEYS assignment")
    else:
        have = m_common.group(1).split()
        want = list(operator_env_keys())
        if have != want:
            missing = sorted(set(want) - set(have))
            extra = sorted(set(have) - set(want))
            if missing or extra:
                findings.append(f"scripts/airgap/common.sh: OPERATOR_ENV_KEYS mismatch (missing={missing}, extra={extra})")
            else:
                findings.append("scripts/airgap/common.sh: OPERATOR_ENV_KEYS is not in canonical sorted order")

    # 1b. common.sh _RETIRED_ENV_KEYS must equal model_config.RETIRED_KEYS: a drift would silently
    # stop file-only retired settings from being exported (and refused).
    m_retired = re.search(r'^_RETIRED_ENV_KEYS="([^"]+)"', common_text, re.MULTILINE)
    if not m_retired:
        findings.append("scripts/airgap/common.sh: missing _RETIRED_ENV_KEYS assignment")
    else:
        have_retired = m_retired.group(1).split()
        want_retired = list(retired_key_names())
        if sorted(have_retired) != want_retired:
            missing_retired = sorted(set(want_retired) - set(have_retired))
            extra_retired = sorted(set(have_retired) - set(want_retired))
            findings.append(
                "scripts/airgap/common.sh: _RETIRED_ENV_KEYS mismatch "
                f"(missing={missing_retired}, extra={extra_retired})"
            )

    # 2. taskfiles/airgap.yml bridge block
    taskfile_path = root / "taskfiles" / "airgap.yml"
    taskfile_text = taskfile_path.read_text(encoding="utf-8")
    expected_block = render_taskfile_bridge()
    if expected_block not in taskfile_text:
        findings.append(
            "taskfiles/airgap.yml: operator_env bridge block does not match `operator_keys.py --taskfile-bridge`"
        )

    # 3. airgap.env.example keys and section headers
    example_path = root / "airgap.env.example"
    example_text = example_path.read_text(encoding="utf-8")
    have_example = set(re.findall(r"(?m)^#?[ \t]*([A-Z][A-Z0-9_]*)=.*", example_text))
    want_example = set(example_keys()) | set(ci_only_example_keys(root))
    if have_example != want_example:
        missing = sorted(want_example - have_example)
        extra = sorted(have_example - want_example)
        findings.append(f"airgap.env.example: key mismatch (missing={missing}, extra={extra})")
    have_sections = set(re.findall(r"(?m)^# --- (.+?) ---$", example_text))
    for entry in OPERATOR_KEYS:
        if "example" in entry.surfaces and entry.section not in have_sections:
            findings.append(f"airgap.env.example: missing section header '# --- {entry.section} ---' for {entry.name}")

    # 4. tests/fixtures/extension-surface.json
    ext_path = root / "tests" / "fixtures" / "extension-surface.json"
    if ext_path.is_file():
        ext = json.loads(ext_path.read_text(encoding="utf-8"))
        have_ext = set(ext.get("current", {}).get("airgap_env_keys", []))
        if have_ext != want_example:
            missing = sorted(want_example - have_ext)
            extra = sorted(have_ext - want_example)
            findings.append(
                f"tests/fixtures/extension-surface.json: airgap_env_keys mismatch (missing={missing}, extra={extra})"
                " (run scripts/extension_surface.py --write)"
            )
        have_ret = set(ext.get("current", {}).get("retired_env_keys", []))
        want_ret = set(retired_key_names())
        if have_ret != want_ret:
            findings.append(
                f"tests/fixtures/extension-surface.json: retired_env_keys mismatch "
                f"(missing={sorted(want_ret - have_ret)}, extra={sorted(have_ret - want_ret)})"
            )

    # 5. Bounds: the chart schema and the preflight tables carry the
    # registry range of every bounded key, so a drifted minimum fails here.
    schema_path = root / "charts" / "rosetta" / "values.schema.json"
    if schema_path.is_file():
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        for entry in OPERATOR_KEYS:
            if entry.helm_path is None or (entry.min_value is None and entry.max_value is None):
                continue
            node: object = schema
            for part in entry.helm_path.split("."):
                node = node.get("properties", {}).get(part) if isinstance(node, dict) else None
            if not isinstance(node, dict):
                findings.append(f"values.schema.json: no schema for {entry.helm_path} ({entry.name})")
            elif (node.get("minimum"), node.get("maximum")) != (entry.min_value, entry.max_value):
                findings.append(
                    f"values.schema.json: {entry.helm_path} range {(node.get('minimum'), node.get('maximum'))}"
                    f" != registry {(entry.min_value, entry.max_value)} ({entry.name})"
                )
    for table in PREFLIGHT_BOUNDS_TABLES:
        for name, (field, minimum, maximum) in getattr(_model_config, table).items():
            key = OPERATOR_KEYS_BY_NAME.get(name)
            if key is None:
                findings.append(f"model_config.{table}: {name} is not a registry key")
            elif (minimum, maximum) != (key.min_value, key.max_value) or not (
                key.helm_path or ""
            ).endswith("." + field) and key.helm_path != field:
                findings.append(
                    f"model_config.{table}: {name} ({field}, {minimum}..{maximum}) != registry"
                    f" ({key.helm_path}, {key.min_value}..{key.max_value})"
                )

    # 6. Tunables: the example block and the chart schema subtree are generated.
    # Both generators, in the order to run them: the fixture is read from what --write gives.
    regenerate = " (run operator_keys.py --write, then scripts/extension_surface.py --write)"
    if _tunables.example_block() not in example_text:
        findings.append("airgap.env.example: the site tunables block differs from scripts/airgap/tunables.py"
                        + regenerate)
    if schema_path.is_file() and schema.get("properties", {}).get("tunables") != _tunables.schema():
        findings.append("values.schema.json: the tunables subtree differs from scripts/airgap/tunables.py"
                        + regenerate)

    # 7. The birth rule: every entry states why it exists, and a rollout or compat key what ends it.
    findings.extend(lifecycle_findings(OPERATOR_KEYS))

    # 8. Keys every site sets: the generated list, and a live (uncommented) example line is one of them.
    if site_sets_block() not in example_text:
        findings.append("airgap.env.example: the keys-every-site-sets block differs from the registry's"
                        " site_sets flags" + regenerate)
    site_sets = {entry.name for entry in site_sets_keys()}
    for name in sorted(set(re.findall(r"(?m)^([A-Z][A-Z0-9_]*)=", example_text)) - site_sets):
        findings.append(f"airgap.env.example: {name} has a live line but is not a site_sets key"
                        " (comment the line out, or set site_sets=True on its entry)")
    for entry in site_sets_keys():
        if "example" not in entry.surfaces:
            findings.append(f"scripts/airgap/key_table.py: {entry.name} is site_sets but has no example line")

    # 9. The dictionary of models.yaml, its example and its documentation table are generated.
    for relative, text in ((MODELS_SCHEMA, models_schema()), (MODELS_EXAMPLE, models_example())):
        path = root / relative
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            findings.append(f"{relative}: differs from the registry's model_field entries{regenerate}")
    if models_doc() not in (root / MODELS_DOC).read_text(encoding="utf-8"):
        findings.append(f"{MODELS_DOC}: the models.yaml table differs from the registry's model_field entries{regenerate}")

    # 10. The same for limits.yaml, whose table is src/rosetta/limits.py.
    findings.extend(limits_findings(root))

    # 11. The tools' names, whose table is src/rosetta/tool_names.py.
    findings.extend(f"{name}: the tools' names differ from src/rosetta/tool_names.py{regenerate}"
                    for name, _pattern, text in tool_name_regions()
                    if (root / name).is_file() and text not in (root / name).read_text(encoding="utf-8"))
    return findings


def tool_name_regions() -> list[tuple[str, str, str]]:
    """The copies of the tools' names outside Python: of each its file, the pattern that finds it and its text."""
    table, names = _tunables.tool_names, list(_tunables.tool_names.SOURCES)
    listed = {word: {source: table.listed(table.of(source), word) for source in ("zos", "gitlab")} for word in ("or", "and")}
    chart = json.dumps({"source": dict(table.SOURCES), "all": ", ".join(names), **listed, "admitted": _model_config.ZOS_ADMITTED})
    example = textwrap.fill(f"{', '.join(names[2:])})", 100, initial_indent="# ", subsequent_indent="# ")
    return [
        ("scripts/airgap/common.sh", r'^TOOL_NAMES="[^"]*"', f'TOOL_NAMES="{", ".join(names)}"'),
        ("charts/rosetta/templates/_helpers.tpl", r'^\{\{- define "rosetta\.toolNames" -\}\}[^\n]*',
         f'{{{{- define "rosetta.toolNames" -}}}}{chart}{{{{- end -}}}}'),
        ("charts/rosetta/values.schema.json", r'"enum": \["dataset_read"[^\]]*\]',
         f'"enum": {json.dumps([*_model_config.ZOS_APPROVED_TOOLS, *_model_config.ZOS_LISTING_TOOLS, *table.FILE_TOOLS])}'),
        ("airgap.env.example", r"\(catalogue: [^)]*\)", f"(catalogue: {', '.join(names[:2])},\n{example}"),
        ("airgap.env.example", r"The z/OS tools \([^)]*\)", f"The z/OS tools ({', '.join(table.ZOS_TOOLS)})"),
    ]


# --- limits.yaml: the schema, the example, the documentation table, the chart's values schema and
# common.sh's list of names, from src/rosetta/limits.py.
LIMITS_SCHEMA = "scripts/airgap/limits.schema.json"
LIMITS_EXAMPLE = "limits.yaml.example"
LIMITS_DOC_BEGIN = "<!-- limits.yaml: generated by operator_keys.py --write, do not edit -->"
LIMITS_DOC_END = "<!-- end of limits.yaml -->"
_LIMITS = _limits_file.table


def _limit_groups() -> dict[str, list[Any]]:
    groups: dict[str, list[Any]] = {}
    for entry in _LIMITS.LIMITS:
        groups.setdefault(entry.name.partition(".")[0], []).append(entry)
    return groups


def _limit_leaf(entry: Any) -> dict[str, object]:
    if isinstance(entry.default, str):  # a size; its range is limits_file.py's to judge
        return {"type": "string", "pattern": f"^{_LIMITS.SIZE.pattern}$"}
    return {"type": "integer" if isinstance(entry.default, int) else "number",
            "minimum": entry.minimum, "maximum": entry.maximum}


def limits_schema() -> str:
    """limits.schema.json: for an editor; limits_file.py reads the table itself."""
    return json.dumps({
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$comment": "Generated by scripts/airgap/operator_keys.py --write, do not edit.",
        "type": "object", "additionalProperties": False,
        "properties": {group: {"type": "object", "additionalProperties": False, "minProperties": 1, "properties": {
            entry.name.partition(".")[2]: {**_limit_leaf(entry), "default": entry.default, "description": entry.what}
            for entry in entries}} for group, entries in _limit_groups().items()},
    }, indent=2) + "\n"


def limits_example() -> str:
    """limits.yaml.example: every limit at its default, commented out, so a copy changes nothing."""
    lines = ["# yaml-language-server: $schema=scripts/airgap/limits.schema.json",
             "# Generated by scripts/airgap/operator_keys.py --write, do not edit.",
             "# Limits that have no key in airgap.env (docs/deploy.md#limits-file). Copy to limits.yaml beside",
             "# airgap.env, set LIMITS_FILE=limits.yaml there, and write only the limits you change: take the",
             "# \"# \" away before the group's name and before the limit. A limit left out keeps its default."]
    for group, entries in _limit_groups().items():
        lines += ["", f"# {group}:"]
        for entry in entries:
            for text in (entry.what, f"Range: {entry.range()}. {entry.why_not_more()}", f"When reached: {entry.reached}",
                         f"Moves with: {entry.moves_with}"):
                lines += textwrap.wrap(text, 100, initial_indent="#   # ", subsequent_indent="#   #   ")
            lines.append(f"#   {entry.name.partition('.')[2]}: {_LIMITS.shown(entry.default)}")
    return "\n".join(lines) + "\n"


def limits_doc() -> str:
    lines = [LIMITS_DOC_BEGIN, "", "| Limit | Default | Range | What it limits | When it is reached | Why not more | Moves with | Restarts |",
             "|---|---|---|---|---|---|---|---|"]
    for entry in _LIMITS.LIMITS:
        pods = _limits_file.restarts(entry)
        lines.append(f"| `{entry.name}` | {_LIMITS.shown(entry.default)} | {entry.range()} | {entry.what} | "
                     f"{entry.reached} | {entry.why_not_more()} | {entry.moves_with} | {pods} |")
    return "\n".join([*lines, "", LIMITS_DOC_END])


def limits_chart_schema() -> dict[str, object]:
    """The chart schema subtree for `limits`: closed per pod, as the tunables' is."""
    return {"type": "object", "additionalProperties": False, "properties": {
        pod: {"type": "object", "additionalProperties": False, "properties": {
            entry.env[pod]: _limit_leaf(entry) for entry in _LIMITS.LIMITS if pod in entry.env}}
        for pod in _LIMITS.PODS if pod != _LIMITS.SCRIPTS}}


def _limit_env_line() -> str:
    return f'LIMIT_ENV_NAMES="{" ".join(_limits_file.env_names())}"'


def limits_findings(root: Path) -> list[str]:
    again = " (run operator_keys.py --write, then scripts/extension_surface.py --write)"
    held = {LIMITS_SCHEMA: limits_schema(), LIMITS_EXAMPLE: limits_example()}
    findings = [f"{name}: differs from src/rosetta/limits.py{again}" for name, text in held.items()
                if not (root / name).is_file() or (root / name).read_text(encoding="utf-8") != text]
    chart = root / "charts/rosetta/values.schema.json"
    if chart.is_file() and json.loads(chart.read_text(encoding="utf-8"))["properties"].get("limits") != limits_chart_schema():
        findings.append(f"values.schema.json: the limits subtree differs from src/rosetta/limits.py{again}")
    for name, text in ((MODELS_DOC, limits_doc()), ("scripts/airgap/common.sh", f"\n{_limit_env_line()}\n")):
        if text not in (root / name).read_text(encoding="utf-8"):
            findings.append(f"{name}: the generated limits part differs from src/rosetta/limits.py{again}")
    # A limit has one place: what is a key of the operator file is no limit of this file.
    return findings + [f"src/rosetta/limits.py: {name} is an operator key already" for name in _limits_file.env_names()
                       if name in OPERATOR_KEYS_BY_NAME]


def write_generated(root: Path) -> None:
    """Rewrite every generated region: the ones a tunable entry owns, the keys-every-site-sets
    list and the tools' names. The Task bridge is not one."""
    def replace(path: Path, pattern: str, text: str) -> None:
        old = path.read_text(encoding="utf-8")
        new, count = re.subn(pattern, lambda _match: text, old, count=1, flags=re.MULTILINE | re.DOTALL)
        if count != 1:
            raise SystemExit(f"FAIL: {path.relative_to(root)}: generated region not found")
        if new != old:
            path.write_text(new, encoding="utf-8")

    replace(root / "scripts" / "airgap" / "common.sh", r'^OPERATOR_ENV_KEYS="[^"]+"', render_operator_env_keys())
    replace(root / "airgap.env.example",
            re.escape(_tunables.EXAMPLE_BEGIN) + r".*?" + re.escape(_tunables.EXAMPLE_END), _tunables.example_block())
    replace(root / "charts" / "rosetta" / "values.schema.json", r'^    "tunables": [^\n]*(\n      "[A-Z][^\n]*)*$',
            _tunables.schema_lines())
    replace(root / "airgap.env.example",
            re.escape(SITE_SETS_BEGIN) + r".*?" + re.escape(SITE_SETS_END), site_sets_block())
    replace(root / MODELS_DOC, re.escape(MODELS_DOC_BEGIN) + r".*?" + re.escape(MODELS_DOC_END), models_doc())
    replace(root / MODELS_DOC, re.escape(LIMITS_DOC_BEGIN) + r".*?" + re.escape(LIMITS_DOC_END), limits_doc())
    replace(root / "scripts" / "airgap" / "common.sh", r'^LIMIT_ENV_NAMES="[^"]*"', _limit_env_line())
    replace(root / "charts" / "rosetta" / "values.schema.json", r'^    "limits": [^\n]*$',
            f'    "limits": {json.dumps(limits_chart_schema(), separators=(", ", ": "))},')
    for name, pattern, text in tool_name_regions():
        replace(root / name, pattern, text)
    (root / LIMITS_SCHEMA).write_text(limits_schema(), encoding="utf-8")
    (root / LIMITS_EXAMPLE).write_text(limits_example(), encoding="utf-8")
    (root / MODELS_SCHEMA).write_text(models_schema(), encoding="utf-8")
    (root / MODELS_EXAMPLE).write_text(models_example(), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Air-gap operator configuration key registry.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--operator-env-keys", action="store_true", help="Print canonical common.sh OPERATOR_ENV_KEYS.")
    group.add_argument("--taskfile-bridge", action="store_true", help="Print canonical taskfiles/airgap.yml operator_env block.")
    group.add_argument("--check", action="store_true", help="Verify all surfaces match the registry.")
    group.add_argument("--no-effect", metavar="PREFIX", help="Print, after PREFIX, each key of the environment that is "
                                                             "set and has no effect, and why.")
    group.add_argument("--write", action="store_true",
                       help="Rewrite the regions generated from the registry and scripts/airgap/tunables.py "
                            "(not the Task bridge).")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2], help="Repository root.")
    args = parser.parse_args(argv)

    if args.operator_env_keys:
        print(render_operator_env_keys())
        return 0
    if args.taskfile_bridge:
        print(render_taskfile_bridge())
        return 0
    if args.no_effect is not None:
        for line in keys_without_effect(os.environ):
            print(f"{args.no_effect}{line}")
        return 0
    if args.write:
        write_generated(args.root)
        return 0
    if args.check:
        findings = check_sync(args.root)
        if findings:
            for item in findings:
                print(f"FAIL: {item}", file=sys.stderr)
            return 1
        print(f"OK: {len(OPERATOR_KEYS)} operator keys in sync across all surfaces")
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
