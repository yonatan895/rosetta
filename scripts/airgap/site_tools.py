#!/usr/bin/env python3
"""Tools that a site writes itself (docs/adr/0036-site-tools.md), on the bastion.

  site_tools.py new NAME [--in DIR]                      a folder with a small tool that works, to change
  site_tools.py check [DIR] [--base REV] [--compare]     the form, the imports and the cases of every tool in DIR
  site_tools.py deploy COMMIT [DIR]                      puts the tools of a reviewed commit live, as one set
  site_tools.py deploy --none                            takes them all away
  site_tools.py status                                   what is offered, what is not and why

DIR is the site's project with one folder for each tool, by default this one. `check` says what is wrong with file, line and
correction. When all is well it writes DIR/review.md, the page that a person reads before the merge: what each tool that differs
from REV (by default the project's default branch) is for, what it reads, what changed, and what it says in its cases.
--compare writes nothing and fails unless review.md says just that: for the pipeline of a merge request.

The code runs in the walls of the product's own pod. The pod has the last word: it judges each tool again with its own Python.

`deploy` takes the bytes of COMMIT from git, never the files in DIR, and only of a commit that was the state of the default branch.
The pod judges each tool; those that pass replace the ConfigMap in one step. So a run that breaks off, or a second one at the
same time, leaves a whole set. deploy and status need kubectl or oc with the rights of the namespace's admin; NAMESPACE comes from the
environment or the operator file, as for the other commands of the bastion.

Exit 1: something is to be corrected. Exit 2: nothing could be checked, or nothing was changed.
Standard library, and PyYAML for `new` and `check`; Python 3.9.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

# First, so that no other release of the package is taken: the folder holds nothing else.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from rosetta.site_tools import contract, runs

ROOT = Path(__file__).resolve().parents[2]
SELF = "python3 scripts/airgap/site_tools.py"
NAMED = "rag-site-tools"  # the ConfigMap, and the runner's Deployment and Service
ENDS = (".tool.yaml", ".tool.py", ".receipt")  # as the runner reads them
TOLD_MAX = 5  # problems of a tool that deploy prints
NOTE = "rosetta.site-tools/"  # annotations of the ConfigMap: commit, release, left-out
SEEN_WITHIN_S, ASKS_EVERY_S = 150.0, 5.0  # the kubelet brings a changed ConfigMap into a pod within about a minute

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
    """Nothing could be checked, or nothing was changed."""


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
        done = subprocess.run(["git", "-C", str(project), *words], capture_output=True, check=False, env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"})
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


def folders_of(folders: Mapping[str, Iterable[str]]) -> tuple[list[str], str]:
    """Of the folders with their files those that are, or were meant to be, a tool: their names begin with site_. And a line on
    those that only look like one, such as examples/ with a tool.py: said, and never a reason to stop."""
    form = {one.replace(".yaml", end) for one in contract.FILES for end in (".yaml", ".yml")}
    tools = sorted(one for one in folders if one.lower().startswith("site_"))
    others = sorted(one for one, files in folders.items() if one not in tools and not one.startswith(".") and any(its.lower() in form for its in files))
    return tools, f"Not looked at: {', '.join(others[:10])}. The folder of a tool has a name that begins with site_" if others else ""


def check(project: Path, base: str, compare: bool) -> int:
    if not project.is_dir():
        raise Refused(f"there is no folder {project}")
    try:
        why = runs.walls()
        if why:
            raise runs.NoWalls(why)
        names, others = folders_of({one.name: [its.name for its in one.iterdir()] for one in project.iterdir() if one.is_dir()})
        if others:
            print(contract.visible(others))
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


# ---- deploy and status


class Cluster:
    """The namespace, through kubectl or oc. Its own words go to the person at the terminal, shortened."""

    def __init__(self) -> None:
        named = os.environ.get("AIRGAP_ENV", "")
        path = ROOT / (named or "airgap.env")
        self.namespace = os.environ.get("NAMESPACE", "")
        if not self.namespace and (named or path.is_file()):
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import env_file
            try:
                for one in env_file.read(path)[0]:
                    self.namespace = one.value if one.name == "NAMESPACE" else self.namespace
            except OSError:
                raise Refused(f"the operator file {path} cannot be read") from None
        if not self.namespace:
            raise Refused("NAMESPACE is not set: set it, or name the operator file with AIRGAP_ENV")
        self.kc = os.environ.get("KC", "") or next((one for one in ("kubectl", "oc") if shutil.which(one)), "")
        if not self.kc:
            raise Refused("kubectl or oc is needed")

    def call(self, *words: str, given: bytes = b"", seconds: float = 60.0) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run([self.kc, "-n", self.namespace, *words], input=given, capture_output=True, timeout=seconds, check=False)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(words, 1, b"", b"no answer in time")
        except OSError as error:
            raise Refused(f"{self.kc} cannot be run: {error.strerror}") from None

    def get(self, kind: str) -> dict[str, Any]:
        """The object named rag-site-tools; {} where there is none."""
        done = self.call("get", kind, NAMED, "--ignore-not-found", "-o", "json")
        if done.returncode:
            raise Refused(f"{kind} {NAMED} cannot be read: {said(done)}")
        found: dict[str, Any] = json.loads(done.stdout or b"{}")
        return found

    def ask(self, what: str, body: bytes = b"", pod: str = NAMED) -> dict[str, Any]:
        """What the runner answers in its own pod, or what the agent's pod gets from it."""
        done = self.call("exec", "--pod-running-timeout=20s", *(["-i"] if body else []), f"deploy/{pod}", *(["-c", "agent"] if pod != NAMED else []), "--",
                         "python3", "-m", "rosetta.site_tools.service", "ask", what, given=body, seconds=runs.JUDGE_S + 90 if body else 90)
        try:
            answer = json.loads(done.stdout)
        except ValueError:
            answer = None
        return answer if isinstance(answer, dict) and not done.returncode else {"code": "no_answer", "said": said(done)}


