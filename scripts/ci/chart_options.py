#!/usr/bin/env python3
"""Every object the charts can render, with every option on, put to a real API server.

  chart_options.py coverage           render the option sets, prove they reach every branch; no cluster
  chart_options.py admit NAMESPACE    the same, then submit every object to the current cluster

An option set is scripts/ci/chart-options/common.airgap plus one other file there, in the
operator's airgap.env form. Each set runs the operator's own deploy, ingest and generations
scripts in their dry-run, on a copy of this tree with no cluster credentials, so the objects
are the ones a site applies (the Qdrant release included).

Coverage is read from the output: a second run uses a chart copy that carries a comment line at
the start of every template branch that emits something (if, else, with, range). A branch whose
comment reaches no submitted object, or a template file with no submitted object, fails. So does
an object that differs, marks aside, between the two runs. No list of options is kept: a new
optional template or field fails here until a set switches it on.

admit makes NAMESPACE (refused when it exists), with the restricted pod security standard, and
removes it. Every object is a server dry run with strict field validation, where a warning is a
refusal too: once in the empty namespace, then again over the installed objects of the first set
(created for real under a quota of no pods), where a changed immutable field is refused.
Standard library only."""
from __future__ import annotations

import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SETS = Path("scripts/ci/chart-options")
TEMPLATES = Path("charts/rosetta/templates")
# Schemas the repository has for kinds a plain Kubernetes server does not serve.
STAND_IN_CRDS = Path("scripts/openwebui/kind-platform.yaml")
# Kinds with neither: named and counted in the output. Any other unserved kind is a failure.
NO_SCHEMA = {("monitoring.coreos.com/v1", "ServiceMonitor")}
MARK = "# chart-branch "


def fail(message: str) -> None:
    raise SystemExit(f"chart-options: FAIL: {message}")


# --- the branches of a template -----------------------------------------------------------

ACTION = re.compile(r'\{\{-?\s*/\*.*?\*/\s*-?\}\}|\{\{(?:"(?:\\.|[^"\\])*"|`[^`]*`|[^"`}]|\}(?!\}))*\}\}', re.DOTALL)
OPENS = ("if", "with", "range", "define", "block")
SEPARATOR = re.compile(r"\s*^---[ \t]*$", re.MULTILINE)
SILENT = re.compile(r"(?:/\*|end\b|else\b|if\b|with\b|range\b|define\b|block\b|fail\b|\$\w*\s*(?:,\s*\$\w+\s*)?:?=)")
# In a helper file: a list item, a (quoted) key or a flow value, and the actions that can render one.
ENTRY = re.compile(r"""(?m)^\s*(?:-(?:\s|$)|[{\[]|(["']?)[\w./-]+\1\s*:(?:\s|$))""")
BLOCK = re.compile(r"\b(?:toYaml|toJson|n?indent|tpl)\b")


@dataclass
class Branch:
    where: str
    header: str
    start: int
    parent: Branch | None = None
    end: int = 0
    output: str = ""  # what it emits, an action as "x"
    marked: bool = True


def branches(name: str, text: str) -> list[Branch]:
    """The branches that emit something. In a helper file a branch that only answers a condition
    ("true"), gives part of a value or passes on another helper's text is returned unmarked, to be
    reported: a mark there would turn an empty text, which is a condition's "no", into a "yes"."""
    found: list[Branch] = []
    stack: list[Branch | None] = []
    for action in ACTION.finditer(text):
        body = action.group()[2:-2].strip("- \t\r\n")
        word = body.split(None, 1)[0] if body else ""
        if word in ("else", "end"):
            if not stack:
                fail(f"{name}: cannot read the template's blocks")
            opened = stack.pop()
            if opened:
                opened.end = action.start()
        if word in OPENS or word == "else":
            line, column = text.count("\n", 0, action.start()) + 1, action.start() - text.rfind("\n", 0, action.start())
            branch = None if word in ("define", "block") else Branch(
                f"{name}:{line}:{column}", action.group(), action.end(), next((b for b in reversed(stack) if b), None))
            stack.append(branch)
            if branch:
                found.append(branch)
    if stack:
        fail(f"{name}: cannot read the template's blocks")

    def shown(action: re.Match[str]) -> str:
        body = action.group()[2:].lstrip("- \t\r\n")
        return "" if SILENT.match(body) else "\n- x\n" if BLOCK.search(body) else "x"

    for branch in found:
        branch.output = ACTION.sub(shown, text[branch.start:branch.end]).strip()
        branch.marked = not name.startswith("_") or bool(ENTRY.search(branch.output))
    return [branch for branch in found if branch.output]


