#!/usr/bin/env python3
"""models.yaml: the served models and each one's settings, in one file beside the operator file.

  models_file.py ENV_FILE NAME CLI_KEYS

LLM_MODELS_FILE names the file; common.sh runs this right after the operator file, so every
later reader sees ordinary keys. Prints the shell assignments common.sh evaluates.

models.schema.json is the one dictionary: each field's place, type and range, and the operator
key it sets (`x-key`). It is generated from the registry (operator_keys.py --write), and an
editor can check the file against it. This file reads the schema and no registry: it runs in the
signing closure, which the registry's own inputs stay out of.

The YAML is taken strictly: plain mappings, lists and scalars, one document, no anchor, alias,
merge key or tag, no repeated or unknown field, and no value whose type the text only suggests
(`on`, `1e6`, `010`). A refusal names the line, the field and its key, never a value.

The optional `levels` block says what the answer levels low, medium and high mean, and the optional `menu`
block which models a user chooses from, at which levels. The rule of both is src/rosetta/levels.py, which
the agent reads them with.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

try:
    from scripts.airgap import presets
except ModuleNotFoundError:
    # Run as a file (python3 -I): the sibling, searched after the standard library.
    sys.path.append(str(Path(__file__).resolve().parent))
    import presets  # type: ignore[no-redef]

# The agent's rule for the levels, as a plain module: the bastion has the file and not the package's
# dependencies. Searched after the standard library.
_RULE = Path(__file__).resolve().parents[2] / "src" / "rosetta" / "levels.py"
sys.path.append(str(_RULE.parent))
import levels as level_rule

sys.path.remove(str(_RULE.parent))

_Read = TypeVar("_Read")
SELECT_KEY = "LLM_MODELS_FILE"
MAX_BYTES, MAX_DEPTH = 65536, 12
# No slash: a name cannot spell a path. One form, so that .gitignore covers every such file.
FILE_NAME = r"[A-Za-z0-9._-]{0,53}\.yaml"  # after the file's fixed first word
SCHEMA = Path(__file__).resolve().with_name("models.schema.json")

_WHOLE = re.compile(r"-?(?:0|[1-9][0-9]{0,17})")
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,18})?")
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,18})?(?:[eE][-+]?[0-9]{1,3})?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class Refused(ValueError):
    """A fixed message, with the line it is about (0: the whole file)."""

    def __init__(self, line: int, text: str) -> None:
        super().__init__(text)
        self.line = line


@dataclass
class Node:
    kind: str  # "mapping", "list" or "scalar"
    line: int
    text: str = ""
    plain: bool = False
    items: list[Node] = field(default_factory=list)
    pairs: list[tuple[Node, Node]] = field(default_factory=list)


@dataclass(frozen=True)
class Model:
    label: str
    settings: dict[str, str]
    description: str = ""
    enabled: bool = True


def tree(text: str) -> Node:
    """The file's one document. Built from the parser's events, so a refused construct is never
    expanded or constructed."""
    import yaml

    root: Node | None = None
    open_nodes: list[tuple[Node, list[Node]]] = []  # each open collection and the children so far
    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            line = event.start_mark.line + 1
            if isinstance(event, yaml.DocumentStartEvent):
                if root is not None:
                    raise Refused(line, "a second document: the file holds one")
                if event.version or event.tags:
                    raise Refused(line, "a YAML directive, which this file does not take")
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
                raise Refused(line, "an anchor or alias, which this file does not take: write the value out")
            if getattr(event, "tag", None) is not None:
                raise Refused(line, "a YAML tag, which this file does not take")
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                if len(open_nodes) >= MAX_DEPTH:
                    raise Refused(line, "nested too deeply")
                open_nodes.append((Node("mapping" if isinstance(event, yaml.MappingStartEvent) else "list", line), []))
                continue
            if isinstance(event, yaml.ScalarEvent):
                node = Node("scalar", line, event.value, plain=event.implicit[0])
            elif isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                node, children = open_nodes.pop()
                if node.kind == "list":
                    node.items = children
                else:
                    node.pairs = list(zip(children[::2], children[1::2]))  # noqa: B905  (Python 3.9 hosts)
            else:
                continue
            if open_nodes:
                open_nodes[-1][1].append(node)
            else:
                root = node
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        raise Refused(mark.line + 1 if mark else 0, "not valid YAML") from None
    if root is None:
        raise Refused(0, "the file is empty")
    return root


def _is_text(node: Node) -> bool:
    """A quoted scalar, or a plain one that no YAML reader takes for a number, a boolean, an
    empty value or a date."""
    import yaml

    if not node.plain:
        return True
    return (yaml.resolver.Resolver().resolve(yaml.ScalarNode, node.text, (True, False)) == "tag:yaml.org,2002:str"
            and _DECIMAL.fullmatch(node.text) is None)


def fields(node: Node, where: str) -> list[tuple[Node, Node]]:
    seen: set[str] = set()
    for key, _ in node.pairs:
        if key.kind != "scalar" or not _is_text(key):
            raise Refused(key.line, f"a field name under {where} must be plain text")
        if key.text in seen:
            raise Refused(key.line, f"a field of {where} is written twice")
        seen.add(key.text)
    return node.pairs


def _json_value(node: Node, where: str) -> object:
    """A free mapping's value as JSON holds it."""
    if node.kind == "mapping":
        return {key.text: _json_value(value, where) for key, value in fields(node, where)}
    if node.kind == "list":
        return [_json_value(item, where) for item in node.items]
    if _is_text(node):
        return node.text
    if node.text in ("true", "false", "null"):
        return json.loads(node.text)
    if _DECIMAL.fullmatch(node.text):
        return json.loads(node.text)
    raise Refused(node.line, f"{where}: write true, false, null or a plain decimal number, or quote the text")


