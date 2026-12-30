#!/usr/bin/env python3
"""Tools that a site writes itself (docs/adr/0036-site-tools.md), on the bastion.

  site_tools.py new NAME [--in DIR]                      a folder with a small tool that works, to change
  site_tools.py check [DIR] [--base REV] [--compare]     the form, the imports and the cases of every tool in DIR

DIR is the site's project with one folder for each tool, by default this one. `check` says what is wrong with file, line and
correction. When all is well it writes DIR/review.md, the page that a person reads before the merge: what each tool that differs
from REV (by default the project's default branch) is for, what it reads, what changed, and what it says in its cases.
--compare writes nothing and fails unless review.md says just that: for the pipeline of a merge request.

The code runs in the walls of the product's own pod. The pod has the last word: it judges each tool again with its own Python.
Exit 1: something is to be corrected. Exit 2: nothing could be checked here.
Standard library and PyYAML, Python 3.9.
"""

from __future__ import annotations

import argparse
import difflib
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# First, so that no other release of the package is taken: the folder holds nothing else.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from rosetta.site_tools import contract, runs

PAGE = "review.md"
SHOWN_LINES, SHOWN_CHARS = 12, 160

TOOL_YAML = """contract: {contract}
name: {name}
description: Counts the lines of a data set that hold a text and shows the last one
# Of: {reads}
reads: [dataset_lines]
# At most 6. A kind is one of: {kinds}
arguments:
  dataset: {{kind: mvs_dataset, description: The data set}}
  find: {{kind: text, description: The text to look for}}
"""
TOOL_PY = """# reads.NAME(argument=...) gives a read. Each has ok, why and whole, and:
{table}
# A read that failed ends the tool by itself, unless the code asks .ok first.


def run(reads, dataset, find):
    found = reads.dataset_lines(dataset=dataset, find=[find])
    hits = [row for row in found.rows if row["hit"]]
    if not hits:
        return "No line of " + dataset + " holds " + find + "."
    return f"Lines that hold {{find}}: {{len(hits)}}. The last is line {{hits[-1]['number']}}: {{hits[-1]['text'].strip()}}"
"""
CASES_YAML = """# Each case: what the tool is asked, what the reads bring, and words that decide whether its text is right.
- arguments: {dataset: A.B.LOG, find: ERROR}
  reads:
    - read: dataset_lines
      arguments: {dataset: A.B.LOG, find: [ERROR]}
      gives:
        rows:
          - {number: 7, text: "  ERROR 12 IN STEP1", hit: true}
          - {number: 8, text: "  STEP1 ENDS", hit: false}
        last: 90
  must_hold: ["ERROR: 1.", "line 7: ERROR 12"]
- arguments: {dataset: A.B.LOG, find: ERROR}
  reads:
    - read: dataset_lines
      arguments: {dataset: A.B.LOG, find: [ERROR]}
      gives: {rows: [], last: 90}
  must_hold: ["No line of A.B.LOG holds ERROR"]
"""


class Refused(Exception):
    """Nothing could be checked."""


def new(name: str, project: Path) -> int:
    if not contract.NAME.fullmatch(name):
        raise Refused("the name of a tool is site_ and 1 to 27 of a-z, 0-9 and _")
    table = "\n".join(
        f"#   {read}({', '.join([*its.must, *(one + '?' for one in (*its.one_of, *its.may, *contract.EVERY_READ))])}): "
        + (f"{its.content}, texts" if its.lines else f"{its.content} with {', '.join(its.rows)}" if its.rows else f"{its.content} with the columns of the search")
        + (f"; {', '.join(its.others)}" if its.others else "") for read, its in contract.READS.items())
    folder = project / name
    try:
        folder.mkdir()
    except OSError as error:
        raise Refused(f"{folder} cannot be made: {error.strerror}") from None
    for file, text in zip(contract.FILES, (  # noqa: B905  (Python 3.9 hosts)
            TOOL_YAML.format(contract=contract.CONTRACT, name=name, reads=", ".join(contract.READS), kinds=", ".join(contract.ALL_KINDS)),
            TOOL_PY.format(table=table), CASES_YAML)):
        (folder / file).write_text(text, encoding="utf-8")
    print(f"{folder}: change its three files, then run check")
    return 0


