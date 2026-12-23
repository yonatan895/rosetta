#!/usr/bin/env python3
"""limits.yaml: the limits a site changes, in one file beside the operator file (docs/deploy.md#limits-file).

  limits_file.py ENV_FILE NAME OPERATOR_KEYS   print the shell assignments common.sh evaluates
  limits_file.py --describe PREFIX             print what validate and deploy show

LIMITS_FILE names the file; common.sh runs this right after the operator file. The table of limits
is src/rosetta/limits.py, which the pods read too. The YAML is taken as strictly as models.yaml
(models_file.py). A refusal names the line and the limit, never what the file holds there.
"""

from __future__ import annotations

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
    from scripts.airgap import models_file
except ModuleNotFoundError:
    # Run as a file (python3 -I): the sibling, searched after the standard library.
    sys.path.append(str(Path(__file__).resolve().parent))
    import models_file  # type: ignore[no-redef]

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
            spec = {"type": "integer" if isinstance(entry.default, int) else "number",
                    "minimum": entry.minimum, "maximum": entry.maximum}
            try:
                raw = models_file.leaf(node, spec, entry.name)
            except models_file.Refused as exc:
                raise models_file.Refused(exc.line, f"{exc}{'; it can only be lowered' if entry.only_lowered else ''}") from None
            found[entry.name] = {"value": entry.parse(raw), "line": key.line}
    return found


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


def chart_values(values: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    """The chart's `limits` values: per pod, the changed limits it reads by variable name."""
    changed = _resolved(values)["limits"]
    by_pod = {pod: {table.BY_NAME[name].env[pod]: changed[name]["value"] for name in sorted(changed)
                    if pod in table.BY_NAME[name].env} for pod in table.PODS}
    return {pod: held for pod, held in by_pod.items() if held}


def _broken(values: Mapping[str, str], *, warns: bool) -> list[str]:
    resolved = _resolved(values)
    changed = resolved["limits"]

    def value(name: str) -> Any:
        if name in table.BY_NAME:
            return changed[name]["value"] if name in changed else None
        try:
            return float(values[name]) if values.get(name) else None
        except ValueError:  # the key's own check refuses it, with its own text
            return None

    return [f"{resolved['file']} line {changed[name]['line']}: {name}: {said}"
            for name, said in table.broken(value, warns=warns)] if changed else []


def require_limits_fit(values: Mapping[str, str]) -> None:
    """The rules between limits, and between them and the operator's keys, as the pods judge them at
    start. Of several models each has its own `values`. Call it after the owners of those keys."""
    for said in _broken(values, warns=False):
        raise ValueError(said)


def notices(values: Mapping[str, str]) -> list[str]:
    return _broken(values, warns=True)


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
                     f"read by {' and '.join(table.PODS[pod] for pod in entry.env)}")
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