def leaf(node: Node, spec: Mapping[str, object], where: str) -> str:
    """One field's value as the text its operator key takes."""
    kind = spec["type"]
    if kind == "object":
        if node.kind != "mapping":
            raise Refused(node.line, f"{where} must be a mapping")
        return json.dumps(_json_value(node, where), separators=(",", ":"))
    if kind == "array":
        least = int(spec["minItems"])  # type: ignore[call-overload]
        if node.kind != "list" or len(node.items) < least:
            raise Refused(node.line, f"{where} must be a list" + (" with at least one entry" if least else ""))
        found = [leaf(item, spec["items"], f"each entry of {where}") for item in node.items]  # type: ignore[arg-type]
        if len(set(found)) != len(found):
            raise Refused(node.line, f"{where} repeats an entry")
        return ",".join(found) or "none"
    if node.kind != "scalar":
        raise Refused(node.line, f"{where} must be one value")
    if node.plain and node.text == "":
        raise Refused(node.line, f"{where} has no value: remove the line to keep the default")
    if kind == "integer":
        low, high = spec["minimum"], spec["maximum"]
        if not node.plain or _WHOLE.fullmatch(node.text) is None or not low <= int(node.text) <= high:  # type: ignore[operator]
            raise Refused(node.line, f"{where} must be a whole number from {low} to {high}, written in digits "
                                     "without quotes")
        return node.text
    if kind == "number":
        low, high = spec["minimum"], spec["maximum"]
        if not node.plain or _NUMBER.fullmatch(node.text) is None or not low <= float(node.text) <= high:  # type: ignore[operator]
            raise Refused(node.line, f"{where} must be a number from {low} to {high}, written in digits without quotes")
        return node.text
    if kind == "boolean":
        if not node.plain or node.text not in ("true", "false"):
            raise Refused(node.line, f"{where} must be true or false, without quotes")
        return node.text
    if not _is_text(node):
        raise Refused(node.line, f"{where} must be text: put it in quotes")
    choices = spec.get("enum")
    if choices is not None and node.text not in choices:  # type: ignore[operator]
        raise Refused(node.line, f"{where} must be one of {', '.join(choices)}")  # type: ignore[arg-type]
    if not 0 < len(node.text) <= int(spec.get("maxLength", 256)) or _CONTROL.search(node.text):  # type: ignore[call-overload]
        raise Refused(node.line, f"{where} must be one line of 1 to {spec.get('maxLength', 256)} characters")
    if re.search(str(spec.get("pattern", "")), node.text) is None:
        raise Refused(node.line, f"{where} must be plain text, without < > [ ] ` * | and \\")
    return node.text


