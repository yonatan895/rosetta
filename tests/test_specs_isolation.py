"""AST-enforced import isolation for executable specs under tests/specs/.

Abstract state-machine models and `tests/specs/checker.py` must stay independent
of `rosetta.*`, `src.*`, `scripts.*`, non-spec `tests.*`, and dynamic loaders so
models cannot silently share product logic and become tautologies. Only the
explicitly listed conformance harnesses may cross that boundary.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPECS_DIR = ROOT / "tests" / "specs"

# Explicit conformance harnesses allowed to import product modules.
# Every entry must exist under tests/specs/, end with conformance.py, and define
# no abstract-model markers (spec, BROKEN, CONFIGS).
CONFORMANCE_HARNESSES: frozenset[str] = frozenset({
    "agents_conformance.py",
    "completion_conformance.py",
    "conformance.py",
    "gap_import_conformance.py",
    "tool_loop_conformance.py",
})

# Explicit allowlist for closed public vocabularies imported from `rosetta.*`,
# keyed by specs-relative POSIX path -> frozenset of (module, symbol) pairs.
# Empty on main: all abstract models and checker.py are fully isolated.
ALLOWED_ROSETTA_IMPORTS: dict[str, frozenset[tuple[str, str]]] = {}

_MODEL_MARKERS = frozenset({"spec", "BROKEN", "CONFIGS"})
_DYNAMIC_MODULES = frozenset({"importlib", "builtins", "runpy", "pkgutil", "pydoc"})
_DYNAMIC_NAMES = frozenset({"__import__", "exec", "eval", "compile"})
_FORBIDDEN_REPO_ROOTS = frozenset({"src", "scripts"})


def _is_harness_name(rel: str) -> bool:
    name = Path(rel).name
    return name == "conformance.py" or name.endswith("_conformance.py")


def _top_level_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _validate_harnesses(specs_dir: Path, harnesses: frozenset[str]) -> list[str]:
    errors: list[str] = []
    for rel in sorted(harnesses):
        path = specs_dir / rel
        if not path.is_file():
            errors.append(f"{rel}: stale conformance-harness exemption (file missing)")
            continue
        if not _is_harness_name(rel):
            errors.append(f"{rel}: exempted path is not named *conformance.py")
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        markers = sorted(_top_level_names(tree) & _MODEL_MARKERS)
        if markers:
            errors.append(f"{rel}: exempted file defines abstract-model markers {markers}")
    return errors


def _harness_stems(harnesses: frozenset[str]) -> frozenset[str]:
    return frozenset(Path(rel).stem for rel in harnesses)


def _specs_submod(name: str) -> str | None:
    if not name.startswith("tests.specs."):
        return None
    return name.removeprefix("tests.specs.").split(".", 1)[0]


def _check_tests_target(
    rel: str,
    line: int,
    target: str,
    *,
    harness_stems: frozenset[str],
) -> str | None:
    if target == "tests.specs":
        return None
    sub = _specs_submod(target)
    if sub is not None:
        if sub in harness_stems:
            return f"{rel}:{line}: importing conformance harness is forbidden: {target}"
        return None
    return f"{rel}:{line}: importing outside tests.specs is forbidden: {target}"


def _scan_source(
    source: str,
    rel: str,
    *,
    allowlist: dict[str, frozenset[tuple[str, str]]],
    harnesses: frozenset[str],
) -> list[str]:
    tree = ast.parse(source, filename=rel)
    allowed = allowlist.get(rel, frozenset())
    harness_stems = _harness_stems(harnesses)
    violations: list[str] = []

    for node in ast.walk(tree):
        line = getattr(node, "lineno", 0)
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top == "rosetta":
                    violations.append(f"{rel}:{line}: bare import of rosetta is forbidden: {alias.name}")
                elif top in _FORBIDDEN_REPO_ROOTS:
                    violations.append(f"{rel}:{line}: importing repository root {top} is forbidden: {alias.name}")
                elif top in _DYNAMIC_MODULES:
                    violations.append(f"{rel}:{line}: dynamic loader module {top} is forbidden: {alias.name}")
                elif top == "tests":
                    err = _check_tests_target(rel, line, alias.name, harness_stems=harness_stems)
                    if err is not None:
                        violations.append(err)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            top = mod.split(".", 1)[0]
            for alias in node.names:
                if alias.name in _DYNAMIC_NAMES:
                    violations.append(f"{rel}:{line}: importing dynamic helper {alias.name} is forbidden")
            if node.level == 0:
                if top == "rosetta":
                    for alias in node.names:
                        if alias.name == "*":
                            violations.append(f"{rel}:{line}: wildcard import from {mod} is forbidden")
                        elif (mod, alias.name) not in allowed:
                            violations.append(f"{rel}:{line}: import from {mod} is forbidden: {alias.name}")
                elif top in _FORBIDDEN_REPO_ROOTS:
                    violations.append(f"{rel}:{line}: importing repository root {top} is forbidden: {mod}")
                elif top in _DYNAMIC_MODULES:
                    violations.append(f"{rel}:{line}: dynamic loader module {top} is forbidden: {mod}")
                elif top == "sys":
                    for alias in node.names:
                        if alias.name in ("modules", "*"):
                            violations.append(f"{rel}:{line}: importing sys.{alias.name} is forbidden")
                elif mod == "tests":
                    for alias in node.names:
                        if alias.name != "specs":
                            violations.append(
                                f"{rel}:{line}: importing outside tests.specs is forbidden: tests.{alias.name}"
                            )
                elif mod == "tests.specs":
                    for alias in node.names:
                        if alias.name == "*" or alias.name in harness_stems:
                            violations.append(
                                f"{rel}:{line}: importing conformance harness from tests.specs is forbidden: {alias.name}"
                            )
                elif top == "tests":
                    err = _check_tests_target(rel, line, mod, harness_stems=harness_stems)
                    if err is not None:
                        violations.append(err)
            elif node.level == 1:
                if not mod:
                    for alias in node.names:
                        if alias.name == "*" or alias.name in harness_stems:
                            violations.append(
                                f"{rel}:{line}: relative import of conformance harness is forbidden: {alias.name}"
                            )
                elif mod.split(".", 1)[0] in harness_stems:
                    violations.append(f"{rel}:{line}: relative import of conformance harness is forbidden: .{mod}")
            else:
                violations.append(f"{rel}:{line}: parent-relative import is forbidden in specs")
        elif isinstance(node, ast.Name) and node.id in _DYNAMIC_NAMES:
            violations.append(f"{rel}:{line}: dynamic helper {node.id} is forbidden")
        elif isinstance(node, ast.Attribute) and node.attr in (_DYNAMIC_NAMES | {"modules"}):
            violations.append(f"{rel}:{line}: dynamic attribute .{node.attr} is forbidden")
        elif isinstance(node, ast.Call) and (
            (isinstance(node.func, ast.Name) and node.func.id == "getattr")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "getattr")
        ):
            for arg in node.args[1:2]:
                if isinstance(arg, ast.Constant) and arg.value in (_DYNAMIC_NAMES | {"modules"}):
                    violations.append(f"{rel}:{line}: dynamic lookup via getattr(..., {arg.value!r}) is forbidden")
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.slice, ast.Constant)
            and node.slice.value in _DYNAMIC_NAMES
        ):
            violations.append(f"{rel}:{line}: dynamic lookup via [{node.slice.value!r}] is forbidden")

    return violations


def _scan_specs_dir(
    specs_dir: Path,
    *,
    harnesses: frozenset[str],
    allowlist: dict[str, frozenset[tuple[str, str]]],
) -> tuple[list[str], list[str]]:
    scanned: list[str] = []
    violations: list[str] = []
    for path in sorted(specs_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(specs_dir).as_posix()
        if rel in harnesses:
            continue
        scanned.append(rel)
        violations.extend(
            _scan_source(
                path.read_text(encoding="utf-8"),
                rel,
                allowlist=allowlist,
                harnesses=harnesses,
            )
        )
    stale_allow = sorted(set(allowlist) - set(scanned))
    for rel in stale_allow:
        violations.append(f"{rel}: stale ALLOWED_ROSETTA_IMPORTS entry")
    return scanned, violations


def test_conformance_harness_exemptions_are_valid_and_exclude_abstract_models() -> None:
    assert _validate_harnesses(SPECS_DIR, CONFORMANCE_HARNESSES) == []
    assert ALLOWED_ROSETTA_IMPORTS == {}


def test_spec_models_and_checker_are_isolated_from_rosetta() -> None:
    scanned, violations = _scan_specs_dir(
        SPECS_DIR,
        harnesses=CONFORMANCE_HARNESSES,
        allowlist=ALLOWED_ROSETTA_IMPORTS,
    )
    assert {"__init__.py", "checker.py"} <= set(scanned)
    model_files = [
        rel
        for rel in scanned
        if _top_level_names(ast.parse((SPECS_DIR / rel).read_text(encoding="utf-8"))) & _MODEL_MARKERS
    ]
    assert len(model_files) >= 9
    assert violations == [], "\n".join(violations)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param("import rosetta.config\n", "bare import of rosetta", id="bare-rosetta-import"),
        pytest.param(
            "def f():\n    from rosetta.config import Settings\n",
            "import from rosetta.config is forbidden: Settings",
            id="local-from-rosetta",
        ),
        pytest.param("from rosetta.config import *\n", "wildcard import from rosetta.config", id="wildcard-rosetta"),
        pytest.param("import src.rosetta.config\n", "repository root src is forbidden", id="import-src-rosetta"),
        pytest.param(
            "from src.rosetta.config import Settings\n",
            "repository root src is forbidden",
            id="from-src-rosetta",
        ),
        pytest.param(
            "from scripts.local_verify import CI_LINT_SCRIPTS\n",
            "repository root scripts is forbidden",
            id="from-scripts",
        ),
        pytest.param("import tests.fakes\n", "outside tests.specs is forbidden", id="import-tests-fakes"),
        pytest.param("from tests import fakes\n", "outside tests.specs is forbidden", id="from-tests-fakes"),
        pytest.param(
            "from tests.fakes import QdrantFake\n",
            "outside tests.specs is forbidden",
            id="from-tests-fakes-symbol",
        ),
        pytest.param("import importlib\n", "dynamic loader module importlib is forbidden", id="import-importlib"),
        pytest.param(
            "from importlib import import_module\n",
            "dynamic loader module importlib is forbidden",
            id="from-importlib",
        ),
        pytest.param("import builtins\n", "dynamic loader module builtins is forbidden", id="import-builtins"),
        pytest.param(
            'from builtins import __import__ as imp\nimp("rosetta.config", fromlist=["Settings"])\n',
            "importing dynamic helper __import__ is forbidden",
            id="from-builtins-import-alias",
        ),
        pytest.param(
            'from builtins import exec as e\ne("import rosetta")\n',
            "importing dynamic helper exec is forbidden",
            id="from-builtins-exec-alias",
        ),
        pytest.param("import runpy\n", "dynamic loader module runpy is forbidden", id="import-runpy"),
        pytest.param("from pydoc import locate\n", "dynamic loader module pydoc is forbidden", id="from-pydoc"),
        pytest.param(
            'import sys\nsys.modules["rosetta.config"]\n',
            "dynamic attribute .modules is forbidden",
            id="sys-modules-attr",
        ),
        pytest.param("from sys import modules\n", "importing sys.modules is forbidden", id="from-sys-modules"),
        pytest.param('__import__("rosetta.config")\n', "dynamic helper __import__ is forbidden", id="dunder-import"),
        pytest.param("f = exec\n", "dynamic helper exec is forbidden", id="alias-exec-name"),
        pytest.param('builtins.__import__("rosetta")\n', "dynamic attribute .__import__", id="attr-dunder-import"),
        pytest.param('builtins.eval("1")\n', "dynamic attribute .eval", id="attr-eval"),
        pytest.param('getattr(builtins, "__import__")\n', "via getattr(", id="getattr-dunder-import"),
        pytest.param('ns["eval"]\n', "dynamic lookup via ['eval']", id="subscript-eval"),
        pytest.param("import tests.specs.conformance\n", "conformance harness is forbidden", id="import-harness"),
        pytest.param(
            "from tests.specs import conformance\n",
            "conformance harness from tests.specs",
            id="from-specs-harness",
        ),
        pytest.param(
            "from tests.specs.completion_conformance import Storage\n",
            "conformance harness is forbidden",
            id="from-harness-module",
        ),
        pytest.param("from . import conformance\n", "relative import of conformance harness", id="rel-harness"),
        pytest.param(
            "from .conformance import Storage\n",
            "relative import of conformance harness",
            id="rel-harness-module",
        ),
        pytest.param("from .. import fakes\n", "parent-relative import", id="parent-relative-escape"),
    ],
)
def test_isolation_scanner_rejects_forbidden_imports_and_bypasses(source: str, expected: str) -> None:
    violations = _scan_source(
        source,
        "synthetic_model.py",
        allowlist={},
        harnesses=CONFORMANCE_HARNESSES,
    )
    assert violations and any(expected in v for v in violations), violations


def test_isolation_allowlist_permits_only_explicitly_named_symbols(tmp_path: Path) -> None:
    allowlist = {"model.py": frozenset({("rosetta.vocab", "ALLOWED_CONST")})}
    assert _scan_source(
        "from rosetta.vocab import ALLOWED_CONST\n",
        "model.py",
        allowlist=allowlist,
        harnesses=CONFORMANCE_HARNESSES,
    ) == []
    extra = _scan_source(
        "from rosetta.vocab import ALLOWED_CONST, helper\n",
        "model.py",
        allowlist=allowlist,
        harnesses=CONFORMANCE_HARNESSES,
    )
    assert len(extra) == 1 and "helper" in extra[0]
    wildcard = _scan_source(
        "from rosetta.vocab import *\n",
        "model.py",
        allowlist=allowlist,
        harnesses=CONFORMANCE_HARNESSES,
    )
    assert len(wildcard) == 1 and "wildcard" in wildcard[0]
    bare = _scan_source(
        "import rosetta.vocab\n",
        "model.py",
        allowlist=allowlist,
        harnesses=CONFORMANCE_HARNESSES,
    )
    assert len(bare) == 1 and "bare import" in bare[0]
    (tmp_path / "model.py").write_text("x = 1\n", encoding="utf-8")
    _, stale = _scan_specs_dir(
        tmp_path,
        harnesses=frozenset(),
        allowlist={"ghost.py": frozenset({("rosetta.vocab", "ALLOWED_CONST")})},
    )
    assert stale == ["ghost.py: stale ALLOWED_ROSETTA_IMPORTS entry"]


def test_harness_validation_rejects_stale_and_model_exemptions(tmp_path: Path) -> None:
    (tmp_path / "publication.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "fake_conformance.py").write_text("def spec(cfg):\n    return cfg\n", encoding="utf-8")
    errors = _validate_harnesses(
        tmp_path,
        frozenset({"missing_conformance.py", "publication.py", "fake_conformance.py"}),
    )
    assert any("missing_conformance.py: stale" in e for e in errors), errors
    assert any("publication.py: exempted path is not named" in e for e in errors), errors
    assert any("fake_conformance.py: exempted file defines abstract-model markers" in e for e in errors), errors
