#!/usr/bin/env python3
"""What the models file gives this release, before a deployment (preflight.sh), and the served window,
which is asked without a models file too: then of the operator file's one model.

  settings RENDERED        the model settings of the rendered agent pod; with the running
                           Deployment's JSON on stdin (empty: none), what changes against it
  asked                    each model's gateway name and window, as shell words: served_window.py's
                           arguments
  window LINES             served_window.py's lines in words, one for each model; exit 3 when a
                           window is too large

Reads the rendered manifest with PyYAML, like the other manifest checks, and the file's name,
digest and labels from AIRGAP_MODELS (common.sh). Model settings are no secrets (no key with a
model_field is one), so their values are shown. LLM_EXTRA_BODY takes free fields, so only their
names are.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import Any

import yaml

try:
    from scripts.airgap import model_config, models_file, operator_keys, presets
except ModuleNotFoundError:
    import model_config  # type: ignore[no-redef]
    import models_file  # type: ignore[no-redef]
    import operator_keys  # type: ignore[no-redef]
    import presets  # type: ignore[no-redef]

DEPLOYMENT, CONTAINER = "rag-agent", "agent"
UNSET = "(default)"
REASON_TEXT = {
    "other-endpoint": "the running agent uses another endpoint",
    "no-answer": "the endpoint did not answer the model list",
    "not-listed": "the endpoint does not list the model for this key",
    "not-reported": "the endpoint reports no window",
    "input-limit": "the endpoint reports only an input limit of {n} tokens",
    "low-input-limit": "the endpoint reports only an input limit of {n} tokens, below the configured window: a "
                       "gateway can take that number from its table of public models, so look at the model server",
}
_LINE = re.compile(r"(verified|smaller) ([0-9]{1,12})|unknown ([a-z-]+)(?: ([0-9]{1,12}))?")


def pod_env(deployment: object) -> dict[str, str]:
    """The agent container's literal environment (a Secret reference has no value here)."""
    try:
        containers = deployment["spec"]["template"]["spec"]["containers"]  # type: ignore[index]
        found = next(item for item in containers if item["name"] == CONTAINER)
        return {item["name"]: str(item["value"]) for item in found.get("env") or [] if "value" in item}
    except (KeyError, TypeError, StopIteration):
        raise ValueError("the agent Deployment has no readable agent container") from None


def rendered_env(path: str) -> dict[str, str]:
    for document in yaml.safe_load_all(Path(path).read_text(encoding="utf-8")):
        if (isinstance(document, dict) and document.get("kind") == "Deployment"
                and document["metadata"]["name"] == DEPLOYMENT):
            return pod_env(document)
    raise ValueError("the rendered release has no agent Deployment")


def _shown(key: str, value: str | None) -> str:
    if value is None or key != "LLM_EXTRA_BODY":
        return UNSET if value is None else value
    fields = json.loads(value)
    return "fields " + ", ".join(sorted(fields)) if fields else "{}"


def _own(key: str, settings: dict[str, str]) -> str | None:
    """The key's value, None for its default: the mapper writes some defaults out and some not."""
    value = settings.get(key)
    return None if value == str(operator_keys.OPERATOR_KEYS_BY_NAME[key].default) else value


def _changed(of: str, key: str, old: str | None, new: str | None) -> str:
    before, after = _shown(key, old), _shown(key, new)
    return f"    {of}{key}: {before} -> {after}" + (" (another value)" if before == after else "")


def served_models(env: dict[str, str]) -> dict[str, dict[str, str]]:
    """Each model of an agent pod by its id, first to last, with the settings the pod names. A pod
    of a release without a models file has one, under the id ""."""
    others = json.loads(env.get("LLM_MODELS") or '{"models": []}')["models"]
    first = {key: value for key, value in env.items() if key in operator_keys.model_keys()}
    return {env.get("LLM_MODEL_ID", ""): first, **{item["id"]: item["settings"] for item in others}}


def live_tools(env: dict[str, str], own: dict[str, str]) -> list[str]:
    """The tools a tool-research turn of this model may use: the site's list, narrowed by its own."""
    if env.get("TOOL_RESEARCH_ENABLED") != "true":
        return []
    mine = own.get("LLM_TOOLS", "")
    return [name for name in env.get("TOOL_RESEARCH_TOOLS", "").split(",") if name and (not mine or name in mine.split(","))]


def level_line(level: Any, labels: dict[str, str], first: str) -> str:
    """One answer level of the model picker, when the file says what the levels mean."""
    steps = "the site's number of" if level.plan_steps is None else f"at most {level.plan_steps}"
    return f"Level {level.name}: {labels[level.model or first]}, effort {level.effort}, {steps} planning steps"


def menu_lines(entries: list[dict[str, Any]]) -> list[str]:
    """The models a user chooses with /model, each level of /effort with what it comes to."""
    lines = []
    for place, one in enumerate(entries):
        lines.append(f"Menu: {one['name']} ({one['id']})" + (", for new chats" if place == 0 else ""))
        for name, own in one["levels"].items():
            steps = f"at most {own['plan_steps']}" if "plan_steps" in own else "the site's number of"
            sent = f"reasoning effort {' or '.join(own['sent'])}" if own["sent"] else "no reasoning effort sent"
            lines.append(f"    /effort {name}: {sent}, {steps} planning steps")
    return lines


