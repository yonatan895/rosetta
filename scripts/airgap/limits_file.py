#!/usr/bin/env python3
"""limits.yaml: the limits a site changes, in one file beside the operator file (docs/deploy.md#limits-file).

  limits_file.py ENV_FILE NAME OPERATOR_KEYS   print the shell assignments common.sh evaluates
  limits_file.py --describe PREFIX             print what validate and deploy show

LIMITS_FILE names the file; common.sh runs this right after the operator file. The table of limits
is src/rosetta/limits.py, which the pods read too. The YAML is taken as strictly as models.yaml
(models_file.py). A refusal names the line and the limit, never what the file holds there.
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import os
import shlex
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from scripts.airgap import key_values, models_file, tunables
except ModuleNotFoundError:
    # Run as a file (python3 -I): the sibling, searched after the standard library.
    sys.path.append(str(Path(__file__).resolve().parent))
    import key_values  # type: ignore[no-redef]
    import models_file  # type: ignore[no-redef]
    import tunables  # type: ignore[no-redef]

# The table alone, as a plain module: the bastion has the file and not the package's dependencies.
_TABLE = Path(__file__).resolve().parents[2] / "src" / "rosetta" / "limits.py"
sys.path.append(str(_TABLE.parent))
import limits as table

sys.path.remove(str(_TABLE.parent))

SELECT_KEY = "LIMITS_FILE"
# What common.sh exports of the file for the stages of one run: each changed limit's value and line.
RESOLVED_ENV = "AIRGAP_LIMITS"


def env_names() -> list[str]:
    """Every variable a limit is carried in; common.sh refuses one in the operator file."""
    return sorted({variable for entry in table.LIMITS for variable in entry.env.values()})


def _unknown(group: str, name: str, operator_keys: Sequence[str]) -> str:
    """The refusal of a name the table does not hold; it repeats only names of this release."""
    exact = [key for key in (f"{group}_{name}".upper(), name.upper(), group.upper()) if key in operator_keys]
    ending = [key for key in operator_keys if name and key.endswith(f"_{name.upper()}")]
    key = exact[0] if exact else ending[0] if len(ending) == 1 else ""
    if key:
        return f"{key} is a key of the operator file (airgap.env): set it there, not in this file"
    near = difflib.get_close_matches(f"{group}.{name}" if name else group,
                                     list(table.BY_NAME) if name else sorted(_groups()), n=1, cutoff=0.6)
    return ("not a limit of this release" + (f" (did you mean {near[0]}?)" if near else "")
            + "; limits.yaml.example lists every one")


def _groups() -> set[str]:
    return {name.partition(".")[0] for name in table.BY_NAME}


def load(text: str, operator_keys: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Every limit the file writes, with its value and its line."""
    if all(line.strip() == "" or line.lstrip().startswith("#") for line in text.splitlines()):
        return {}  # the example as it was copied
    root = models_file.tree(text)
    if root.kind != "mapping":
        raise models_file.Refused(root.line, "the file must hold groups of limits, each limit below its group's name")
    found: dict[str, dict[str, Any]] = {}
    for group, body in models_file.fields(root, "the file"):
        if group.text not in _groups():
            raise models_file.Refused(group.line, _unknown(group.text, "", operator_keys))
        if body.kind != "mapping" or not body.pairs:
            raise models_file.Refused(group.line, f"{group.text} must hold its limits, indented below it")
        for key, node in models_file.fields(body, group.text):
            entry = table.BY_NAME.get(f"{group.text}.{key.text}")
            if entry is None:
                raise models_file.Refused(key.line, _unknown(group.text, key.text, operator_keys))
            found[entry.name] = {"value": _value(entry, node), "line": key.line}
    return found


def _value(entry: Any, node: models_file.Node) -> Any:
    if node.kind != "scalar":
        raise models_file.Refused(node.line, f"{entry.name} must be one value")
    if node.plain and node.text == "":
        raise models_file.Refused(node.line, f"{entry.name} has no value: remove the line to keep the default")
    size = isinstance(entry.default, str)
    try:
        if not node.plain and not size:
            raise ValueError
        return entry.parse(node.text)
    except ValueError:
        raise models_file.Refused(node.line, f"{entry.name} must be {entry.form()}"
                                  + ("" if size else ", in digits without quotes")) from None


def assignments(env_file: str, name: str, values: Mapping[str, str], operator_keys: Sequence[str]) -> str:
    data = models_file.read_bytes(Path(env_file).parent if env_file else Path("."), name, SELECT_KEY, "limits")
    try:
        written = load(data.decode("utf-8"), operator_keys)
    except UnicodeDecodeError:
        raise ValueError(f"{name}: not UTF-8 text") from None
    except models_file.Refused as exc:
        raise ValueError(f"{name}{f' line {exc.line}' if exc.line else ''}: {exc}") from None
    # A line that writes the default changes nothing, so it renders nothing and restarts nothing.
    changed = {limit: held for limit, held in written.items() if held["value"] != table.BY_NAME[limit].default}
    exports = {}
    for entry in table.LIMITS:
        text = table.shown(changed[entry.name]["value"]) if entry.name in changed else ""
        for variable in entry.env.values():
            # A stage started by a stage inherits exactly the resolved value.
            if values.get(variable, "") not in ("", text):
                raise ValueError(f"{variable} is set outside {name} (or the file changed while a stage ran): "
                                 f"{entry.name} in that file is the one place for it")
            if text:
                exports[variable] = text
    resolved = {"file": name, "digest": hashlib.sha256(data).hexdigest(), "limits": changed}
    exports[RESOLVED_ENV] = json.dumps(resolved, separators=(",", ":"))
    return "\n".join(f"export {variable}={shlex.quote(text)}" for variable, text in exports.items())


