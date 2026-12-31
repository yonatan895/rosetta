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
import json
import re
import subprocess
import sys
import textwrap
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# First, so that no other release of the package is taken: the folder holds nothing else.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from rosetta.site_tools import contract, runs

PAGE = "review.md"
SHOWN_LINES, SHOWN_CHARS, WIDTH = 20, 160, 120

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
TOOL_PY = """# reads.NAME(argument=...) gives a read. Each has ok, why, told and whole, and:
{table}
# A read that failed ends the tool by itself, unless the code asks .ok first. One that was cut gives a part, and .whole is False:
# then a count, a total, a last one or "none" holds for that part only, and the text has to say so, as here.


def run(reads, dataset, find):
    found = reads.dataset_lines(dataset=dataset, find=[find])
    where = dataset if found.whole else f"lines 1 to {{found.last}} of {{dataset}} (the rest was not read)"
    hits = [row for row in found.rows if row["hit"]]
    if not hits:
        return f"In {{where}} no line holds {{find}}."
    return f"In {{where}} lines that hold {{find}}: {{len(hits)}}. The last is line {{hits[-1]['number']}}: {{hits[-1]['text'].strip()}}"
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
  must_hold: ["In A.B.LOG lines that hold ERROR: 1.", "line 7: ERROR 12"]
- arguments: {dataset: A.B.LOG, find: ERROR}
  reads:
    - read: dataset_lines
      arguments: {dataset: A.B.LOG, find: [ERROR]}
      gives: {rows: [], last: 90}
  must_hold: ["In A.B.LOG no line holds ERROR"]
# The same read, cut: the text must not speak of the whole data set.
- arguments: {dataset: A.B.LOG, find: ERROR}
  reads:
    - read: dataset_lines
      arguments: {dataset: A.B.LOG, find: [ERROR]}
      whole: false
      gives: {rows: [], last: 90}
  must_hold: ["In lines 1 to 90 of A.B.LOG (the rest was not read) no line holds ERROR"]
"""


class Refused(Exception):
    """Nothing could be checked."""


def new(name: str, project: Path) -> int:
    if not contract.NAME.fullmatch(name):
        raise Refused("the name of a tool is site_ and 1 to 27 of a-z, 0-9 and _")
    table = "\n".join(
        f"#   {read}({', '.join([*its.must, *(one + '?' for one in its.optional)])}): "
        + (f"{its.content}, texts" if its.lines else f"{its.content} with {', '.join(its.rows)}" if its.rows else f"{its.content} with the columns of the search")
        + (f"; {', '.join(its.others)}" if its.others else "") + (f"\n#     {its.about}" if its.about else "") for read, its in contract.READS.items())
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
    """The commit to compare with: where this branch left the default one, so that the page stays right when that one moves on.
    "" where git has no commit at all; a project whose base cannot be found is not checked, for each tool would seem new."""
    for rev in [wanted] if wanted else ["origin/HEAD", "origin/main", "main"]:
        found = _git(project, "merge-base", rev, "HEAD")
        if found:
            return found.decode().strip()
    if wanted or _git(project, "rev-parse", "--verify", "HEAD"):
        raise Refused(f"git finds no commit to compare with: none that HEAD shares with {wanted or 'origin/HEAD, origin/main or main'}. "
                      "Fetch the default branch with its history (a pipeline: GIT_DEPTH: 0), or name it with --base")
    return ""


def before(project: Path, base: str, name: str) -> list[bytes] | None:
    """The files of a tool as they were; None when it was not there."""
    files = [_git(project, "show", f"{base}:./{name}/{file}") for file in contract.FILES] if base else []
    there = [one for one in files if one is not None]
    return there if len(there) == len(contract.FILES) else None


def block(lines: Sequence[str]) -> list[str]:
    """The one way of text from the tools onto the page: a block of code between two fences that are longer than any run of backticks
    in it. So nothing in it is a line of the page, a link or a name to call, and every character shows as it is. It cuts nothing."""
    text = contract.visible("\n".join(lines))
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
    return ["", fence, *text.split("\n"), fence, ""]


def shortened(text: str) -> list[str]:
    """What a tool was given or says in a case. Each place where it is cut says how much is missing."""
    lines = text.split("\n")
    shown = [line[:SHOWN_CHARS] + (f" [... {len(line) - SHOWN_CHARS} more characters]" if len(line) > SHOWN_CHARS else "") for line in lines[:SHOWN_LINES]]
    return shown + ([f"[... {len(lines) - SHOWN_LINES} more lines]"] if len(lines) > SHOWN_LINES else [])