def _git(project: Path, *words: str) -> bytes | None:
    try:
        done = subprocess.run(["git", "-C", str(project), *words], capture_output=True, check=False)
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def base_of(project: Path, wanted: str) -> str:
    """The commit to compare with: where this branch left the default one, so that the page stays right when that one moves on."""
    for rev in [wanted] if wanted else ["origin/HEAD", "origin/main", "main"]:
        found = _git(project, "merge-base", rev, "HEAD")
        if found:
            return found.decode().strip()
    if wanted:
        raise Refused(f"git knows no common commit of HEAD and {wanted}. Fetch it first")
    return ""


def before(project: Path, base: str, name: str) -> list[bytes] | None:
    """The files of a tool as they were; None when it was not there."""
    files = [_git(project, "show", f"{base}:./{name}/{file}") for file in contract.FILES] if base else []
    there = [one for one in files if one is not None]
    return there if len(there) == len(contract.FILES) else None


def shown(text: str) -> list[str]:
    """A tool's own words on the page: indented, so that nothing in them can pass for a line of the page."""
    lines = contract.visible(text).split("\n")
    cut = [line[:SHOWN_CHARS] + ("..." if len(line) > SHOWN_CHARS else "") for line in lines[:SHOWN_LINES]]
    return ["    " + line for line in [*cut, *([f"... and {len(lines) - SHOWN_LINES} more lines"] if len(lines) > SHOWN_LINES else [])]]


def _differs(old: Sequence[str], now: Sequence[str]) -> str:
    more, less = [one for one in now if one not in old], [one for one in old if one not in now]
    return "".join(f"; **{word}: {', '.join(names)}**" for word, names in (("new", more), ("gone", less)) if names)


def section(name: str, files: Sequence[bytes], found: dict[str, Any], verdict: dict[str, Any], old: list[bytes] | None) -> list[str]:
    """What a person has to know of one tool that is new or changed."""
    tool, cases = verdict["tool"], verdict["cases"]
    was = runs.read(old) if old else {"tool": {}, "cases": []}
    changed = bool(old) and bool(was["tool"])
    signed = [f"{one} ({its['kind']})" for one, its in tool["arguments"].items()]
    had = [f"{one} ({its['kind']})" for one, its in was["tool"].get("arguments", {}).items()]
    code = files[1].decode().splitlines()
    size = f"{len(code)} lines"
    if old:
        steps = [line[:1] for line in difflib.ndiff(old[1].decode("utf-8", "replace").splitlines(), code)]
        size += f"; {steps.count('+')} added, {steps.count('-')} taken out"

    def asked(case: dict[str, Any]) -> str:
        return json.dumps([case["arguments"], case["must_hold"], case["must_not_hold"]], sort_keys=True)
    gone = len({asked(case) for case in was["cases"]} - {asked(case) for case in found["cases"]})
    lost = runs.when_nothing_is_read(files[1], found)
    out = [f"## {name}: {'changed' if old else 'new'}", "", f"Version {contract.version(verdict['digest'])}. {tool['description']}", "",
           f"- Reads: {', '.join(tool['reads'])}{_differs(was['tool']['reads'], tool['reads']) if changed else ''}",
           f"- Takes: {', '.join(signed) or 'nothing'}{_differs(had, signed) if changed else ''}",
           f"- tool.py: {size}",
           f"- Cases: {len(cases)}, all passed" + (f"; **{gone} of the earlier ones are gone or ask for something else**" if gone else ""),
           "- When no read succeeds, " + ("**it says:**" if lost else "the contract ends it.")]
    out += ["", *shown(lost)] if lost else []
    for number, case in enumerate(cases, 1):
        out += ["", f"Case {number}, {case['reads']} reads. Asked, and its text:", "",
                *shown(json.dumps(case["arguments"], ensure_ascii=False)), "", *shown(case["text"])]
    return [*out, ""]