def _group(node: Node, spec: Mapping[str, object], where: str, out: dict[str, str]) -> None:
    """A model's fields, or a group of them, into `out` by operator key (`label`, `description` and `enabled`: no key)."""
    if node.kind != "mapping":
        raise Refused(node.line, f"{where} must be a mapping of fields")
    properties: Mapping[str, Mapping[str, object]] = spec["properties"]  # type: ignore[assignment]
    for key, value in fields(node, where):
        known = properties.get(key.text)
        if known is None:
            raise Refused(key.line, f"a field that {where} does not take (docs/deploy.md#models-file lists them; "
                                    "Secrets, addresses, storage and site limits belong in the operator file)")
        name = f"{where}.{key.text}"
        if "properties" in known and "pattern" in known and value.kind == "scalar":
            # The short form of a group whose fields take one value each: the same value for all.
            for sub in known["properties"].values():  # type: ignore[attr-defined]
                out[str(sub["x-key"])] = leaf(value, sub, name)
        elif "properties" in known:
            _group(value, known, name, out)
        else:
            setting = str(known.get("x-key", key.text))
            out[setting] = leaf(value, known, name + (f" ({setting})" if "x-key" in known else ""))
    missing = [name for name in spec.get("required", ()) if name not in {key.text for key, _ in node.pairs}]  # type: ignore[attr-defined]
    if missing:
        raise Refused(node.line, f"{where} must set {' and '.join(missing)}")


def model_keys(schema: Mapping[str, object]) -> list[str]:
    """Every operator key the file can set, in the schema's order."""
    if "x-key" in schema:
        return [str(schema["x-key"])]
    below = schema.get("properties") or {"": schema.get("additionalProperties")}
    return [key for sub in below.values() if isinstance(sub, dict) for key in model_keys(sub)]  # type: ignore[attr-defined]


def _menu_value(node: Node, where: str) -> object:
    """The `menu` block as JSON holds it: a model or a level with nothing after it has null."""
    if node.kind == "mapping":
        return {key.text: _menu_value(value, where) for key, value in fields(node, where)}
    return None if node.kind == "scalar" and node.plain and node.text == "" else _json_value(node, where)


def _ruled(node: Node, name: str, read: Callable[[], _Read]) -> _Read:
    """What levels.py reads in a block of the file; its refusal with the line of the block's entry."""
    try:
        return read()
    except ValueError as exc:
        lines = {f"{name}.{key.text}": key.line for key, _ in node.pairs}
        raise Refused(next((line for entry, line in lines.items() if str(exc).startswith((f"{entry}.", f"{entry} "))),
                           node.line), str(exc)) from None


def read_choices(blocks: Mapping[str, Node], served: Sequence[str]) -> dict[str, object]:
    """The `levels` and `menu` blocks as JSON holds them ({} without one), checked, and the served models
    that neither reaches."""
    said: dict[str, object] = {"levels": {}, "menu": {}}
    levels, menu = dict(level_rule.DEFAULTS), {}
    if (node := blocks.get("levels")) is not None:
        said["levels"] = found = _json_value(node, "levels")
        levels = _ruled(node, "levels", lambda: level_rule.read(found, served))
    if (node := blocks.get("menu")) is not None:
        said["menu"] = offered = _menu_value(node, "menu")
        menu = _ruled(node, "menu", lambda: level_rule.read_menu(offered, served, levels))
    return {**said, "unreached": level_rule.unreached(levels, served, menu)}


def load(text: str, schema: Mapping[str, object]) -> tuple[dict[str, Model], dict[str, Node]]:
    """Each model's settings by operator key, in the file's order, the first enabled one being the
    default; and the other blocks, unread."""
    models: Mapping[str, object] = schema["properties"]["models"]  # type: ignore[index]
    root = tree(text)
    blocks = {key.text: value for key, value in fields(root, "the file")} if root.kind == "mapping" else {}
    if "models" not in blocks or not set(blocks) <= {"models", "levels", "menu"}:
        raise Refused(root.line, "the file must hold models and may hold levels and menu, and nothing else")
    entries = blocks.pop("models")
    if entries.kind != "mapping" or not entries.pairs:
        raise Refused(entries.line, "models must map each model's id to its settings")
    most = int(models["maxProperties"])  # type: ignore[call-overload]
    if len(entries.pairs) > most:
        raise Refused(entries.pairs[most][0].line, f"models may hold at most {most}")
    found = {}
    for key, value in fields(entries, "models"):
        pattern = str(models["propertyNames"]["pattern"])  # type: ignore[index]
        if re.fullmatch(pattern.strip("^$"), key.text) is None:
            raise Refused(key.line, "a model's id must be 1 to 32 of a-z 0-9 and -, starting with a letter or digit")
        settings: dict[str, str] = {}
        _group(value, models["additionalProperties"], f"models.{key.text}", settings)  # type: ignore[arg-type]
        found[key.text] = Model(settings.pop("label", key.text), settings, settings.pop("description", ""),
                                settings.pop("enabled", "true") == "true")
    return found, blocks


