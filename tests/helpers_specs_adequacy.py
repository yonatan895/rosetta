"""Exploration adequacy of a spec model that lists turns (tests/specs/__init__.py).

Conformance checks the code against a model only on the turns the model's configurations
list. This helper changes one rule of the model at a time and lists every change that alters
the outcome of no listed turn: a rule the exploration cannot tell from its absence, so
conformance could not catch the same slip in the code. No product code runs.

The changes: a comparison turned into its neighbour (`>=` and `>`, `==` and `!=`, `in` and
`not in`), an operand of `and`/`or` dropped, a `not` dropped, a branch never or always
taken, a term of a sum dropped, `all` for `any`, a keyword of `replace` dropped, an element of
a tuple built from starred parts dropped or a starred part reversed, a row of a table dropped
or added.

The model module defines `CONFIGS` and `runs(cfg)`, which yields (replies, outcome) per turn.

    python -m tests.helpers_specs_adequacy tests/specs/tool_loop.py --rules step,settle --tables REPLANNED
"""

from __future__ import annotations

import argparse
import ast
import copy
import sys
import types
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path
from typing import Any, NamedTuple

_NEIGHBOUR: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.GtE: ast.Gt, ast.Gt: ast.GtE, ast.LtE: ast.Lt, ast.Lt: ast.LtE, ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq, ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is,
}


class Unreached(NamedTuple):
    """One change of the model that alters no listed turn."""

    where: str  # the rule function, or the table
    change: str
    source: str  # the expression or row changed, as the model writes it


class _Site(NamedTuple):
    where: str
    change: str
    trail: tuple[tuple[str, int | None], ...]
    row: str = ""


def _sites(tree: ast.Module, rules: Collection[str], tables: Collection[str],
           rows: Mapping[str, Collection[str]]) -> list[_Site]:
    found: list[_Site] = []

    def visit(node: ast.AST, trail: tuple[tuple[str, int | None], ...], rule: str) -> None:
        if isinstance(node, ast.FunctionDef) and not rule:
            if node.name not in rules:
                return
            rule = node.name
        if rule:
            found.extend(_Site(rule, change, trail) for change in _changes(node))
        for name, value in ast.iter_fields(node):
            if isinstance(value, list):
                for index, item in enumerate(value):
                    if isinstance(item, ast.AST):
                        visit(item, (*trail, (name, index)), rule)
            elif isinstance(value, ast.AST):
                visit(value, (*trail, (name, None)), rule)

    visit(tree, (), "")
    for index, node in enumerate(tree.body):
        target = node.targets[0] if isinstance(node, ast.Assign) else getattr(node, "target", None)
        name = getattr(target, "id", "")
        if name not in tables:
            continue
        literal = _rows(getattr(node, "value", None))
        trail = (("body", index), ("value", None))
        found.extend(_Site(name, f"drop-row-{row}", trail) for row in range(len(literal.elts)))
        found.extend(_Site(name, "add-row", trail, row) for row in sorted(rows.get(name, ())))
    return found


def _rows(value: ast.AST | None) -> ast.Set | ast.Tuple | ast.List:
    """The literal that holds a table's rows: the value itself or the one argument of a call."""
    if isinstance(value, ast.Call) and value.args:
        value = value.args[0]
    if not isinstance(value, ast.Set | ast.Tuple | ast.List):
        raise TypeError("a table is a set, tuple or list literal, bare or as the one argument of a call")
    return value


def _changes(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Compare) and type(node.ops[0]) in _NEIGHBOUR:
        yield "compare"
    if isinstance(node, ast.BoolOp):
        yield from (f"drop-operand-{index}" for index in range(len(node.values)))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield "drop-not"
    if isinstance(node, ast.If | ast.IfExp):
        yield from ("never", "always")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Sub):
        yield from ("drop-left", "drop-right")
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id in ("all", "any"):
            yield "all-any"
        if node.func.id == "replace":
            yield from (f"drop-keyword-{index}" for index in range(len(node.keywords)))
    if isinstance(node, ast.Tuple) and len(node.elts) > 1 and any(isinstance(e, ast.Starred) for e in node.elts):
        for index, element in enumerate(node.elts):
            yield f"drop-element-{index}"
            if isinstance(element, ast.Starred):
                yield f"reverse-element-{index}"


def _at(tree: ast.AST, trail: tuple[tuple[str, int | None], ...]) -> tuple[ast.AST, tuple[str, int | None], Any]:
    parent, node = tree, tree
    for name, index in trail:
        parent, node = node, getattr(node, name) if index is None else getattr(node, name)[index]
    return parent, trail[-1], node