def mark(name: str, text: str) -> tuple[str, list[Branch]]:
    """The template with one comment line at the start of each branch, indented as what follows."""
    found = branches(name, text)
    for branch in reversed([branch for branch in found if branch.marked]):
        # Helm drops comments before a separator, so a branch that opens a document is marked inside it.
        opening = SEPARATOR.match(text, branch.start)
        at = opening.end() if opening else branch.start
        rest, *following = text[at:].split("\n")
        line = next((line for line in following if line.strip()), "")
        if rest.strip():  # a value inside a line goes below its mark, indented as a continuation
            line = text[text.rfind("\n", 0, at) + 1:at]
        indent = line[:len(line) - len(line.lstrip())] + ("    " if rest.strip() else "")
        text = f"{text[:at]}\n{indent}{MARK}{branch.where}" + (f" +\n{indent}" if rest.strip() else "") + text[at:]
    return text, found


def unmarked_lines(item: Object) -> tuple[str, ...]:
    """What an object says without the marks (" +" ends one that split a line); blank lines say nothing."""
    text = re.sub(rf"(?:\n[ \t]*)?{MARK}\S+(?: \+\n[ \t]*)?", "", item.text)
    return tuple(line.rstrip() for line in text.split("\n") if line.strip())


# --- the operator's render ----------------------------------------------------------------

@dataclass
class Object:
    api: str
    kind: str
    name: str
    source: str
    text: str
    release: bool  # part of a Helm release; else applied by the ingest or generations script
    sets: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        return f"{self.kind}/{self.name} ({self.source}; option set {', '.join(self.sets)})"


def objects(path: Path, option_set: str, release: bool) -> Iterator[Object]:
    for document in re.split(r"(?m)^---[ \t]*$", path.read_text(encoding="utf-8")):
        if not re.search(r"(?m)^\s*[^\s#]", document):
            continue
        api, kind = (re.search(rf"(?m)^{key}: *[\"']?([^\s\"']+)", document) for key in ("apiVersion", "kind"))
        name = re.search(r"(?m)^metadata:\n(?:(?: .*)?\n)*?  name: *[\"']?([^\s\"']+)", document)
        source = re.search(r"(?m)^# Source: (\S+)", document)
        if not (api and kind and name and source):
            fail(f"option set {option_set}: {path.name} holds a document that is no named object")
        else:
            yield Object(api[1], kind[1], name[1], source[1], document, release, [option_set])


def option_sets() -> list[str]:
    names = sorted(path.stem for path in (ROOT / SETS).glob("*.airgap") if path.stem != "common")
    if not names:
        fail(f"no option set in {SETS}")
    return names


def decompiler_profile(folder: Path) -> str:
    """A profile that changes nothing, sealed for the engine of this tree: a kept file would be refused with the next engine. Gives its digest."""
    source = ROOT / "src/rosetta/decompiler/profile.py"
    one = runpy.run_path(str(source))
    none = "0" * 64
    data: bytes = one["written"]({
        "format": one["FORMAT"], "version": "options", "engine": source.with_name("ENGINE").read_text(encoding="ascii").strip(), "files": {}, "base": {}, "settings": {},
        "record": {"against": None, "built": {}, "functions": 0, "programs": 0, "lost": 0, "gained_wrong": 0, "set": none, "table": none,
                   "now": {one[name]: 0 for name in ("RIGHT", "UNSURE", "MARKED", "WRONG")}}})
    (folder / "decompiler-profile-options.json").write_bytes(data)
    return str(one["read"](data)["digest"])