def fact(word: str, text: str) -> list[str]:
    """A line that a person approves by: never cut. What does not fit goes on below the text, where no line of ours begins."""
    return textwrap.wrap(text, WIDTH, initial_indent=f"{word:<9}", subsequent_indent=" " * 9, break_long_words=False, break_on_hyphens=False)


def _differs(old: Sequence[str], now: Sequence[str]) -> list[str]:
    more, less = [one for one in now if one not in old], [one for one in old if one not in now]
    return [line for word, names in (("  NEW:", more), ("  GONE:", less)) if names for line in fact(word, ", ".join(names))]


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
        lines, before_ = Counter(code), Counter(old[1].decode("utf-8", "replace").splitlines())
        size += f"; {sum((lines - before_).values())} added, {sum((before_ - lines).values())} taken out"

    def asked(case: dict[str, Any]) -> str:
        return json.dumps([case["arguments"], case["must_hold"], case["must_not_hold"]], sort_keys=True)
    gone = len({asked(case) for case in was["cases"]} - {asked(case) for case in found["cases"]})
    lost = runs.when_nothing_is_read(files[1], found)
    out = ["## A changed tool" if old else "## A new tool", *block([
        *fact("name:", name), *fact("version:", contract.version(verdict["digest"])), *fact("purpose:", tool["description"]),
        *fact("reads:", ", ".join(tool["reads"])), *(_differs(was["tool"]["reads"], tool["reads"]) if changed else []),
        *fact("takes:", ", ".join(signed) or "nothing"), *(_differs(had, signed) if changed else [])]),
        f"Its tool.py has {size}. Its {len(cases)} cases all passed."]
    out += ["", f"**{gone} of the earlier cases are gone or ask for something else.**"] if gone else []
    out += ["", "**When no read succeeds, the contract does not end it. It says:**", *block(shortened(lost))] if lost else ["", "When no read succeeds, the contract ends it.", ""]
    for number, case in enumerate(cases, 1):
        out += [f"Case {number}, {case['reads']} reads. Asked:", *block(shortened(json.dumps(case["arguments"], ensure_ascii=False))), "Its text:", *block(shortened(case["text"]))]
    return out


def folders_of(project: Path) -> list[str]:
    """The folders that are, or were meant to be, a tool."""
    meant = {one.replace(".yaml", end) for one in contract.FILES for end in (".yaml", ".yml")}
    return sorted(one.name for one in project.iterdir() if one.is_dir() and not one.name.startswith(".") and (
        one.name.lower().startswith("site_") or any(its.name.lower() in meant for its in one.iterdir())))


def check(project: Path, base: str, compare: bool) -> int:
    if not project.is_dir():
        raise Refused(f"there is no folder {project}")
    try:
        why = runs.walls()
        if why:
            raise runs.NoWalls(why)
        names = folders_of(project)
        if not names:
            raise Refused(f"{project} has no folder of a tool. Begin with: site_tools.py new site_NAME")
        since = base_of(project, base)
        if compare and not since:
            raise Refused(f"{project} is no git project with a commit, so there is nothing to compare {PAGE} with")
        wrong: list[str] = []
        pages: list[str] = []
        same: list[str] = []
        if len(names) > contract.TOOLS_MAX:
            wrong.append(f"{len(names)} tools; a site has at most {contract.TOOLS_MAX}. Take some out or join them")
        for name in names:
            links = (project / name).is_symlink()  # what a person approves in GitLab is then not what would run
            missing = [file for file in contract.FILES if links or (project / name / file).is_symlink() or not (project / name / file).is_file()]
            if missing:
                has = sorted(its.name for its in (project / name).iterdir())[:10]
                wrong.append(f"{name}: {contract.listed(missing)} is missing or a link. A tool has {contract.listed(contract.FILES)}, as files with just these names; "
                             f"here is {', '.join(has) or 'nothing'}")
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
    except runs.Stopped:
        raise Refused("this machine ended the process of a tool, or could not begin it: it may lack memory. That is no fault of the tools. Run it again") from None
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
                      *(["## Taken out", *block(gone)] if gone else []), *(["## Unchanged", *block(same)] if same else [])])
    path = project / PAGE
    if path.is_symlink():
        raise Refused(f"{path} is a link. Take it out: the page would be written to where it points")
    if compare:
        there_now = path.read_text(encoding="utf-8") if path.is_file() else ""
        if there_now != page:
            differs = next((n for n, (one, two) in enumerate(zip(there_now.split("\n"), page.split("\n")), 1) if one != two), 0)  # noqa: B905  (Python 3.9 hosts)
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
