#!/usr/bin/env python3
"""SETTINGS_PRESET: one line of the operator file for a list of settings that belong together (docs/deploy.md#settings-preset).

  presets.py                     print the shell assignments common.sh evaluates
  presets.py --describe PREFIX   print the line that validate and deploy show

The name becomes ordinary keys before anything reads one, so the values file, the chart, the pods and
the drift check hold only the values. The order: the shell, the operator file or the models file, the
preset, the shipped default. models_file.py fills the keys that belong to a model from the same table.
This file reads no registry: it runs in the signing closure, which the registry's own inputs stay out of.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import sys
from collections.abc import Mapping

SELECT_KEY = "SETTINGS_PRESET"
# Each list is written out in full, so that a release's defaults report shows a change in it. A list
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
    # The live tools (docs/agent.md, tool research). The two times are the most it takes: `_times` fits them to the site.
    "deep-tools": {
        "TOOL_RESEARCH_DEADLINE_S": "540",
        "TOOL_RESEARCH_STAGE_BUDGET_S": "300",
        "TOOL_RESEARCH_MAX_STEPS": "12",
        "TOOL_RESEARCH_READS_PER_STEP": "3",
        "TOOL_RESEARCH_MAX_SOURCE_CALLS": "20",
        "TOOL_RESEARCH_MAX_ZOS_CALLS": "10",
        "TOOL_RESEARCH_MAX_SPLUNK_CALLS": "6",
        "TOOL_RESEARCH_MAX_GITLAB_CALLS": "6",
        "TOOL_RESEARCH_MAX_SEARCHES": "4",
        "TOOL_RESEARCH_GUIDANCE_ENABLED": "true",
        "TOOL_RESEARCH_NOTES_ENABLED": "true",
    },
}
# The list for the live tools, and what the key may say: one list, or one for the manuals and this one.
TOOLS = "deep-tools"
CHOICES = (*PRESETS, *(f"{name}+{TOOLS}" for name in PRESETS if name != TOOLS))
# The registry's numbers that the times follow from, repeated because this file reads no registry.
SHIPPED_S = {"ROUTE_TIMEOUT_S": 300, "REQUEST_DEADLINE_S": 270, "TOOL_RESEARCH_ANSWER_RESERVE_S": 232.0,
             "TOOL_RESEARCH_STAGE_BUDGET_S": 20.0}
CHECK_KEYS = ("LONG_ANSWER_CHECK_PASSED", "TOOL_RESEARCH_SPLUNK_PACED_CHECK")
WITHOUT_THE_CHECK_S = 300  # an answer stays below it until one of CHECK_KEYS records the check (ADR-0017 D6)


def _seconds(values: Mapping[str, str], key: str) -> float:
    """What the operator wrote for a time, else the shipped one, also for text that the key's owner refuses."""
    raw = values.get(key, "")
    return float(raw) if re.fullmatch(r"[0-9]{1,4}(\.[0-9]+)?", raw) else SHIPPED_S.get(key, 0.0)


def _times(values: Mapping[str, str]) -> dict[str, str]:
    """The two times of the live tools' list, as large as the site's route and record allow and the answer's reserve
    leaves. They follow from the operator's own values alone, so that a second pass gives the same ones."""
    own, deadline, stage = PRESETS[TOOLS], "TOOL_RESEARCH_DEADLINE_S", "TOOL_RESEARCH_STAGE_BUDGET_S"
    recorded = next((values[key] for key in CHECK_KEYS if values.get(key)), "").lower() in ("true", "1", "yes")
    route = _seconds(values, "ROUTE_TIMEOUT_S")
    below = route if recorded else min(route, WITHOUT_THE_CHECK_S)
    most = int(min(max(int(own[deadline]), _seconds(values, "REQUEST_DEADLINE_S")), below - 1))
    has = _seconds({deadline: values.get(deadline) or str(most)}, deadline)
    left = math.floor(has) - math.ceil(_seconds(values, "TOOL_RESEARCH_ANSWER_RESERVE_S")) - 1
    return {deadline: str(most), stage: str(max(int(SHIPPED_S[stage]), min(int(own[stage]), left)))}


def chosen(values: Mapping[str, str]) -> Mapping[str, str]:
    """The settings of the preset that the operator chose; without one, none."""
    return {key: value for listed in _lists(values).values() for key, value in listed.items()}


def _lists(values: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """Each list that the operator chose, by its name."""
    name = values.get(SELECT_KEY, "")
    if name and name not in CHOICES:
        raise ValueError(f"{SELECT_KEY} must be one of {', '.join(CHOICES)}; remove the line for the shipped settings")
    return {one: {**PRESETS[one], **(_times(values) if one == TOOLS else {})} for one in name.split("+") if one}


def origin(key: str, values: Mapping[str, str]) -> str:
    """What a refusal about `key` adds while the key holds the preset's value: the operator never wrote it."""
    value = chosen(values).get(key)
    if value is None or values.get(key) != value:
        return ""
    return f". {SELECT_KEY}={values[SELECT_KEY]} sets {key}={value}; a value that you write yourself wins"


def describe(values: Mapping[str, str]) -> list[str]:
    """One line for each list: its name and its keys that hold another value, of a models file with the models that do.
    It compares values, so that a stage started by a stage, which inherits them all, says the same."""
    models_file = json.loads(values.get("AIRGAP_MODELS") or '{"keys": [], "models": []}')
    lines = []
    for name, listed in _lists(values).items():
        overridden = []
        for key, value in listed.items():
            if key in models_file["keys"]:
                others = [f"models.{model['id']}" for model in models_file["models"] if model["settings"][key] != value]
                overridden += [f"{key} for {' and '.join(others)}"] if others else []
            elif values.get(key) != value:
                overridden.append(key)
        said = f"{len(overridden)} overridden ({', '.join(overridden)})" if overridden else "none overridden"
        lines.append(f"Preset {name}: {len(listed)} keys, {said}")
    return lines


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