def render(tree: Path, option_set: str, namespace: str) -> list[Object]:
    """One set through the operator's scripts, as at a site; none of them can reach a cluster."""
    values = "\n".join((tree / SETS / f"{name}.airgap").read_text(encoding="utf-8") for name in ("common", option_set))
    operator_file = tree / SETS / "airgap.env"
    values = re.sub(r"(?m)^DECOMPILER_PROFILE=made$", lambda _: f"DECOMPILER_PROFILE={decompiler_profile(tree / SETS)}", values)
    operator_file.write_text(values, encoding="utf-8")
    environment = {"PATH": os.environ["PATH"], "HOME": str(tree), "KUBECONFIG": "/dev/null", "AIRGAP_DRYRUN": "1",
                   "AIRGAP_ENV": str(operator_file), "NAMESPACE": namespace,
                   # The deploy reads the namespace service CA from the cluster; the dry run takes a file.
                   "ROUTE_DESTINATION_CA_FILE": "charts/rosetta/ci/openwebui-route-ca.pem"}
    stages: list[tuple[list[str], list[str]]] = [(["deploy.sh"], ["agent-rendered.yaml", "qdrant-rendered.yaml"])]
    if re.search(r"(?m)^CORPUS_PVC=.", values):
        stages += [(["ingest.sh"], ["ingest-rendered.yaml", "ingest-work-rendered.yaml"]),
                   (["generations.sh", "list"], ["generations-rendered.yaml"])]
    rendered: list[Object] = []
    for (script, *arguments), files in stages:
        done = subprocess.run(["sh", f"scripts/airgap/{script}", *arguments], cwd=tree, env=environment,
                              capture_output=True, text=True, check=False)
        if done.returncode:
            fail(f"option set {option_set}: {script} refused it ({tree.parent.name} chart):\n{(done.stdout + done.stderr)[-3000:]}")
        for name in files:
            rendered += objects(tree / "dist" / name, option_set, script == "deploy.sh")
    return rendered


def copy_tree(tree: Path) -> Path:
    tree.mkdir(parents=True)
    for name in ("charts", "scripts"):
        shutil.copytree(ROOT / name, tree / name)
    for name in ("deploy", "src", "images.txt"):  # read only
        (tree / name).symlink_to(ROOT / name)
    return tree