def count(number: int) -> str:
    return f"{number} tool{'s' * (number != 1)}"


def said(done: subprocess.CompletedProcess[bytes]) -> str:
    lines = [one for one in done.stderr.decode("utf-8", "replace").splitlines() if one.strip()]
    return contract.visible(lines[-1])[:300] if lines else f"exit {done.returncode}"


SAYS = {
    "no_walls": "the pod cannot shut the code of a tool in",
    "busy": "the pod judges for somebody else, or is too busy. Try again in a minute",
    "outside": "something else than the tool ended its process in the pod, three times: the pod lacks memory or processor time. Try again; if it stays so, look at the node",
    "away": f"the pod does not answer. Look at its log: kubectl logs deploy/{NAMED}",
    "no_answer": f"the pod cannot be asked. Look at it: kubectl get pods -l app={NAMED}",
}


def refusal_of(answer: Mapping[str, Any]) -> str:
    return SAYS.get(str(answer.get("code")), "the pod refused it. Do the bastion's checkout and the pod have the same release?") + (
        f" ({answer['said']})" if answer.get("said") else "")


def of_commit(project: Path, asked: str) -> tuple[str, str, dict[str, list[bytes] | str]]:
    """The commit, a remark on it, and by folder its three files, or what is wrong with them."""
    if not project.is_dir():
        raise Refused(f"there is no folder {project}")
    if not re.fullmatch(r"[0-9a-f]{7,64}", asked):
        raise Refused("name the commit by 7 or more of its digits, as the merge request shows it")
    commit = (_git(project, "rev-parse", "--verify", "--quiet", f"{asked}^{{commit}}") or b"").decode().strip()
    if not commit:
        raise Refused(f"{project} has no commit {asked}. Run: git -C {project} fetch origin")
    default = (_git(project, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD") or b"").decode().strip()
    if not default:
        raise Refused(f"{project} does not say which branch of its origin is the default one. Run: git -C {project} remote set-head origin --auto")
    # Its own states alone: a commit inside a merged branch was never reviewed as it stands there.
    states = (_git(project, "rev-list", "--first-parent", default) or b"").decode().split()
    branch = default[len("refs/remotes/"):]
    if commit not in states:
        raise Refused(f"{commit[:12]} was never the state of {branch}, the default branch. Merge it first, then take one of: git -C {project} log --first-parent {branch}")
    remark = "" if commit == states[0] else f"{states.index(commit)} newer on {branch}, as of the last fetch"
    listed = _git(project, "ls-tree", "-r", "-l", "-z", commit, ".")
    if listed is None:
        raise Refused(f"git cannot list the files of {commit[:12]}")
    folders: dict[str, dict[str, list[str]]] = {}
    for line in listed.decode("utf-8", "surrogateescape").split("\0"):
        facts, _, path = line.partition("\t")
        folder, slash, name = path.partition("/")
        folders.setdefault(folder if slash else "", {})[name if slash else folder] = facts.split()
    beside = folders.pop("", {})
    tools, others = folders_of(folders)
    if others:
        print(contract.visible(others))
    # The pod gives no verdict on a name that no tool may have, and the other tools do not wait for that one.
    found: dict[str, list[bytes] | str] = {
        name: _files(project, folders[name]) if contract.NAME.fullmatch(name) else
        "no tool may have this name. After site_ it has 1 to 27 lower-case letters, digits and _. Rename the folder, and name in tool.yaml" for name in tools}
    # A link in the place of a folder has no files, and shows by its name.
    found.update({name: "it is a file or a link and no folder" for name in sorted(beside) if contract.NAME.fullmatch(name)})
    if not found:
        raise Refused(f"{commit[:12]} has no folder of a tool in {project}. To take all tools away: site_tools.py deploy --none")
    return commit, remark, found


def _files(project: Path, its: Mapping[str, Sequence[str]]) -> list[bytes] | str:
    files = []
    for name in contract.FILES:
        mode, _, blob, size = its.get(name, ("", "", "", "0"))
        if mode not in ("100644", "100755"):
            return f"{name} is missing or a link"
        if int(size) > contract.CASES_BYTES:
            return f"{name} has {int(size):,} bytes, more than any file of a tool may have"
        data = _git(project, "cat-file", "blob", blob)
        if data is None or len(data) != int(size):
            return f"{name} cannot be read from git"
        files.append(data)
    return files


def judged(cluster: Cluster, name: str, files: Sequence[bytes], release: str) -> tuple[bytes, list[tuple[str, str]]]:
    """Its receipt from the pod, or what is wrong: (the place, the words). Raises Refused where the pod gives no verdict."""
    body = json.dumps({"folder": name, "files": [base64.b64encode(one).decode() for one in files]}).encode()
    answer = cluster.ask("judge", body)
    if answer.get("code") == "busy":
        answer = cluster.ask("judge", body)
    if "code" in answer:
        raise Refused(f"{name} got no verdict: {refusal_of(answer)}. Nothing was changed")
    digest = contract.digest(files[0], files[1])
    if answer.get("release") != release or answer.get("digest") != digest:
        raise Refused(f"the pod was replaced while it judged {name}, or judged something else. Nothing was changed. Run it again")
    if answer["passed"]:
        return answer["receipt"].encode(), []
    wrong = [contract.Problem(*one) for one in answer["problems"]]
    wrong += [contract.Problem(contract.FILES[2], case["line"], case["failed"]) for case in answer["cases"] if not case["passed"]]
    return b"", [(f"{one.file}{f' line {one.line}' if one.line else ''}", str(one)) for one in wrong] or [("the files", "they did not pass")]


def written(cluster: Cluster, was: Mapping[str, Any], data: Mapping[str, str], notes: Mapping[str, str]) -> None:
    """The whole set in one step, and only onto the one that was there at the start."""
    meta = {"name": NAMED, "namespace": cluster.namespace, "labels": {"app": NAMED}, "annotations": {NOTE + key: one for key, one in notes.items()}}
    if was:
        meta["resourceVersion"] = was["metadata"]["resourceVersion"]
    config = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": meta, "data": data}
    # Never apply: it would keep a copy of all of it in an annotation.
    done = cluster.call("replace" if was else "create", "-f", "-", given=json.dumps(config, ensure_ascii=False).encode())
    if done.returncode:
        if re.search(rb"Conflict|AlreadyExists|NotFound|object has been modified", done.stderr):
            raise Refused(f"somebody else changed the tools in the meantime, and theirs stay. Nothing of this run was written. Look with: {SELF} status")
        try:  # only the answer may be lost
            now = cluster.get("configmap")
        except Refused:
            raise Refused(f"writing ConfigMap {NAMED} gave no answer, so nobody knows which set is live. Look with: {SELF} status") from None
        if (now.get("data") or {}) != data or note_of(now, "commit") != notes.get("commit", ""):
            raise Refused(f"ConfigMap {NAMED} cannot be written, and the tools of before stay: {said(done)}")


def live_of(config: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """By tool what the ConfigMap holds of it: its version and the release of its receipt."""
    found: dict[str, dict[str, str]] = {}
    data = config.get("data") or {}
    for key in data:
        name = key[:-len(ENDS[0])]
        if key.endswith(ENDS[0]) and contract.NAME.fullmatch(name):
            code, receipt = (data.get(name + end, "") for end in ENDS[1:])
            try:
                release = str(json.loads(receipt)["release"])
            except (ValueError, KeyError, TypeError):
                release = ""
            found[name] = {"version": contract.version(contract.digest(data[key].encode("utf-8", "replace"), code.encode("utf-8", "replace"))), "release": release}
    return found


def note_of(config: Mapping[str, Any], key: str) -> str:
    return str(((config.get("metadata") or {}).get("annotations") or {}).get(NOTE + key, ""))


def left_out_of(config: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The tools of the commit that did not go live, as deploy noted them. A note that somebody else wrote reads as none."""
    try:
        return [(contract.visible(str(one["tool"])), contract.visible(str(one["where"]))) for one in json.loads(note_of(config, "left-out"))]
    except (ValueError, KeyError, TypeError):
        return []


def wait_until_seen(cluster: Cluster, wanted: Mapping[str, str]) -> None:
    print(f"Waiting until the pod has them, up to {SEEN_WITHIN_S:.0f} s (stopping this changes nothing)", flush=True)
    until = time.monotonic() + SEEN_WITHIN_S
    while time.monotonic() < until:
        answer = cluster.ask("tools")
        if answer.get("code") == "no_answer" and not wanted:
            print(f"Not checked, for {refusal_of(answer)}. The set is empty: a pod that runs drops the tools within about two minutes, one that starts has none")
            return
        if "code" not in answer and {one["name"]: one["version"] for one in answer["tools"]} == dict(wanted):
            print("The pod has them. The agent asks for the list every 30 s; questions asked after that have it.")
            return
        time.sleep(ASKS_EVERY_S)
    print(f"The pod does not have them yet. Look again in a minute with: {SELF} status")


def deploy(asked: str, project: Path) -> int:
    commit, remark, found = of_commit(project, asked)
    if len(found) > contract.TOOLS_MAX:
        print(f"{len(found)} tools; a site has at most {contract.TOOLS_MAX}. Take some out or join them. Nothing was changed")
        return 1
    cluster = Cluster()
    if not cluster.get("deployment"):
        raise Refused(f"namespace {cluster.namespace} has no {NAMED}. Set SITE_TOOLS_ENABLED=true and run airgap:deploy first")
    was = cluster.get("configmap")
    runner = cluster.ask("tools")
    if "code" in runner:
        raise Refused(f"{refusal_of(runner)}. Nothing was changed")
    if not runner["walls"]:
        raise Refused(f"{told_of_walls(runner)}. Nothing was changed")
    release = runner["release"]
    print(f"Commit {commit[:12]}{f' ({remark})' if remark else ''}, {count(len(found))}, judged by the pod of release {release[:12]}")
    data: dict[str, str] = {}
    offered: dict[str, str] = {}
    left_out: list[dict[str, str]] = []
    for name, files in found.items():
        receipt, wrong = (b"", [("the folder", files)]) if isinstance(files, str) else judged(cluster, name, files, release)
        if wrong:
            print(f"  {contract.visible(name)}: NOT live")
            for _, text in wrong[:TOLD_MAX]:
                print("    " + contract.visible(text.replace("\n", " ")), flush=True)
            if len(wrong) > TOLD_MAX:
                print(f"    and {len(wrong) - TOLD_MAX} more: {SELF} check DIR names all")
            left_out.append({"tool": contract.visible(name), "where": contract.visible(wrong[0][0])})
        else:
            assert not isinstance(files, str)
            data.update({name + end: one.decode() for end, one in zip(ENDS, [*files[:2], receipt])})  # noqa: B905  (Python 3.9 hosts)
            offered[name] = contract.version(contract.digest(files[0], files[1]))
            print(f"  {name}: passed, version {offered[name]}", flush=True)
    if not offered:
        print(f"No tool passed, so nothing was changed. To take the live ones away: {SELF} deploy --none")
        return 1
    before = live_of(was)
    written(cluster, was, data, {"commit": commit, "release": release, "left-out": json.dumps(left_out)})
    gone = sorted(set(before) - set(offered))
    print(f"Live now: {', '.join(offered)}" + (f". Not live any more: {', '.join(gone)}" if gone else ""))
    print("The core's qualification with these tools offered: not run")
    wait_until_seen(cluster, offered)
    return 1 if left_out else 0


def deploy_none() -> int:
    cluster = Cluster()
    was = cluster.get("configmap")
    if not was.get("data"):
        print("No tool of the site is live")
        return 0
    written(cluster, was, {}, {})
    print(f"Taken away: {', '.join(live_of(was)) or 'what was there, which was no tool'}")
    if cluster.get("deployment"):
        wait_until_seen(cluster, {})
    return 0


def told_of_walls(runner: Mapping[str, Any]) -> str:
    return (f"{runner['why']}. It needs a node with x86-64 and a runtime that lets a process filter its own system calls (seccomp), as the "
            "profile RuntimeDefault does: ask the platform team which seccomp profile the pod gets")


def status() -> int:
    """What a person needs to know, a line for each fact. 0 when every tool that is live is offered."""
    cluster = Cluster()
    config, there = cluster.get("configmap"), cluster.get("deployment")
    live, commit = live_of(config), note_of(config, "commit")
    print("Live set: " + (f"{count(len(live))} of commit {commit[:12] or 'unknown'}" if live else "none"))
    for name, where in left_out_of(config):
        print(f"  {name}: not live, {where} did not pass. site_tools.py check says more")
    if not there:
        print(f"Offered: none. Namespace {cluster.namespace} has no {NAMED}: SITE_TOOLS_ENABLED is off, or airgap:deploy has not run since")
        return 1 if live else 0
    runner = cluster.ask("tools")
    if "code" in runner:
        print(f"Offered: none, for {refusal_of(runner)}")
        return 1
    print(f"Release: {runner['release'][:12]}")
    if not runner["walls"]:
        print(f"Offered: none, for {told_of_walls(runner)}")
        return 1
    offered = {one["name"]: one for one in runner["tools"]}
    agent = cluster.ask("agent", pod="rag-agent")
    allowed = agent.get("reads")
    good = True
    for name, one in offered.items():
        missing = [read for read in one["reads"] if allowed is not None and read not in allowed]
        good = good and not missing
        print(f"  {name}: " + (f"offered to nobody, for this site's settings do not offer {contract.listed(missing)}" if missing else f"offered, version {one['version']}"))
    for name, its in live.items():
        if name in offered:
            continue
        good = False
        why = next((one["why"] for one in runner["left_out"] if one["tool"] == name), "the pod does not have it yet. Look again in a minute")
        if its["release"] != runner["release"]:
            why = f"it was judged in another release. Run: {SELF} deploy {commit or 'COMMIT'} DIR"
        print(f"  {name}: not offered, {contract.visible(why)}")
    for one in runner["paused"]:
        print(f"  {one['tool']}: paused for {one['seconds']} s more. {one['why']}. The last time {one['last']}")
    if agent.get("groups"):
        print(f"Offered only to {contract.visible(agent['groups'])}: SITE_TOOL_GROUPS")
    if "code" in agent:
        good = False
        print(f"Not known whether the agent reaches the pod and offers the reads: its own pod cannot be asked ({agent.get('said') or agent['code']})")
    elif "code" in agent["runner"]:
        good = False
        print(f"The agent does not reach the pod, so no user is offered a tool. Look at NetworkPolicy {NAMED} and at the pods of rag-agent")
    if runner.get("ways_out") is None:
        print("Whether the pod reaches anything was not looked at yet: it looks a minute after its start")
    elif runner["ways_out"]:
        print(f"The pod reaches {contract.listed(runner['ways_out'])}, though NetworkPolicy {NAMED} lets it reach nothing: this cluster does not act on it. "
              "The code of a tool still has no network, for its process can open none. Tell the platform team")
    return 0 if good else 1


def after_a_release(release: str) -> int:
    """For airgap:deploy: the ConfigMap on stdin, and one line where its tools were judged in another release. 1: it could not be read."""
    try:
        config = json.loads(sys.stdin.buffer.read() or b"{}")
        commit = note_of(config, "commit")
        if any(one["release"] != release for one in live_of(config).values()):
            print(f"Site tools are not offered in this release until you run, after prove.sh says PROVED: {SELF} deploy "
                  f"{commit if re.fullmatch(r'[0-9a-f]{40,64}', commit) else 'COMMIT'} DIR   (DIR: the clone of the project with the tools)")
    except (ValueError, AttributeError, TypeError):
        return 1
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
    living = commands.add_parser("deploy", help="puts the tools of a commit of the default branch live")
    living.add_argument("commit", nargs="?", default="", metavar="COMMIT")
    living.add_argument("project", nargs="?", type=Path, default=Path())
    living.add_argument("--none", action="store_true", help="takes all tools away")
    commands.add_parser("status", help="what is offered, what is not and why")
    commands.add_parser("after-a-release").add_argument("release")  # for airgap:deploy
    asked = parser.parse_args(argv)
    if asked.command == "deploy" and bool(asked.commit) is asked.none:
        parser.error("deploy takes a COMMIT, or --none")
    try:
        if asked.command == "new":
            return new(asked.name, asked.project)
        if asked.command == "check":
            return check(asked.project, asked.base, asked.compare)
        if asked.command == "status":
            return status()
        if asked.command == "after-a-release":
            return after_a_release(asked.release)
        return deploy_none() if asked.none else deploy(asked.commit, asked.project)
    except Refused as refused:
        print(f"site_tools.py: {refused}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print(f"site_tools.py: stopped. The live set is whole, as it was or as it was to be. Look with: {SELF} status", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
