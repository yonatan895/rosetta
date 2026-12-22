#!/usr/bin/env python3
"""What the models file gives this release, before a deployment (preflight.sh).

  settings RENDERED        the model settings of the rendered agent pod; with the running
                           Deployment's JSON on stdin (empty: none), what changes against it
  window LINE WINDOW       served_window.py's line in words; exit 3 when the window is too large

Reads the rendered manifest with PyYAML, like the other manifest checks, and the file's name,
digest and labels from AIRGAP_MODELS (common.sh). Model settings are no secrets (no key with a
model_field is one), so their values are shown. LLM_EXTRA_BODY takes free fields, so only their
names are.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import yaml

try:
    from scripts.airgap import operator_keys
except ModuleNotFoundError:
    import operator_keys  # type: ignore[no-redef]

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


def _changed(key: str, old: str | None, new: str | None) -> str:
    before, after = _shown(key, old), _shown(key, new)
    return f"    {key}: {before} -> {after}" + (" (another value)" if before == after else "")


def settings_lines(new: dict[str, str], live: dict[str, str] | None) -> list[str]:
    keys = operator_keys.model_keys()
    source = json.loads(os.environ["AIRGAP_MODELS"])
    [model] = source["models"]
    lines = [f"From {source['file']} (sha256 {source['digest']}); a model setting not listed keeps its default",
             f"Model {model['id']}: {model['label']}"]
    lines += [f"    {key} = {_shown(key, new[key])}" for key in keys if key in new]
    if live is None:
        return [*lines, "    Against the running release: none is running, or it was not read (dry run)"]
    changed = [_changed(key, live.get(key), new.get(key))
               for key in ("LLM_MODEL_ID", *keys) if live.get(key) != new.get(key)]
    return [*lines, "    Against the running release:" + ("" if changed else " no model setting changes"), *changed]


def window_line(line: str, window: str) -> tuple[int, str]:
    parts = _LINE.fullmatch(line.strip())
    if parts and parts[1] == "smaller":
        return 3, (f"LLM_MAX_MODEL_LEN is {window}, above the {parts[2]} tokens the endpoint serves for this model: "
                   "the longest prompts would be refused. Lower it in the models file")
    if parts and parts[1] == "verified":
        return 0, f"Served window: verified, {parts[2]} tokens (configured {window})"
    word = (parts[3] or "") if parts else ""
    if parts and word == "input-limit" and int(parts[4] or 0) < int(window):
        word = "low-input-limit"
    reason = REASON_TEXT.get(word, "")
    reason = (reason or "the check could not run in the agent pod").format(n=parts[4] if parts else "")
    return 0, f"Served window: NOT verified, {reason} (configured {window})"


def main(argv: list[str]) -> int:
    try:
        if argv[0] == "window":
            code, text = window_line(argv[1], argv[2])
            print(text)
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