def _resolved(values: Mapping[str, str]) -> dict[str, Any]:
    held: dict[str, Any] = json.loads(values.get(RESOLVED_ENV) or '{"limits": {}}')
    return held


def from_file(values: Mapping[str, str]) -> set[str]:
    """The variables of the limits the file changes: for the owner of a variable that takes it from
    nowhere else."""
    return {variable for name in _resolved(values)["limits"] for variable in table.BY_NAME[name].env.values()}


def value(name: str, values: Mapping[str, str]) -> Any:
    held = _resolved(values)["limits"].get(name)
    return held["value"] if held else table.BY_NAME[name].default


def chart_values(values: Mapping[str, str], *, ingest: bool = False) -> dict[str, dict[str, Any]]:
    """The chart's `limits` values: per pod, the changed limits it reads by variable name. The ingest
    Job is rendered by itself, so its limits are in that render and in no other."""
    changed = _resolved(values)["limits"]
    by_pod = {pod: {table.BY_NAME[name].env[pod]: changed[name]["value"] for name in sorted(changed)
                    if pod in table.BY_NAME[name].env} for pod in table.PODS
              if pod != table.SCRIPTS and (pod in table.INGEST_PODS) is ingest}
    return {pod: held for pod, held in by_pod.items() if held}


def _gateway_fields(values: Mapping[str, str]) -> dict[str, Any]:
    """The fields of the site's gateway files that a rule compares; a file that cannot be read, or a
    field of another type, is its owner's to refuse."""
    found: dict[str, Any] = {}
    for place in table.GATEWAY_FIELDS:
        key, _, path = place.partition(" ")
        if not values.get(key):
            continue
        with contextlib.suppress(OSError, ValueError, RecursionError, KeyError, TypeError):
            section, _, name = path.partition(".")
            held = json.loads(Path(values[key]).read_text(encoding="utf-8"))[section][name]
            if isinstance(held, int) and not isinstance(held, bool):
                found[place] = held
    return found


def _number(raw: str) -> float | None:
    """An operator key's text as a rule compares it: a switch as 0 or 1, a size in bytes, the name of a file as 1."""
    if raw in ("true", "false"):
        return float(raw == "true")
    with contextlib.suppress(ValueError):
        return float(table.amount(raw)) if table.SIZE.fullmatch(raw) else float(raw)
    return 1.0 if raw.endswith((".yaml", ".yml")) else None


def _broken(values: Mapping[str, str], *, warns: bool) -> list[str]:
    resolved = _resolved(values)
    changed = resolved["limits"]
    fields, keys = _gateway_fields(values) if changed and warns else {}, key_values.Keys(values)

    def held(name: str) -> Any:
        if name in table.BY_NAME:
            return table.amount(changed[name]["value"]) if name in changed else None
        if name in table.GATEWAY_FIELDS:
            return fields.get(name)
        return _number(values[name]) if keys.given(name) and any(keys.readable(name)) else None

    return [(f"{resolved['file']} line {changed[name]['line']}: {name}: " if name in changed else "") + said
            for name, said in table.broken(held, warns=warns)]


def require_limits_fit(values: Mapping[str, str]) -> None:
    """The rules between limits, and between them and the operator's keys, as the pods judge them at
    start. Of several models each has its own `values`. Call it after the owners of those keys."""
    said = _broken(values, warns=False)
    if said:
        raise tunables.Refusals(said)


def notices(values: Mapping[str, str]) -> list[str]:
    return _broken(values, warns=True)


def restarts(entry: Any) -> str:
    return " and ".join(dict.fromkeys(table.PODS[pod] for pod in entry.env if pod != table.SCRIPTS or len(entry.env) == 1))


def describe(values: Mapping[str, str]) -> list[str]:
    resolved = _resolved(values)
    changed = resolved["limits"]
    if "file" not in resolved:
        return []
    lines = [f"Limits from {resolved['file']} (sha256 {resolved['digest']}): "
             + (f"{len(changed)} changed" if changed else "none changed")]
    for name in sorted(changed):
        entry = table.BY_NAME[name]
        lines.append(f"  {name}: {table.shown(changed[name]['value'])} (default {table.shown(entry.default)}), "
                     f"restarts {restarts(entry)}")
    return lines


def main(argv: list[str]) -> int:
    if argv[:1] == ["--describe"]:
        for line in describe(os.environ):
            print(argv[1] + line)
        return 0
    try:
        import yaml  # noqa: F401
    except ImportError:
        print(f"FAIL: {SELECT_KEY} needs PyYAML (the yaml module) installed for this host's python3; a per-user "
              "install does not count (docs/install_and_ops.md)", file=sys.stderr)
        return 1
    try:
        print(assignments(argv[0], argv[1], os.environ, argv[2].split()))
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