def rendered_sets(namespace: str) -> list[Object]:
    """Every object of every set, after the proof that together they reach the whole chart."""
    expected: list[Branch] = []
    unmarked: list[Branch] = []
    files: set[str] = set()
    kinds: set[str] = set()
    names = option_sets()
    with tempfile.TemporaryDirectory(prefix="chart-options-") as scratch:
        plain, marked = ([copy_tree(Path(scratch) / copy / name) for name in names] for copy in ("plain", "marked"))
        for path in sorted((ROOT / TEMPLATES).rglob("*")):
            if path.suffix not in (".yaml", ".yml", ".tpl"):
                continue
            name = path.relative_to(ROOT / TEMPLATES).as_posix()
            text, found = mark(name, path.read_text(encoding="utf-8"))
            for tree in marked:
                (tree / TEMPLATES / name).write_text(text, encoding="utf-8")
            expected += [branch for branch in found if branch.marked]
            unmarked += [branch for branch in found if not branch.marked]
            if not path.name.startswith("_"):
                files.add(f"rosetta/templates/{name}")
                kinds |= set(re.findall(r"(?m)^kind: *(\w+)", text))
        with ThreadPoolExecutor(4) as pool:
            runs = [[pool.submit(render, tree, name, namespace) for tree, name in zip(trees, names, strict=True)]
                    for trees in (plain, marked)]
            submitted, reached = ([item for run in batch for item in run.result()] for batch in runs)
    # The marks may not change a render, or the marked copy proves what no server is given. The Qdrant
    # chart holds no marks and makes a random key in each render.
    plain_text, marked_text = ({(str(item), unmarked_lines(item)) for item in items if not item.source.startswith("qdrant/")}
                               for items in (submitted, reached))
    changed = sorted({f"{item} changes with the marks in" for item, _ in plain_text ^ marked_text})
    marks = {mark for item in reached for mark in re.findall(rf"{MARK}(\S+)", item.text)}
    sources = {item.source for item in reached}
    for branch in reversed(expected):  # an inner branch shows the one around it
        if branch.where in marks and branch.parent:
            marks.add(branch.parent.where)
    missing = [f"{b.where} {b.header}" for b in expected if b.where not in marks] + sorted(files - sources)
    if changed or missing:
        fail("no option set reaches these parts of the chart, so no server has seen what they render; switch "
             f"them on in a file of {SETS} (or, where the marks change an object, test a value and not the text "
             "of a helper that emits lines):\n  " + "\n  ".join(changed + missing))
    own = {item.kind for item in submitted if item.source in files}
    if kinds - own:
        fail(f"kinds in the templates that no option set renders: {', '.join(sorted(kinds - own))}")
    print(f"chart-options: {len(names)} option sets reach {len(expected)} of {len(expected)} branches, "
          f"{len(files)} of {len(files)} template files and {len(kinds)} of {len(kinds)} kinds of the application chart")
    values = [branch.where for branch in unmarked if set(branch.output.split()) != {"true"}]
    print(f"chart-options: not counted, in helper files: {len(unmarked) - len(values)} branches that only answer a condition, "
          f"{len(values)} that give part of a value or another helper's text: {', '.join(values)}")
    # admit puts every set over the first one, and a volume claim there is not bound: the server refuses another size.
    sizes: dict[str, set[str]] = {}
    for item in submitted:
        if item.release and item.kind == "PersistentVolumeClaim":
            sizes.setdefault(item.name, set()).update(re.findall(r"(?m)^ +[\"']?storage[\"']?: *[\"']?([^\s\"',}]+)", item.text))
    grown = [f"{name}: {', '.join(sorted(found))}" for name, found in sorted(sizes.items()) if len(found) != 1]
    if grown:
        fail("a volume claim needs one size in all option sets:\n  " + "\n  ".join(grown))
    return submitted


# --- the API server -----------------------------------------------------------------------