def check(project: Path, base: str, compare: bool) -> int:
    if not project.is_dir():
        raise Refused(f"there is no folder {project}")
    try:
        if not runs.walls_hold():
            raise runs.NoWalls(runs.NO_WALLS_TOLD)
        names = sorted(path.parent.name for path in project.glob(f"*/{contract.FILES[0]}"))
        if not names:
            raise Refused(f"{project} has no folder with a {contract.FILES[0]}. Begin with: site_tools.py new site_NAME")
        since = base_of(project, base)
        wrong: list[str] = []
        pages: list[str] = []
        same: list[str] = []
        if len(names) > contract.TOOLS_MAX:
            wrong.append(f"{len(names)} tools; a site has at most {contract.TOOLS_MAX}. Take some out or join them")
        for name in names:
            links = (project / name).is_symlink()  # what a person approves in GitLab is then not what would run
            missing = [file for file in contract.FILES if links or (project / name / file).is_symlink() or not (project / name / file).is_file()]
            if missing:
                wrong.append(f"{name}: {contract.listed(missing)} is missing or a link. A tool has {contract.listed(contract.FILES)}, as files")
                continue
            files = [(project / name / file).read_bytes() for file in contract.FILES]
            found = runs.read(files, name)
            verdict = runs.judge(files, name, found)
            wrong += [f"{name}/{contract.Problem(*one)}" for one in verdict["problems"]]
            wrong += [f"{name}/{contract.Problem(contract.FILES[2], case['line'], case['failed'])}" for case in verdict["cases"] if not case["passed"]]
            if verdict["passed"]:
                old = before(project, since, name)
                if old == files:
                    same.append(name)
                else:
                    pages += section(name, files, found, verdict, old)
    except runs.NoWalls as error:
        raise Refused(f"{error}. No tool was checked") from None
    except ModuleNotFoundError:
        raise Refused("this Python lacks PyYAML, which tool.yaml needs") from None
    for line in wrong:
        print(contract.visible(line.replace("\n", " ")))
    if wrong:
        print(f"{len(wrong)} to correct; {PAGE} is as it was")
        return 1
    there = _git(project, "ls-tree", "-d", "--name-only", since, "./") if since else None
    gone = [one for one in (there or b"").decode().splitlines() if contract.NAME.fullmatch(one) and one not in names]
    page = "\n".join(["# Tools of this site: what the merge changes", "",
                      f"Written by site_tools.py check; compared with {since[:12] if since else 'nothing, so every tool is new'}.", "", *pages,
                      *([f"Taken out: {', '.join(gone)}.", ""] if gone else []), *([f"Unchanged: {', '.join(same)}.", ""] if same else [])])
    path = project / PAGE
    if path.is_symlink():
        raise Refused(f"{path} is a link. Take it out: the page would be written to where it points")
    if compare:
        has = path.read_text(encoding="utf-8") if path.is_file() else ""
        if has != page:
            differs = next((n for n, (one, two) in enumerate(zip(has.split("\n"), page.split("\n")), 1) if one != two), 0)  # noqa: B905  (Python 3.9 hosts)
            print(f"{PAGE}{f' line {differs}' if differs else ''}: it does not say what these tools do. Run site_tools.py check and commit the page")
            return 1
    else:
        path.write_text(page, encoding="utf-8")
    print(f"{len(names)} tools, all cases passed" + ("" if compare else f"; {path} is written"))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0], epilog="docs/adr/0036-site-tools.md")
    commands = parser.add_subparsers(dest="command", required=True)
    making = commands.add_parser("new", help="a folder with a small tool that works, to change")
    making.add_argument("name")
    making.add_argument("--in", dest="project", type=Path, default=Path())
    checking = commands.add_parser("check", help="the form, the imports and the cases of every tool in DIR")
    checking.add_argument("project", nargs="?", type=Path, default=Path())
    checking.add_argument("--base", default="", metavar="REV", help="compare with this branch or commit")
    checking.add_argument("--compare", action="store_true", help="fail unless review.md is right; write nothing")
    asked = parser.parse_args(argv)
    try:
        return new(asked.name, asked.project) if asked.command == "new" else check(asked.project, asked.base, asked.compare)
    except Refused as refused:
        print(f"site_tools.py: {refused}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