def read_bytes(directory: Path, name: str, key: str = SELECT_KEY, stem: str = "models") -> bytes:
    """The file beside the operator file that `key` names (limits_file.py reads its own with it)."""
    if re.fullmatch(stem + FILE_NAME, name) is None:
        raise ValueError(f"{key} must be the name of a {stem}*.yaml file beside the operator file, not a path")
    try:
        real = (directory / name).resolve(strict=True)
        if real.parent != directory.resolve(strict=True) or not real.is_file():
            raise OSError
        with real.open("rb") as handle:
            data = handle.read(MAX_BYTES + 1)
    except (OSError, RuntimeError):
        raise ValueError(f"{key}: {name} is not a readable regular file beside the operator file") from None
    if len(data) > MAX_BYTES:
        raise ValueError(f"{name}: larger than {MAX_BYTES} bytes")
    return data


def refuse_other_sources(keys: Sequence[str], settings: Mapping[str, str], name: str, values: Mapping[str, str],
                         cli_keys: Sequence[str]) -> None:
    """Refuse a model setting that another source holds.

    The file is the only source of every such key, also of one it leaves unset: a value left in
    the operator file would be the former model's. In the environment, exactly the resolved
    value passes: a stage started by a stage inherits it."""
    for key in keys:
        if values.get(key) and not (key in cli_keys and values[key] == settings.get(key)):
            source = "the environment (or the file changed while a stage ran)" if key in cli_keys else "the operator file"
            raise ValueError(f"{key} is set in {source} while {SELECT_KEY} selects {name}, the one place for "
                             "model settings. Move it into that file, or remove it")


def assignments(env_file: str, name: str, values: Mapping[str, str], cli_keys: Sequence[str]) -> str:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    data = read_bytes(Path(env_file).parent if env_file else Path("."), name)
    try:
        models, blocks = load(data.decode("utf-8"), schema)
        served = {key: model for key, model in models.items() if model.enabled}
        choices = read_choices(blocks, list(served)) if served else {}
    except UnicodeDecodeError:
        raise ValueError(f"{name}: not UTF-8 text") from None
    except Refused as exc:
        raise ValueError(f"{name}{f' line {exc.line}' if exc.line else ''}: {exc}") from None
    if not served:
        raise ValueError(f"{name}: every model has enabled: false, so none would be served")
    labels: dict[str, str] = {}
    for key, model in served.items():
        if labels.setdefault(model.label, key) != key:
            raise ValueError(f"{name}: models.{labels[model.label]} and models.{key} have the same label: nobody "
                             "could tell them apart")
    default = next(iter(served.values())).settings
    written = list(default)
    # The preset (SETTINGS_PRESET) gives each model what the file leaves out for it; before the check below,
    # because a stage started by a stage inherits these values too.
    for model in models.values():
        for key, value in presets.chosen(values).items():
            if key in model_keys(schema):
                model.settings.setdefault(key, value)
    refuse_other_sources(model_keys(schema), default, name, values, cli_keys)
    # A disabled model stays out of `models`, which every reader takes for the served ones.
    listed = {on: [{"id": key, "label": model.label, "settings": model.settings}
                   for key, model in models.items() if model.enabled is on] for on in (True, False)}
    resolved = {"file": name, "digest": hashlib.sha256(data).hexdigest(), "keys": model_keys(schema),
                "models": listed[True], "disabled": listed[False], "first": next(iter(models)),
                **choices,
                "descriptions": {key: model.description for key, model in models.items() if model.description}}
    lines = [f"{key}={shlex.quote(value)}" for key, value in default.items()]
    lines += [f"_AIRGAP_ENV_MODEL_KEYS={shlex.quote(' '.join(written))}",
              f"AIRGAP_MODELS={shlex.quote(json.dumps(resolved, separators=(',', ':')))}", "export AIRGAP_MODELS"]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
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
