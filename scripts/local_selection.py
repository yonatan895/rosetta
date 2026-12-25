"""Deterministic test selection for local verification, from the repo tree and changed paths.

Rules only add tests: import closure, string references to a changed file, and context-map evidence suites.
Broad inputs escalate to T2; an unmapped src/ or scripts/ change is refused unless explicitly selected.
Dynamic dispatch is the known gap; CI's unit lane is the backstop.
"""
from __future__ import annotations

import ast
import contextlib
import dataclasses
import gc
import posixpath
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.review_tooling import SHARED_TEST_INPUTS, _match_any

SOURCE_TREES = ('src/rosetta', 'scripts', 'tests')
INTERNAL_ROOTS = ('rosetta', 'scripts', 'tests')
BROAD_PATTERNS = sorted(SHARED_TEST_INPUTS) + [
    'pyproject.toml', 'requirements*.txt', 'locks/**', 'Taskfile.yml', 'taskfiles/**', 'scripts/tools/**']
# A slow unit module; it runs only when affected.
SLOW_MODULES = ('tests/test_ingest_publish.py',)
# Spawn nested qa:local/pytest runs that collide when concurrent; never auto-selected, not even in T2.
HARNESS_TESTS = frozenset({'tests/test_local_verify.py'})
# The agents VM's process models: test modules the unit lane does not collect (scripts/agent_models.py runs them).
MODEL_PREFIX = 'specs_agent_'
GUARDED_PATTERNS = ['src/**', 'scripts/**']
CONTEXT_MAP = 'docs/agent-workflow.md'
_LINK = re.compile(r'\]\(([^)#\s]+)')


def module_name(path: str) -> str | None:
    pure = PurePosixPath(path)
    if pure.suffix != '.py' or not any(path.startswith(tree + '/') for tree in SOURCE_TREES):
        return None
    parts = list(pure.with_suffix('').parts)
    if parts[0] == 'src':
        parts = parts[1:]
    if parts[-1] == '__init__':
        parts = parts[:-1]
    return '.'.join(parts)


def is_test_module(path: str) -> bool:
    name = PurePosixPath(path).name
    return path.startswith('tests/') and path.count('/') == 1 and (
        name.startswith(('test_', MODEL_PREFIX)) or name.endswith('_test.py')) and name.endswith('.py')


@dataclasses.dataclass(frozen=True)
class Graph:
    paths: dict[str, str]                  # module name -> repo path
    importers: dict[str, frozenset[str]]   # module name -> internal modules importing it
    strings: dict[str, str]                # module name -> its string literals, joined by newlines
    evidence: dict[str, frozenset[str]]    # boundary path -> context-map evidence test paths
    # Answers kept for the next changed path: a widely imported module asks for most of them.
    _closures: dict[str, frozenset[str]] = dataclasses.field(default_factory=dict, repr=False, compare=False)
    _naming: dict[str, frozenset[str]] = dataclasses.field(default_factory=dict, repr=False, compare=False)

    def closure(self, module: str) -> frozenset[str]:
        """The module and every internal module whose imports reach it."""
        if module not in self._closures:
            seen, stack = {module}, [module]
            while stack:
                for importer in self.importers.get(stack.pop(), ()):
                    if importer not in seen:
                        seen.add(importer)
                        stack.append(importer)
            self._closures[module] = frozenset(seen)
        return self._closures[module]

    def naming(self, path: str) -> frozenset[str]:
        """Modules with a string literal that names the file."""
        if path not in self._naming:
            words = [(word, re.compile(r'(?<![\w.-])' + re.escape(word) + r'(?![\w])')) for word in _words(path)]
            self._naming[path] = frozenset(
                module for module, text in self.strings.items()
                if any(word in text and pattern.search(text) for word, pattern in words))
        return self._naming[path]

    def tests_of(self, modules: Iterable[str]) -> set[str]:
        return {self.paths[m] for m in modules if m in self.paths and is_test_module(self.paths[m])}


def _imports(name: str, is_package: bool, nodes: list[ast.AST]) -> set[str]:
    found: set[str] = set()
    package = name if is_package else name.rpartition('.')[0]
    for node in nodes:
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ''
            if node.level:
                anchor = package.split('.') if package else []
                anchor = anchor[:len(anchor) - (node.level - 1)] if node.level > 1 else anchor
                base = '.'.join([*anchor, *([base] if base else [])])
            targets = [base] + [f'{base}.{alias.name}' for alias in node.names if base]
        else:
            continue
        for target in targets:
            parts = target.split('.')
            if parts and parts[0] in INTERNAL_ROOTS:
                found.update('.'.join(parts[:i]) for i in range(1, len(parts) + 1))
    found.discard(name)
    return found


