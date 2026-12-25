#!/usr/bin/env python3
"""SETTINGS_PRESET: one line of the operator file for a list of measured settings (docs/deploy.md#settings-preset).

  presets.py                     print the shell assignments common.sh evaluates
  presets.py --describe PREFIX   print the line that validate and deploy show

The name becomes ordinary keys before anything reads one, so the values file, the chart, the pods and
the drift check hold only the values. The order: the shell, the operator file or the models file, the
preset, the shipped default. models_file.py fills the keys that belong to a model from the same table.
This file reads no registry: it runs in the signing closure, which the registry's own inputs stay out of.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from collections.abc import Mapping

SELECT_KEY = "SETTINGS_PRESET"
# Each list is written out in full, so that a release's defaults report names every change in it. A list
# changes only with the maintainer's approval, a line in the release notes and the table in docs/deploy.md.
# tests/test_tunables_registry.py holds what may stand here.
PRESETS: dict[str, dict[str, str]] = {
    "recommended": {
        "RETRIEVE_IDENTIFIER_FILL_ENABLED": "true",
        "RETRIEVE_MAX_CHUNKS_PER_DOC": "10",
        "RETRIEVE_SPLIT_MERGE": "by_evidence",
        "ANSWER_SELECT_CANDIDATES": "80",
        "ANSWER_NEAR_TOKENS": "6000",
    },
    "deep-reading": {
        "RETRIEVE_IDENTIFIER_FILL_ENABLED": "true",
        "RETRIEVE_MAX_CHUNKS_PER_DOC": "10",
        "RETRIEVE_SPLIT_MERGE": "by_evidence",
        "ANSWER_SELECT_CANDIDATES": "80",
        "ANSWER_NEAR_TOKENS": "12000",
    },
}


def chosen(values: Mapping[str, str]) -> Mapping[str, str]:
    """The settings of the preset that the operator chose; without one, none."""
    name = values.get(SELECT_KEY, "")
    if name and name not in PRESETS:
        raise ValueError(f"{SELECT_KEY} must be one of {', '.join(PRESETS)}; remove the line for the shipped settings")
    return PRESETS.get(name, {})


def origin(key: str, values: Mapping[str, str]) -> str:
    """What a refusal about `key` adds while the key holds the preset's value: the operator never wrote it."""
    value = chosen(values).get(key)
    if value is None or values.get(key) != value:
        return ""
    return f". {SELECT_KEY}={values[SELECT_KEY]} sets {key}={value}; a value that you write yourself wins"


def describe(values: Mapping[str, str]) -> list[str]:
    """One line: the preset and its keys that hold another value, of a models file with the models that do.
    It compares values, so that a stage started by a stage, which inherits them all, says the same."""
    listed = chosen(values)
    models_file = json.loads(values.get("AIRGAP_MODELS") or '{"keys": [], "models": []}')
    overridden = []
    for key, value in listed.items():
        if key in models_file["keys"]:
            others = [f"models.{model['id']}" for model in models_file["models"] if model["settings"][key] != value]
            overridden += [f"{key} for {' and '.join(others)}"] if others else []
        elif values.get(key) != value:
            overridden.append(key)
    said = f"{len(overridden)} overridden ({', '.join(overridden)})" if overridden else "none overridden"
    return [f"Preset {values[SELECT_KEY]}: {len(listed)} keys, {said}"] if listed else []


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["--describe"]:
            lines = [argv[1] + line for line in describe(os.environ)]
        else:
            lines = [f"{key}={shlex.quote(value)}" for key, value in chosen(os.environ).items() if not os.environ.get(key)]
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