def kubectl(*arguments: str, text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run([os.environ.get("KUBECTL") or "kubectl", *arguments], input=text, capture_output=True,
                          text=True, check=False)


def change(*arguments: str, text: str | None = None) -> None:
    done = kubectl(*arguments, text=text)
    if done.returncode:
        fail(f"kubectl {' '.join(arguments[:4])}: {done.stderr.strip()}")


def served() -> set[tuple[str, str]]:
    listed = kubectl("api-resources", "--no-headers")
    found = set(re.findall(r"(?m)(\S+)\s+(?:true|false)\s+(\S+)\s*$", listed.stdout))
    if ("apps/v1", "Deployment") not in found:
        fail(f"cannot read the server's kinds: {listed.stderr.strip()}")
    return found


def refusals(namespace: str, items: Iterable[Object], when: str) -> list[str]:
    def submit(item: Object) -> str:
        done = kubectl("-n", namespace, "apply", "--dry-run=server", "--validate=strict", "-f", "-", text=item.text)
        # A server warning (pod security, a hidden duplicate, a deprecated version) leaves exit 0.
        return f"{when}: {item}\n    {done.stderr.strip()}" if done.returncode or "Warning:" in done.stderr else ""

    with ThreadPoolExecutor(8) as pool:
        return [refusal for refusal in pool.map(submit, items) if refusal]


def admit(namespace: str) -> None:
    submitted = rendered_sets(namespace)
    distinct: dict[tuple[str, bool], Object] = {}
    for item in submitted:
        same = distinct.setdefault((item.text, item.release), item)
        if same is not item:
            same.sets += item.sets
    # `helm test` pods are rendered, but only that command makes them and no script here runs it.
    tests = [item for item in distinct.values() if re.search(r'(?m)^ +"?helm\.sh/hook"?: *"?test"?$', item.text)]
    items = [item for item in distinct.values() if item not in tests]
    started = time.monotonic()
    kinds = {(item.api, item.kind) for item in items}
    crds = {}
    for document in re.split(r"(?m)^---[ \t]*$", (ROOT / STAND_IN_CRDS).read_text(encoding="utf-8")):
        if re.search(r"(?m)^kind: CustomResourceDefinition$", document):
            group, name = (re.search(pattern, document) for pattern in (r"(?m)^  group: (\S+)", r"\bkind: (\w+), listKind"))
            if not (group and name):
                fail(f"{STAND_IN_CRDS}: cannot read a CustomResourceDefinition")
            else:
                crds[f"{group[1]}/v1", name[1]] = document
    server = re.search(r"Server Version: (\S+)", kubectl("version").stdout)
    stand_ins = [document for key, document in crds.items() if key in kinds - served()]
    change("create", "namespace", namespace)
    installed: list[str] = []
    try:
        change("label", "namespace", namespace, *(f"pod-security.kubernetes.io/{mode}=restricted" for mode in ("enforce", "warn")))
        for document in stand_ins:
            change("create", "-f", "-", text=document)
            installed.append(document)
            change("wait", "--for=condition=Established", "--timeout=30s", "-f", "-", text=document)
        unserved = kinds - served()
        unknown = [str(item) for item in items if (item.api, item.kind) in unserved - NO_SCHEMA]
        if unknown:
            fail("the server does not serve these kinds, and the repository has no schema for them:\n  " + "\n  ".join(unknown))
        checked = [item for item in items if (item.api, item.kind) not in unserved]
        refused = refusals(namespace, checked, "refused in an empty namespace")
        upgrades: list[Object] = []
        if not refused:
            first = option_sets()[0]
            change("-n", namespace, "create", "quota", "no-pods", "--hard=pods=0")
            base = [item for item in checked if item.release and first in item.sets]
            change("-n", namespace, "apply", "-f", "-", text="\n---\n".join(item.text for item in base))
            upgrades = [item for item in checked if item.release]
            refused = refusals(namespace, upgrades, f"refused over the installed option set {first}")
    finally:
        left = [kubectl("delete", "namespace", namespace, "--wait=false")]
        left += [kubectl("delete", "-f", "-", text=document) for document in installed]
        for done in left:
            if done.returncode:
                print(f"chart-options: not removed: {done.stderr.strip()}", file=sys.stderr)
    if refused:
        fail(f"{len(refused)} objects refused by the API server\n  " + "\n  ".join(refused))
    print(f"chart-options: Kubernetes {server[1] if server else '(version unknown)'} accepted {len(checked)} distinct objects of "
          f"{len({(i.api, i.kind) for i in checked})} kinds ({len(submitted)} rendered), and {len(upgrades)} again over an "
          f"installed release, in {time.monotonic() - started:.0f} s")
    for key, document in crds.items():
        if document in installed:
            print(f"chart-options: {key[1]} ({key[0]}): checked against the stand-in schema of {STAND_IN_CRDS} only")
    if tests:
        print(f"chart-options: NOT CHECKED, only `helm test` makes them: {len(tests)} test hooks: "
              f"{', '.join(sorted({f'{item.kind}/{item.name}' for item in tests}))}")
    for api, kind in sorted(unserved):
        names = sorted({item.name for item in items if (item.api, item.kind) == (api, kind)})
        print(f"chart-options: NOT CHECKED, no server or schema: {len(names)} {kind} ({api}): {', '.join(names)}")


if __name__ == "__main__":
    if sys.argv[1:] == ["coverage"]:
        rendered_sets("chart-options")
    elif len(sys.argv) == 3 and sys.argv[1] == "admit":
        admit(sys.argv[2])
    else:
        raise SystemExit(f"usage: {sys.argv[0]} coverage | admit NAMESPACE")
