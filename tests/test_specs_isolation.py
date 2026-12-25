"""The models and `checker.py` share nothing with the code they judge (tests/specs/__init__.py):
they import the standard modules listed here and one another, so no model can repeat the product's
own logic. Only a harness, a file named *conformance.py, crosses that line."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SPECS = Path(__file__).resolve().parent / "specs"
STANDARD = {"__future__", "collections", "collections.abc", "dataclasses", "itertools", "time", "typing"}
LOADERS = {"__builtins__", "__import__", "compile", "eval", "exec"}


def _is_harness(module: str) -> bool:
    return module.endswith("conformance")


def _foreign(source: str) -> list[str]:
    """What a model names beside the listed modules and the other models."""
    named = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            named += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module not in STANDARD:
            named += [f"{'.' * node.level}{node.module or ''}.{alias.name}" for alias in node.names]
        else:  # as a name, an attribute or a key
            named += LOADERS & {getattr(node, part, None) for part in ("id", "attr", "value")}

    def allowed(name: str) -> bool:
        package, _, rest = name.partition("tests.specs.")
        return name in STANDARD or not package and rest[:1] not in ("", "*") and not _is_harness(rest.split(".")[0])

    return [name for name in named if not allowed(name)]


def test_the_models_and_the_checker_name_nothing_of_what_they_judge() -> None:
    foreign = {p.stem: _foreign(p.read_text()) for p in SPECS.rglob("*.py") if not _is_harness(p.stem)}
    assert {"checker", "publication", "doc_completion", "gap_import", "tool_loop"} <= set(foreign)
    assert {name: found for name, found in foreign.items() if found} == {}


def test_no_harness_holds_a_model() -> None:
    for path in SPECS.rglob("*conformance.py"):
        body = ast.parse(path.read_text()).body
        top = {getattr(node, "name", "") for node in body} | {
            name.id for node in body if isinstance(node, (ast.Assign, ast.AnnAssign))
            for name in ast.walk(node) if isinstance(name, ast.Name)}
        assert not top & {"spec", "BROKEN", "CONFIGS"}, path.name


@pytest.mark.parametrize("source", [
    "import rosetta.config", "def f():\n    from rosetta.config import Settings", "from scripts import runbook",
    "import importlib", "from sys import modules", "__import__('rosetta')", "vars(typing)['__builtins__']", "from tests import fakes",
    "from tests.specs import conformance", "from tests.specs.completion_conformance import World", "from .. import fakes",
])
def test_the_scan_sees_each_way_out(source: str) -> None:
    assert _foreign(source)