def _context_evidence(root: Path) -> dict[str, frozenset[str]]:
    text = (root / CONTEXT_MAP).read_text(encoding='utf-8')
    table = text.split('<!-- context-map:start -->', 1)[1].split('<!-- context-map:end -->', 1)[0]
    mapping: dict[str, set[str]] = defaultdict(set)
    for row in table.splitlines():
        cells = row.split('|')
        if len(cells) < 6 or cells[1].strip() in ('Contract', '') or set(cells[1].strip()) <= {'-'}:
            continue

        def targets(cell: str) -> set[str]:
            return {posixpath.normpath(posixpath.join('docs', link)) for link in _LINK.findall(cell)}

        tests = {t for t in targets(cells[4]) if is_test_module(t)}
        for boundary in targets(cells[3]):
            mapping[boundary].update(tests)
    return {k: frozenset(v) for k, v in mapping.items()}


@contextlib.contextmanager
def uncollected() -> Iterator[None]:
    """No garbage collection meanwhile: syntax trees are millions of live objects, which it only rescans."""
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


@uncollected()
def build_graph(root: Path = ROOT) -> Graph:
    paths: dict[str, str] = {}
    importers: dict[str, set[str]] = defaultdict(set)
    strings: dict[str, str] = {}
    for tree_dir in SOURCE_TREES:
        for file in sorted((root / tree_dir).rglob('*.py')):
            rel = file.relative_to(root).as_posix()
            if '__pycache__' in rel:
                continue
            name = module_name(rel)
            if name is None:
                continue
            try:
                tree = ast.parse(file.read_text(encoding='utf-8'), filename=rel)
            except (SyntaxError, UnicodeDecodeError):
                tree = ast.Module(body=[], type_ignores=[])
            paths[name] = rel
            nodes = list(ast.walk(tree))
            for target in _imports(name, file.name == '__init__.py', nodes):
                importers[target].add(name)
            strings[name] = '\n'.join(sorted({n.value for n in nodes
                                              if isinstance(n, ast.Constant) and isinstance(n.value, str)}))
    return Graph(paths, {k: frozenset(v) for k, v in importers.items()}, strings, _context_evidence(root))


def _words(path: str) -> list[str]:
    """The names a literal can call the file by: its path, its module, its base name where that is telling."""
    words = [path]
    name = module_name(path)
    if name:
        words.append(name)
    base = PurePosixPath(path).name
    if (path.startswith('scripts/') or not path.endswith('.py')) and base != '__init__.py':
        words.append(base)
    return words


def tests_for(graph: Graph, path: str) -> set[str]:
    """Test module paths that exercise `path` under the static rules."""
    name = module_name(path)
    affected = graph.closure(name) if name else frozenset()
    modules = set(affected)
    for file in {path, *(graph.paths[m] for m in affected if m in graph.paths)}:
        for module in graph.naming(file):
            modules |= graph.closure(module)
    return graph.tests_of(modules) | graph.evidence.get(path, frozenset())


@dataclasses.dataclass(frozen=True)
class Selection:
    tier: str                         # 'T1' or 'T2'
    tests: tuple[str, ...]            # sorted test module paths to run
    reasons: dict[str, tuple[str, ...]]  # test path -> changed paths that selected it
    broad: tuple[str, ...]            # changed paths that escalated to T2
    unmapped: tuple[str, ...]         # guarded changed paths no rule maps
    harness: tuple[str, ...] = ()     # changed paths mapped only to HARNESS_TESTS

    def as_record(self) -> dict:
        return {'tier': self.tier, 'tests': list(self.tests), 'broad': list(self.broad),
                'unmapped': list(self.unmapped), 'harness': list(self.harness),
                'reasons': {k: list(v) for k, v in self.reasons.items()}}


def all_unit_modules(root: Path = ROOT) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in (root / 'tests').glob('*.py')
                  if is_test_module(p.relative_to(root).as_posix()))


def select(changed: list[str], *, root: Path = ROOT, graph: Graph | None = None,
           force_t2: bool = False) -> Selection:
    graph = graph or build_graph(root)
    reasons: dict[str, set[str]] = defaultdict(set)
    broad, unmapped, harness = [], [], []
    for path in sorted(set(changed)):
        if _match_any(path, BROAD_PATTERNS):
            broad.append(path)
            continue
        hits = tests_for(graph, path)
        for test in hits:
            reasons[test].add(path)
        if hits and hits <= HARNESS_TESTS:
            harness.append(path)
        if not hits and (root / path).exists() and _match_any(path, GUARDED_PATTERNS):
            unmapped.append(path)
    tier = 'T2' if broad or force_t2 else 'T1'
    tests = set(reasons) - HARNESS_TESTS
    if tier == 'T2':
        tests |= {t for t in all_unit_modules(root) if t not in SLOW_MODULES and t not in HARNESS_TESTS}
    return Selection(tier, tuple(sorted(tests)),
                     {k: tuple(sorted(v)) for k, v in sorted(reasons.items()) if k not in HARNESS_TESTS},
                     tuple(broad), tuple(unmapped), tuple(harness))