def settings_lines(new: dict[str, str], live: dict[str, str] | None) -> list[str]:
    source = json.loads(os.environ["AIRGAP_MODELS"])
    labels = {model["id"]: model["label"] for model in source["models"]}
    keys = operator_keys.model_keys()
    models = served_models(new)
    preset = os.environ.get(presets.SELECT_KEY, "")
    filled = f", and from preset {preset} what it leaves out" if {*keys} & {*presets.chosen(os.environ)} else ""
    lines = [f"From {source['file']} (sha256 {source['digest']}){filled}; a model setting not listed keeps its default"]
    for place, (name, own) in enumerate(models.items()):
        lines.append(f"Model {name}: {labels[name]}" + (" (the default)" if len(models) > 1 and place == 0 else ""))
        if name in source.get("descriptions", {}):
            lines.append(f"    {source['descriptions'][name]}")
        lines += [f"    {key} = {_shown(key, own[key])}" for key in keys if key in own]
        if tools := live_tools(new, own):
            lines.append(f"    May use {', '.join(tools)} in tool research. Nothing here checks that this model passed the tool "
                         f"qualification, or stops one that did not: qualify_tools.sh --model-id {name} --tools "
                         f"{','.join(tools)}. Until it has passed, set tools: [] for it")
    for model in source.get("disabled", ()):
        lines.append(f"Model {model['id']}: {model['label']} (enabled: false; its settings are checked and it is not served"
                     + (f"; the default is {next(iter(models))} instead)" if model["id"] == source["first"] else ")"))
    lines += [level_line(level, labels, next(iter(models)))
              for level in models_file.level_rule.read(source["levels"], labels).values()] if source.get("levels") else []
    lines += menu_lines(model_config.menu_entries(os.environ))
    lines += [f"    Notice: {said}" for said in [model_config.unreached_models(os.environ)] if said is not None]
    lines += [f"    WARNING: {said}" for said in model_config.disabled_window_warnings(os.environ)]
    if live is None:
        return [*lines, "    Against the running release: none is running, or it was not read (dry run)"]
    before = served_models(live)
    changed: list[str] = []
    first, was_first = next(iter(models)), next(iter(before))
    if first != was_first:
        changed.append(f"    LLM_MODEL_ID: {was_first or UNSET} -> {first}")
    for name, own in models.items():
        # The first model is compared with the model it takes the place of, when it is a new one.
        old = before.get(name, before[was_first] if name == first else None)
        of = "" if name == first else f"{name}: "
        if old is None:
            changed.append(f"    {of}a new model")
            continue
        changed += [_changed(of, key, old.get(key), own.get(key))
                    for key in keys if _own(key, old) != _own(key, own)]
    changed += [f"    {name}: no longer served"
                for name in before if name and name not in models and name != was_first]
    if was_first and first != was_first:
        changed.append(f"    Levels that name no model, which {was_first} answered, are answered by {first}"
                       + (f"; a request that names {was_first} is refused" if was_first not in models else ""))
    return [*lines, "    Against the running release:" + ("" if changed else " no model setting changes"), *changed]


def asked_models() -> list[tuple[str, str, str]]:
    """Each model's id, gateway name and window; without a models file the one model, with no id."""
    if "AIRGAP_MODELS" not in os.environ:
        default = operator_keys.OPERATOR_KEYS_BY_NAME["LLM_MAX_MODEL_LEN"].default
        return [("", os.environ["LLM_MODEL_REASONING"], os.environ.get("LLM_MAX_MODEL_LEN") or str(default))]
    return [(model["id"], model["settings"]["LLM_MODEL_REASONING"], model["settings"]["LLM_MAX_MODEL_LEN"])
            for model in json.loads(os.environ["AIRGAP_MODELS"])["models"]]


def window_line(line: str, window: str, of: str = "") -> tuple[int, str]:
    parts = _LINE.fullmatch(line.strip())
    if parts and parts[1] == "smaller":
        lower = ("Lower it in the models file" if "AIRGAP_MODELS" in os.environ
                 else f"Set it to {parts[2]} or less in the operator file")
        return 3, (f"{f'models.{of}: ' if of else ''}LLM_MAX_MODEL_LEN is {window}, above the {parts[2]} tokens the "
                   f"endpoint serves for this model: the longest prompts would be refused. {lower}")
    head = f"Served window{f' of {of}' if of else ''}: "
    if parts and parts[1] == "verified":
        return 0, f"{head}verified, {parts[2]} tokens (configured {window})"
    word = (parts[3] or "") if parts else ""
    if parts and word == "input-limit" and int(parts[4] or 0) < int(window):
        word = "low-input-limit"
    reason = REASON_TEXT.get(word, "")
    reason = (reason or "the check could not run in the agent pod").format(n=parts[4] if parts else "")
    return 0, f"{head}NOT verified, {reason} (configured {window})"


def window_lines(answer: str) -> tuple[int, list[str]]:
    asked = asked_models()
    lines = answer.splitlines()
    if len(lines) != len(asked):  # no answer, or one line for all of them
        lines = [answer.strip()] * len(asked)
    found = [window_line(line, window, name if len(asked) > 1 else "")
             for line, (name, _, window) in zip(lines, asked)]  # noqa: B905  (Python 3.9 hosts)
    refused = [text for code, text in found if code]
    return (3, refused) if refused else (0, [text for _, text in found])


def main(argv: list[str]) -> int:
    try:
        if argv[0] == "asked":
            print(shlex.join(word for _, model, window in asked_models() for word in (model, window)))
            return 0
        if argv[0] == "window":
            code, texts = window_lines(argv[1])
            print("\n    ".join(texts))
            return code
        new = rendered_env(argv[1])
        raw = sys.stdin.read()
        print("\n".join(settings_lines(new, pod_env(json.loads(raw)) if raw.strip() else None)))
    except (ValueError, KeyError, OSError, yaml.YAMLError):
        print("FAIL: cannot compare the model settings with the running release", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