def _put(parent: ast.AST, last: tuple[str, int | None], new: ast.AST) -> None:
    name, index = last
    if index is None:
        setattr(parent, name, new)
    else:
        getattr(parent, name)[index] = new


def _changed(tree: ast.Module, site: _Site) -> tuple[ast.stmt, str]:
    """The statement of the model that holds the site, with the one change made, and the source
    text it changed."""
    (_, number), *trail = site.trail
    statement = copy.deepcopy(tree.body[number])
    if not isinstance(statement, ast.FunctionDef | ast.Assign | ast.AnnAssign):
        raise TypeError("a rule is a function of the model, a table one of its assignments")
    parent, last, node = _at(statement, tuple(trail))
    change, _, number = site.change.rpartition("-")
    index = int(number) if number.isdigit() else -1
    source = ast.unparse(node)
    if site.change == "compare":
        node.ops[0] = _NEIGHBOUR[type(node.ops[0])]()
    elif change == "drop-operand":
        rest = node.values[:index] + node.values[index + 1:]
        _put(parent, last, rest[0] if len(rest) == 1 else ast.BoolOp(node.op, rest))
    elif site.change == "drop-not":
        _put(parent, last, node.operand)
    elif site.change in ("never", "always"):
        source = ast.unparse(node.test)
        node.test = ast.Constant(site.change == "always")
    elif site.change in ("drop-left", "drop-right"):
        _put(parent, last, node.right if site.change == "drop-left" else node.left)
    elif site.change == "all-any":
        node.func.id = "any" if node.func.id == "all" else "all"
    elif change == "drop-keyword":
        del node.keywords[index]
    elif change == "drop-element":
        del node.elts[index]
    elif change == "reverse-element":
        node.elts[index].value = ast.Call(ast.Name("reversed", ast.Load()), [node.elts[index].value], [])
    elif change == "drop-row":
        source = ast.unparse(_rows(node).elts[index])
        del _rows(node).elts[index]
    else:
        source = repr(site.row)
        _rows(node).elts.append(ast.Constant(site.row))
    return ast.fix_missing_locations(statement), source


def _load(tree: ast.Module, path: Path) -> types.ModuleType:
    """The model as a module of its own: a rule changed here is not changed for another test."""
    name = "_adequacy_model"
    module = types.ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module  # dataclasses read their module's names from here
    try:
        exec(compile(tree, str(path), "exec"), module.__dict__)  # noqa: S102 - the model under test
    finally:
        del sys.modules[name]
    return module


def _alters(model: types.ModuleType, config: str, listed: frozenset[tuple[Any, Any]]) -> bool:
    """Whether the changed model lists other turns, in any order; the first new one decides."""
    seen = set()
    for turn in model.runs(model.CONFIGS[config]):
        if turn not in listed:
            return True
        seen.add(turn)
    return len(seen) != len(listed)


def unreached(path: Path, rules: Collection[str], tables: Collection[str] = (),
              rows: Mapping[str, Collection[str]] | None = None) -> tuple[int, list[Unreached]]:
    """How many single changes of the model's `rules` and `tables` were tried, and those that
    alter the outcome of no turn any configuration lists (`rows`: per table, rows to try adding).
    A change that makes the model raise counts as altering."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    model = _load(tree, path)
    listed = {name: frozenset(model.runs(cfg)) for name, cfg in model.CONFIGS.items()}
    order = sorted(listed, key=lambda name: len(listed[name]))  # a small configuration tells first
    sites = _sites(tree, rules, tables, rows or {})
    missed: list[Unreached] = []
    for site in sites:
        changed, source = _changed(tree, site)
        kept = dict(vars(model))
        try:
            exec(compile(ast.Module([changed], []), str(path), "exec"), vars(model))  # noqa: S102 - the changed rule
            for name in order:
                if _alters(model, name, listed[name]):
                    order.insert(0, order.pop(order.index(name)))  # tells the next change of the same rule first
                    break
            else:
                change = "drop-row" if site.change.startswith("drop-row-") else site.change
                missed.append(Unreached(site.where, change, source))
        except Exception:  # noqa: BLE001, S110 - a changed model may fail in any way; all of them alter it
            pass
        finally:
            vars(model).update(kept)
    return len(sites), sorted(missed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("model", type=Path)
    parser.add_argument("--rules", required=True, help="comma-separated rule functions")
    parser.add_argument("--tables", default="", help="comma-separated module-level tables")
    args = parser.parse_args(argv)
    tried, missed = unreached(args.model, args.rules.split(","), [t for t in args.tables.split(",") if t])
    print(f"{tried} changes tried, {len(missed)} alter no listed turn")
    for found in missed:
        print(f"  {found.where}: {found.change}: {found.source}")
    return 1 if missed else 0


if __name__ == "__main__":
    raise SystemExit(main())
