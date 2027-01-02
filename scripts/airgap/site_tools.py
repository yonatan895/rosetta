#!/usr/bin/env python3
"""Tools that a site writes itself (docs/adr/0036-site-tools.md), on the bastion.

  site_tools.py new NAME [--in DIR]                      a folder with a small tool that works, to change
  site_tools.py check [DIR] [--base REV] [--compare]     the form, the imports and the cases of every tool in DIR
  site_tools.py deploy COMMIT [DIR]                      puts the tools of a reviewed commit live, as one set
  site_tools.py deploy COMMIT [DIR] --qualify            the same, then whether they draw the model away from our tools
  site_tools.py deploy --none                            takes them all away
  site_tools.py status                                   what is offered, what is not and why
  site_tools.py author --url URL --group GROUP           a person lends the right to try drafts, for eight hours at most
  site_tools.py try FOLDER NAME=VALUE ...                one call of a tool that is not live yet, on live data

DIR is the site's project with one folder for each tool, by default this one. `check` says what is wrong with file, line and
correction. When all is well it writes DIR/review.md, the page that a person reads before the merge: what each tool that differs
from REV (by default the project's default branch) is for, what it reads, what changed, and what it says in its cases.
--compare writes nothing and fails unless review.md says just that: for the pipeline of a merge request.

The code runs in the walls of the product's own pod. The pod has the last word: it judges each tool again with its own Python.

`deploy` takes the bytes of COMMIT from git, never the files in DIR, and only of a commit that was the state of the default branch.
The pod judges each tool; those that pass replace the ConfigMap in one step. So a run that breaks off, or a second one at the
same time, leaves a whole set. --qualify then asks the site's model the questions of the core's qualification without and with the live tools, and each
tool's own question. It takes an hour or more, reads nothing of the site and changes nothing. deploy and status need kubectl or oc with the rights of the namespace's admin; NAMESPACE comes from the
environment or the operator file, as for the other commands of the bastion.

`author` asks a person for the API key that they made in Open WebUI and holds it in memory alone. On a socket that GROUP may open it
takes drafts and nothing else, sends each with the key, and hands back the answer. It runs until it is stopped, for eight hours at most.
`try` sends the first two files of FOLDER there, prints the text of the tool and what it rests on, and adds what was read to
cases.yaml as a case, so that `check` then repeats this call without the mainframe. What was read is data of the site: it stands in the
terminal and in that file. The rights are those of the person: z/OS and the logs see their reads.

Exit 1: something is to be corrected; with --qualify only that a row is lost. Exit 2: nothing could be checked, or nothing was changed. Exit 3: the tools are live, and --qualify has no result.
Standard library, and PyYAML for `new` and `check`; Python 3.9.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import ctypes
import getpass
import grp
import http.client
import json
import os
import pwd
import re
import resource
import shlex
import shutil
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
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
GUIDE = "GUIDE.md"
SHOWN_LINES, WIDTH = 20, 120

TOOL_YAML = """contract: {contract}
name: {name}
description: "Counts the lines of a data set that hold a text and shows the last one"
reads: [dataset_lines]
arguments:
  dataset: {{kind: mvs_dataset, description: "The data set, such as A.B.LOG"}}
  find: {{kind: text, description: "The text to look for"}}
"""
TOOL_PY = """# {guide} has the reads and how to use them. One that failed ends the tool by itself, unless the code asks .ok first. One that was cut
# gives a part, and .whole is False: then a count, a total, a last one or "none" holds for that part only, and the text has to say so, as here.


def run(reads, dataset, find):
    found = reads.dataset_lines(dataset=dataset, find=[find])
    where = dataset if found.whole else f"lines 1 to {{found.last}} of {{dataset}} (the rest was not read)"
    hits = [row for row in found.rows if row["hit"]]
    if not hits:
        return f"In {{where}} no line holds {{find}}."
    return f"In {{where}} lines that hold {{find}}: {{len(hits)}}. The last is line {{hits[-1]['number']}}: {{hits[-1]['text'].strip()}}"
"""
CASES_YAML = """# Each case: what the tool is asked, what the reads bring, and words that decide whether its text is right.
# question: how a user would ask it, in one of the cases. The operators test with it whether the chat's model chooses the tool.
- question: How many lines of A.B.LOG hold ERROR, and what does the last one say?
  arguments: {dataset: A.B.LOG, find: ERROR}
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
    folder = project / name
    try:
        folder.mkdir()
    except OSError as error:
        raise Refused(f"{folder} cannot be made: {error.strerror}") from None
    for file, text in zip(contract.FILES, (  # noqa: B905  (Python 3.9 hosts)
            TOOL_YAML.format(contract=contract.CONTRACT, name=name), TOOL_PY.format(guide=GUIDE), CASES_YAML)):
        (folder / file).write_text(text, encoding="utf-8")
    # Again at each call, so that it is the one of this release. A link is replaced and not followed; a file of the site's own stays.
    text, place = guide(), project / GUIDE
    if place.exists() and not (place.is_file() and place.read_bytes().startswith(text.split("\n")[0].encode())):
        print(f"{folder}: change the three files, then run check. {place} is not the guide of these tools, so it stays as it is. "
              "To have the guide, give that file another name and run new again, with another NAME")
        return 0
    begun = project / f".{GUIDE}.{os.getpid()}"
    begun.write_text(text, encoding="utf-8")
    os.replace(begun, place)
    print(f"{folder}: read {place}, change the three files, then run check")
    return 0


def _shape(kind: str) -> str:
    """What a column holds, in words, from the contract's word for it."""
    told = {"text": "", "whole": "a whole number", "flag": "True or False", "texts": "a dict of texts"}.get(kind.rstrip("?"))
    if told is None:
        return f" (one of {', '.join(one or 'the empty text' for one in kind.split('|'))})"
    told += " or None" if kind.endswith("?") else ""
    return f" ({told})" if told else ""


def guide() -> str:
    """The guide for whoever writes a tool: its text, and in the places <<…>> what contract.py says of itself, so that it cannot say anything else."""
    def read(name: str, its: contract.Read) -> str:
        def told(columns: Mapping[str, str]) -> str:
            return ", ".join(f"`{one}`{_shape(kind)}" for one, kind in columns.items())
        rows = "`lines`, a list of texts" if its.lines else f"`rows`, each with {told(its.rows)}" if its.rows else "`rows`, each with the columns of the search, all texts"
        return (f"- **`{name}({', '.join([*its.must, *(one + '?' for one in its.optional)])})`** gives {rows}" + (f"; and {told(its.others)}" if its.others else "")
                + "." + (f" {its.about}" if its.about else ""))
    kinds = {**{kind: told for kind, (_, told) in contract.KINDS.items()}, "text": "1 to 64 printable characters",
             "enum": "one of a list: `values: [DAILY, WEEKLY]`", "integer": "a whole number: `minimum: 1, maximum: 30`"}
    places = {**{name: read(name, its) for name, its in contract.READS.items()}, "self": SELF, "contract": str(contract.CONTRACT), "prose": contract._PROSE_TOLD,
              "kinds": "\n".join(f"| `{kind}` | {kinds[kind]} |" for kind in contract.ALL_KINDS), "why": "\n".join(f"- `{why}`: {told}" for why, told in contract.WHY.items()),
              "text_max": f"{contract.TEXT_MAX:,}", "reads_max": str(contract.READS_MAX), "cpu": str(contract.CPU_S["run"]), "memory": str(contract.MEMORY_MB),
              "maps": str(contract.READS["zos_program_map"].most), "looks": str(contract.READS["site_map"].most), "modules": ", ".join(contract.MODULES), "codecs": ", ".join(contract.CODECS)}
    return re.sub(r"<<(\w+)>>", lambda place: places[place[1]], Path(__file__).with_name("site_tools_guide.md").read_text(encoding="utf-8"))


def _ran(project: Path, *words: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(["git", "-C", str(project), *words], capture_output=True, check=False, env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"})
    except OSError as error:
        return subprocess.CompletedProcess(words, 127, b"", f"git cannot be run: {error.strerror}".encode())


def _git(project: Path, *words: str) -> bytes | None:
    done = _ran(project, *words)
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
    """What a tool was given or says in a case: a long line goes on below, and where it is cut it says how much is missing."""
    lines = [part for line in text.split("\n") for part in re.findall(f".{{1,{WIDTH - 1}}}(?: |$)|.{{1,{WIDTH}}}", line) or [""]]
    return lines[:SHOWN_LINES] + ([f"[... {len(lines) - SHOWN_LINES} more lines]"] if len(lines) > SHOWN_LINES else [])


def fact(word: str, text: str) -> list[str]:
    """A line that a person approves by: never cut. What does not fit goes on below the text, where no line of ours begins."""
    return textwrap.wrap(text, WIDTH, initial_indent=f"{word:<9}", subsequent_indent=" " * 9, break_long_words=False, break_on_hyphens=False)


def _differs(old: Sequence[str], now: Sequence[str]) -> list[str]:
    more, less = [one for one in now if one not in old], [one for one in old if one not in now]
    return [line for word, names in (("  NEW:", more), ("  GONE:", less)) if names for line in fact(word, ", ".join(names))]


def halved(tool_py: bytes, found: Mapping[str, Any]) -> list[str]:
    """What the tool says when half of a read is held back, for each read of a case in turn. A person judges it: no code can."""
    out: list[str] = []
    half = runs.when_half_is_held_back(tool_py, found)
    asks = "Here half of one read was held back. Does the text say anything that it cannot know?"
    for text, held in half.texts.items():
        out += [f"**{asks}**", *block(held), "Its text:" if len(held) == 1 else "Its text, the same with half of each of these alone:", *block(shortened(text))]
        asks = "The same with half of another read:"
    if half.left_out:
        out += ["Not shown, or not tried since a run had to be stopped:" if runs.NO_TEXT in half.texts else
                f"With half of these it says other texts. The page has at most {runs.HALVES_MAX} for one kind of read:", *block(half.left_out)]
    if half.too_short:
        out += ["No half of these can be held back, for they have fewer than two lines or rows there:", *block(half.too_short)]
    for name in half.never:
        out += [f"No half of {name} can be held back: " + (
            "it never brings all." if contract.READS[name].never_whole else "no case in which every read succeeds has two of its lines or rows."), ""]
    return out


OWN_TEXT = "What it expects is word for word the tool's own text: ask who has checked it."


def own_words(text: str) -> list[str]:
    """What try writes into must_hold for a text: its first lines."""
    return [line.strip()[:200] for line in text.split("\n") if line.strip()][:CASE_TEXTS]


def expectation(case: Mapping[str, Any], text: str) -> list[str]:
    """Where a case comes from, and whether what it expects is only what the tool says. Compared with the text of now, so no remark in the file counts."""
    own = case["must_hold"] == own_words(text) and not case["must_not_hold"]
    if not case["recorded"]:
        return [OWN_TEXT] if own else []
    lines = {line.strip()[:200] for line in text.split("\n")}
    return [f"Recorded {case['recorded']}. " + (
        OWN_TEXT if own else
        "What it expects is whole lines of the tool's own text: whether somebody confirmed them cannot be seen here." if set(case["must_hold"]) <= lines else
        "What it expects is not just lines of the tool's text: somebody wrote it, or an older tool.py said it.")]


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
        f"Its tool.py has {size}. Its {len(cases)} cases all passed.", ""]
    out += halved(files[1], found)
    out += [f"**{gone} of the earlier cases are gone or ask for something else.**", ""] if gone else []
    out += ["**When no read succeeds, the contract does not end it. It says:**", *block(shortened(lost))] if lost else ["When no read succeeds, the contract ends it.", ""]
    live = [str(number) for number, case in enumerate(found["cases"], 1) if case["recorded"]]
    out += [f"**Real data of the site, visible to all readers of the project, in case {contract.listed(live)}.**", ""] if live else []
    for number, case in enumerate(cases, 1):
        out += ["A user would ask:", *block(shortened(case["question"]))] if case["question"] else []
        again = number > 1 and case["arguments"] == cases[number - 2]["arguments"]
        out += [f"Case {number}, {case['reads']} reads, asked the same. Its text:"] if again else [
            f"Case {number}, {case['reads']} reads. Asked:", *block(shortened(json.dumps(case["arguments"], ensure_ascii=False))), "Its text:"]
        out += block(shortened(case["text"]))
        said_ = expectation(found["cases"][number - 1], case["text"])
        out += [*said_, ""] if said_ else []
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
    if (project / contract.FILES[0]).is_file():  # the folder of one tool: the page is that of the project around it
        project = project.resolve().parent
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
    print(f"{count(len(names))}, all cases passed" + ("" if compare else f"; {path} is written"))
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

    def get(self, kind: str, name: str = NAMED) -> dict[str, Any]:
        """The object of this name; {} where there is none."""
        done = self.call("get", kind, name, "--ignore-not-found", "-o", "json")
        if done.returncode:
            raise Refused(f"{kind} {name} cannot be read: {said(done)}")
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
        where, other = "this folder" if project == Path() else project, f"If another folder is the clone, name that one after {asked}"
        up = _ran(project, "rev-parse", "--show-cdup")
        if up.returncode:
            raise Refused(f"git reads no clone of the project with the tools in {where}. {other}. Git says: {contract.visible(' '.join(up.stderr.decode('utf-8', 'replace').split()))}")
        if (project / os.fsdecode(up.stdout).rstrip("\n")).resolve() == ROOT:  # a fetch here would fetch the release
            raise Refused(f"{where} belongs to this release, and it has no commit {asked}. {other}")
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


def judged(cluster: Cluster, name: str, files: Sequence[bytes], release: str) -> tuple[bytes, list[tuple[str, str]], dict[str, Any] | None]:
    """Its receipt from the pod, or what is wrong: (the place, the words); and the first question in its cases with the arguments of that
    case. Raises Refused where the pod gives no verdict."""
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
        own = next(({"question": case["question"], "arguments": case["arguments"]} for case in answer["cases"] if case.get("question")), None)
        return answer["receipt"].encode(), [], own
    wrong = [contract.Problem(*one) for one in answer["problems"]]
    wrong += [contract.Problem(contract.FILES[2], case["line"], case["failed"]) for case in answer["cases"] if not case["passed"]]
    return b"", [(f"{one.file}{f' line {one.line}' if one.line else ''}", str(one)) for one in wrong] or [("the files", "they did not pass")], None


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


def deploy(asked: str, project: Path, qualify: bool = False, model_id: str = "") -> int:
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
    questions: list[dict[str, Any]] = []
    for name, files in found.items():
        receipt, wrong, own = (b"", [("the folder", files)], None) if isinstance(files, str) else judged(cluster, name, files, release)
        questions += [{"tool": name, **own}] if own else []
        if wrong:
            print(f"  {contract.visible(name)}: NOT live")
            for _, text in wrong[:TOLD_MAX]:
                print("    " + contract.visible(text.replace("\n", " ")), flush=True)
            if len(wrong) > TOLD_MAX:
                there = shlex.quote(str(project))
                print(f"    and {len(wrong) - TOLD_MAX} more. To see all: git -C {there} checkout -q --detach {commit[:12]} && {SELF} check {there}")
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
    if not qualify:
        print(f"The core's qualification with these tools offered: not run. To run it: {SELF} deploy {commit[:12]} {project} --qualify")
    wait_until_seen(cluster, offered)
    if qualify:
        code = qualified(cluster, offered, questions, model_id)
        if left_out:
            print(f"Not live, for they did not pass: {', '.join(one['tool'] for one in left_out)}")
        return code
    return 1 if left_out else 0


def qualified(cluster: Cluster, offered: Mapping[str, str], questions: Sequence[Mapping[str, Any]], model_id: str) -> int:
    """The comparison in an agent pod (eval/site_tool_qualification.py), whose words go to the terminal as they come. 1: the tools cost a row, 3: no
    result. The client of the cluster ends with 1 too, for a connection that broke, so what counts is the last line of the comparison itself."""
    print("The core's qualification without and with these tools. It takes an hour or more; stopping it changes nothing", flush=True)
    words = [cluster.kc, "-n", cluster.namespace, "exec", "-i", "deploy/rag-agent", "-c", "agent", "--", "python3", "-m", "rosetta.eval.site_tool_qualification",
             *(["--model-id", model_id] if model_id else [])]
    last = ""
    with tempfile.TemporaryFile() as given:
        given.write(json.dumps({"tools": dict(offered), "questions": list(questions)}).encode())
        given.seek(0)
        try:
            pod = subprocess.Popen(words, stdin=given, stdout=subprocess.PIPE)
        except OSError as error:
            raise Refused(f"{cluster.kc} cannot be run: {error.strerror}. The tools are live, and nothing was compared") from None
        with pod:
            assert pod.stdout is not None
            try:
                for line in pod.stdout:
                    last = line.decode(errors="replace").rstrip()
                    print(last, flush=True)
            except BaseException:
                pod.kill()
                raise
    if last not in contract.COMPARED.get(pod.returncode, ()):
        print("The core's qualification with these tools offered: no result. The tools are live all the same")
        return 3
    return pod.returncode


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
    """What a person needs to know, a line for each fact. 0 when every tool that is live is offered, or the tools are switched off."""
    cluster = Cluster()
    config, there = cluster.get("configmap"), cluster.get("deployment")
    live, commit = live_of(config), note_of(config, "commit")
    print("Live set: " + (f"{count(len(live))} of commit {commit[:12] or 'unknown'}" if live else "none"))
    for name, where in left_out_of(config):
        print(f"  {name}: not live, {where} did not pass. To see why: {SELF} deploy {commit or 'COMMIT'} DIR, which judges that commit again")
    if not there:
        agent_ = cluster.get("deployment", "rag-agent")
        if agent_ and '"SITE_TOOLS_URL"' not in json.dumps(agent_.get("spec")):
            print("Offered: none, for they are switched off: SITE_TOOLS_ENABLED was not true at the last airgap:deploy")
            return 0
        print(f"Offered: none. Namespace {cluster.namespace} has no {NAMED}. Run airgap:deploy")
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
        print(f"Not known whether the agent reaches the pod and offers the reads, and which groups SITE_TOOL_GROUPS lets have the tools: its own pod cannot be asked ({agent.get('said') or agent['code']})")
    elif "code" in agent["runner"]:
        good = False
        print(f"The agent does not reach the pod, so no user is offered a tool. Look at NetworkPolicy {NAMED} and at the pods of rag-agent")
    if runner.get("ways_out") is None:
        print("Whether the pod reaches anything was not looked at yet: it looks a minute after its start")
    elif runner["ways_out"]:
        print(f"The pod reaches {contract.listed(runner['ways_out'])}, though NetworkPolicy {NAMED} lets it reach nothing: this cluster does not act on it. "
              "The code of a tool still has no network, for its process can open none. Tell the platform team")
    return 0 if good else 1


# ---- author and try

SOCKET = "/tmp/rosetta-author.sock"
HOURS = 8
SENT_MAX, ANSWER_MAX = 1 << 18, 1 << 23  # bytes on the socket: of a draft, of its answer
DRAFT_MAX = 120_000  # characters of a draft on its way: the proxy takes 128 KiB
ANSWER_S = 660.0  # the proxy waits 600 s for an answer
CASE_TEXTS, CASES_MAX = 5, 20  # lines of a text that a case takes over; cases of a tool (contract.cases_form)
KEY = re.compile(r"sk-[A-Za-z0-9_-]{16,200}")


class _Stays(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_: Any) -> None:
        """A key goes to the address that a person named, and nowhere else."""


class Sender:
    """The one that holds the key: it can send a draft with it and nothing else."""

    def __init__(self, url: str, key: str, ca_file: str) -> None:
        self._url, self._key = url, key
        try:
            tls = ssl.create_default_context(cafile=ca_file or None)
        except (OSError, ssl.SSLError):
            raise Refused(f"{ca_file} holds no certificates that can be read") from None
        self._web = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=tls), _Stays())

    def send(self, draft: str) -> dict[str, Any]:
        """The agent's answer, or {code, told}. No text here has the key, or a word that a server sent beside its answer."""
        asked = urllib.request.Request(self._url + "/api/chat/completions", draft.encode("ascii"),
                                       {"Authorization": f"Bearer {self._key}", "Content-Type": "text/plain"}, method="POST")
        try:
            with self._web.open(asked, timeout=ANSWER_S) as reply:
                raw = reply.read(ANSWER_MAX + 1)
            answer = json.loads(json.loads(raw)["choices"][0]["message"]["content"])
            if isinstance(answer, dict) and len(raw) <= ANSWER_MAX:
                return answer
            return {"code": "no_answer", "told": "Open WebUI answered in a form that is none of a draft. Is this the address of Rosetta?"}
        except urllib.error.HTTPError as error:
            error.close()
            return {"code": f"http_{error.code}", "told": {
                400: "Open WebUI did not take the draft (HTTP 400). The usual cause is that no group of its author may use the model Rosetta - Medium, with which every draft "
                     "is sent: an admin gives that access (docs/deploy.md#owui-model-rows). If one may, tell the operators: that model may be missing or switched off.",
                401: "Open WebUI does not know this API key any more.",
                403: "Open WebUI refused the key. Its owner must be in a group that may make keys, and the operator must have named authors (SITE_TOOL_AUTHOR_GROUPS)."
            }.get(error.code, f"Open WebUI answered with HTTP {error.code}. Try again, or tell the operators.")}
        except (ssl.SSLError, urllib.error.URLError) as error:
            untrusted = isinstance(error if isinstance(error, ssl.SSLError) else error.reason, ssl.SSLCertVerificationError)
            return {"code": "no_answer", "told": "The certificate of this address is not trusted. Name the site's CA with --ca-file" if untrusted
                    else "No answer from Open WebUI. Look at the address and the network."}
        except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError, RecursionError):
            return {"code": "no_answer", "told": "No answer from Open WebUI that can be read. Try again."}


def token_of(raw: bytes) -> tuple[str, str]:
    """The name of the tool and the draft as it is sent; raises ValueError for anything that is no draft. Made anew from the four fields, so
    that whoever may open the socket can put nothing else before the key."""
    try:
        asked = json.loads(raw)
        name, files, arguments, question = (asked[one] for one in ("name", "files", "arguments", "question"))
        fits = len(asked) == 4 and isinstance(name, str) and contract.NAME.fullmatch(name) and isinstance(files, list) and len(files) == 2
        bare = [base64.b64encode(base64.b64decode(one, validate=True)).decode() for one in files]
    except (binascii.Error, KeyError, TypeError, RecursionError):
        raise ValueError("form") from None
    if not (fits and isinstance(arguments, dict) and isinstance(question, str)):
        raise ValueError("form")
    sent = json.dumps({"name": name, "files": bare, "arguments": arguments, "question": question}, ensure_ascii=False).encode()
    return name, base64.urlsafe_b64encode(sent).decode().rstrip("=")


def _way(path: str, *owners: int) -> None:
    """Refuses a socket in a folder of another account, which could put its own there and get the drafts."""
    folder = Path(path).resolve().parent
    for one in (folder, *folder.parents):
        if (owner := one.stat().st_uid) not in (0, os.getuid(), *owners):
            raise Refused(f"{one} belongs to account {owner}, which could take the place of {path}. Take another place with --socket, here and for the other command")


@contextlib.contextmanager
def listening(path: str, group: str) -> Iterator[socket.socket]:
    """A socket that this account and the members of `group` can open, and nobody else at any moment. Gone afterwards."""
    try:
        whose = grp.getgrnam(group).gr_gid
    except KeyError:
        raise Refused(f"this machine has no group {group}. Name the one of the account that the models work under") from None
    with contextlib.suppress(FileNotFoundError):
        _way(path)
        there = os.lstat(path)
        with socket.socket(socket.AF_UNIX) as probe:
            if not stat.S_ISSOCK(there.st_mode) or there.st_uid != os.getuid():
                raise Refused(f"{path} is there and is not yours. Take another place with --socket")
            if probe.connect_ex(path) == 0:
                raise Refused(f"another author has {path} open. Stop it, or take another place with --socket, here and for try")
        os.unlink(path)
    with socket.socket(socket.AF_UNIX) as door:
        before_ = os.umask(0o177)
        try:
            door.bind(path)
        except OSError as error:
            raise Refused(f"{path} cannot be made: {error.strerror}") from None
        finally:
            os.umask(before_)
        try:
            try:
                os.chown(path, -1, whose)
                os.chmod(path, 0o660)
            except PermissionError:
                raise Refused(f"you are not in group {group}, so you cannot let it in. Ask the administrator of this machine") from None
            door.listen(4)
            yield door
        finally:
            with contextlib.suppress(OSError):
                os.unlink(path)


def _all(end: socket.socket, most: int, seconds: float) -> bytes:
    """What the other end wrote until it closed its half; b"" for more than `most`."""
    until, data = time.monotonic() + seconds, bytearray()
    while len(data) <= most:
        end.settimeout(max(0.01, until - time.monotonic()))
        more = end.recv(1 << 16)
        if not more:
            return bytes(data)
        data += more
    return b""


def lend(door: socket.socket, sender: Sender, until: float) -> str:
    """Takes one draft after the other until the time is over or the key is refused, and returns why it ended. A line for each, without data."""
    while (left := until - time.monotonic()) > 0:
        door.settimeout(left)
        try:
            end, _ = door.accept()
        except socket.timeout:  # noqa: UP041  (Python 3.9 hosts)
            break
        name, answer = "", {"code": "no_draft", "told": "That was no draft. Send it with the try command of this release."}
        with end, contextlib.suppress(OSError):  # who went away gets no answer
            with contextlib.suppress(ValueError):
                name, draft = token_of(_all(end, SENT_MAX, 10.0))
                answer = sender.send(draft) if len(draft) <= DRAFT_MAX else {"code": "too_large", "told": "The arguments and the files are too large to be sent."}
            version = str(answer.get("version", ""))
            came = (str(answer["code"]) if "code" in answer else "not as it has to be" if answer.get("problems") else "answered" if answer.get("text") else "no text")
            print(contract.visible(f"{time.strftime('%H:%M:%S')}  {name or 'not a draft'}{f' {version[:16]}' if version else ''}: {came[:40]}"), flush=True)
            end.settimeout(30.0)
            end.sendall(json.dumps(answer).encode())
        if answer.get("code") in ("http_401", "http_403", "key_too_old"):
            return str(answer["told"])
    return f"{HOURS} hours are over."


def author(url: str, group: str, path: str, ca_file: str) -> int:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.path.strip("/") or parts.query or parts.fragment:
        raise Refused("--url is the address of Open WebUI, such as https://docs.example.com")
    if not sys.stdin.isatty():
        raise Refused("author asks a person for the key, at a terminal")
    # No copy of this process on a disk, and no other program of this account reads its memory.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0):  # PR_SET_DUMPABLE
        raise Refused("this machine does not let a process keep its memory to itself")
    with listening(path, group) as door:
        key = getpass.getpass("API key (Open WebUI: Settings, Account; not shown): ").strip()
        if not KEY.fullmatch(key):
            raise Refused("that is no API key of Open WebUI: one begins with sk-")
        print(f"The members of group {group} can now try drafts with your rights, for {HOURS} hours at most. z/OS and the logs see the reads as yours.\n"
              f"What they read is written into the tool's folder, and with it all readers of the project see it.\n"
              f"Ctrl-C ends it. A new key in Open WebUI ends this one everywhere.", flush=True)
        try:
            why = lend(door, Sender(f"https://{parts.netloc}", key, ca_file), time.monotonic() + HOURS * 3600)
        except KeyboardInterrupt:
            why = "Stopped."
    print(f"{why} Nobody can use the key here any more")
    return 0


def _asked(path: str, request: Mapping[str, Any]) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX) as end:
        try:
            end.settimeout(10.0)
            end.connect(path)
            owner = struct.unpack("3i", end.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
        except PermissionError:
            raise Refused(f"this account may not open {path}: it has to be in the group that the author named (--group), since its last login") from None
        except OSError:
            raise Refused(f"nobody lends the right to try drafts here ({path}). A person starts it with: {SELF} author --url URL --group GROUP") from None
        _way(path, owner)
        with contextlib.suppress(KeyError):
            print(f"With the rights of {pwd.getpwuid(owner).pw_name}")
        try:
            end.sendall(json.dumps(request).encode())
            end.shutdown(socket.SHUT_WR)
            answer = json.loads(_all(end, 6 * ANSWER_MAX, ANSWER_S + 40))
        except (OSError, ValueError):
            raise Refused("the author's program ended or gave no answer. Nothing is known of this draft") from None
    if not isinstance(answer, dict) or "code" in answer:
        raise Refused(contract.visible(str(answer.get("told"))) if isinstance(answer, dict) else "that was no answer to a draft")
    return answer


def _yaml(value: object) -> str:
    """JSON, which YAML reads too, with an escape for each character that a file of a tool may not show."""
    return "".join(f"\\U{ord(char):08X}" if char > "~" and unicodedata.category(char) in ("Cc", "Cf", "Cn", "Co", "Zl", "Zp") or char == "\x7f" else char
                   for char in json.dumps(value, ensure_ascii=False))


RECORDED = ("# Real data of the site, recorded {day} by try: all readers of the project see it. No secret may stand in it.\n"
            f"# {OWN_TEXT} Correct what is wrong and keep only the words that decide,\n"
            "# then take these two lines out. Try leaves a case alone whose must_hold is not just the tool's own text.\n")


def case_of(answer: Mapping[str, Any], question: str = "") -> str:
    """The call as an entry of cases.yaml: what was asked, all that was read, and the first lines of the text. `question`: that of the case before it."""
    reads = []
    for one in answer["reads"]:
        its = dict(one["answer"])
        beside = {key: its.pop(key) for key in ("ok", "why", "whole", "told") if key in its}
        reads.append({"read": one["read"], "arguments": one["arguments"], **{key: value for key, value in beside.items() if value != ""}, **({"gives": its} if beside["ok"] else {})})
    day = str(answer["now"])[:10]
    return "".join([RECORDED.format(day=day), f"- arguments: {_yaml(answer['arguments'])}\n", f"  question: {_yaml(question)}\n" if question else "",
                    f"  recorded: {_yaml(day)}\n  now: {_yaml(answer['now'])}\n", "  reads:\n" if reads else "  reads: []\n", *(f"    - {_yaml(one)}\n" for one in reads),
                    "  must_hold:\n", *(f"    - {_yaml(one)}\n" for one in own_words(answer["text"]))])


def _cases(folder: Path) -> bytes:
    path = folder / contract.FILES[2]
    data = path.read_bytes() if path.is_file() else b""
    return data if data.strip() else b""


def _without(was: bytes, case: Mapping[str, Any]) -> bytes:
    """cases.yaml without this entry and what try wrote above it. In a list of the form that try writes, each entry begins at the left."""
    lines, ours = was.splitlines(keepends=True), RECORDED.format(day=case["recorded"]).encode().splitlines(keepends=True)
    first, last = case["line"] - 1, case["line"]
    while last < len(lines) and (not lines[last].strip() or lines[last][:1] in b" \t"):
        last += 1
    while first and lines[first - 1] in ours:
        first -= 1
    return b"".join(lines[:first] + lines[last:])


def _left(folder: Path, files: Sequence[bytes], was: bytes, answer: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str, bool]:
    """(the case that try wrote for this call, "", True) when nothing would be lost with it. One whose expectation is not what the tool of now
    says of the recorded reads was corrected, or the tool was changed: it stays, with (None, what to tell, whether all of it holds)."""
    cases = runs.read([*files, was], folder.name)["cases"] if was else []
    same = [number for number, case in enumerate(cases) if case["recorded"] and case["arguments"] == answer["arguments"]]
    if not same:
        return None, "", True
    judged_ = runs.judge([*files, was], folder.name)["cases"]
    for number in same:
        case, now = cases[number], judged_[number]
        if was.splitlines()[case["line"] - 1].startswith(b"- ") and case["must_hold"] == own_words(now["text"]) and not case["must_not_hold"]:
            continue
        holds = all(one in answer["text"] for one in case["must_hold"]) and not any(one in answer["text"] for one in case["must_not_hold"])
        told = "" if holds and now["passed"] else "; the text of now does not hold it" if not holds else "; with the recorded reads the tool does not hold it"
        return None, (f"No case was written: case {number + 1} has the same arguments. Kept your expectation{told}. Correct tool.py, or must_hold where that is wrong. "
                   "To record this call anew, take the case out first"), holds and now["passed"]
    return cases[same[-1]], "", True


def recorded(folder: Path, files: Sequence[bytes], answer: Mapping[str, Any]) -> tuple[bool, str]:
    """Adds the case to cases.yaml when it holds there. Whether the file has a case of this call that holds, and what became of it."""
    path = folder / contract.FILES[2]
    if answer.get("reads") is None:
        return False, "No case was written: what was read is too large for one. Ask for less"
    was = _cases(folder)
    old, kept, good = _left(folder, files, was, answer)
    if kept:
        return good, contract.visible(kept)
    base = _without(was, old) if old else was
    now = base + (b"" if not base or base.endswith(b"\n") else b"\n") + case_of(answer, old["question"] if old else "").encode()
    verdict = runs.judge([*files, now], folder.name)
    wrong = [str(contract.Problem(*one)) for one in verdict["problems"]] or [one["failed"] for one in verdict["cases"][-1:] if not one["passed"]]
    if wrong:
        return False, f"No case was written, for with it: {contract.visible(wrong[0])[:300]}"
    new_ = path.with_name(f".{path.name}.{os.getpid()}")
    try:
        new_.write_bytes(now)
        if _cases(folder) != was:
            new_.unlink()
            return False, f"No case was written: {path} was changed at the same time. Try again"
        os.replace(new_, path)
    except OSError as error:
        with contextlib.suppress(OSError):
            new_.unlink()
        return False, f"No case was written: {path} cannot be changed ({error.strerror})"
    return True, (f"{path} has this call as case {len(verdict['cases'])}{', in place of the one with the same arguments' if old else ''}. "
                  "What it expects is the tool's own text: correct it where it is wrong, and see that no secret stands in the case")


def try_draft(folder: Path, given: Sequence[str], question: str, path: str) -> int:
    folder = folder.resolve()
    try:
        files = [(folder / file).read_bytes() for file in contract.FILES[:2]]
    except OSError as error:
        raise Refused(f"{folder} is no folder of a tool: {error.strerror}. Begin with: {SELF} new site_NAME") from None
    try:
        if why := runs.walls():
            raise runs.NoWalls(why)
        cases = _cases(folder)
        found = runs.read([*files, cases] if cases else files, folder.name)
        if found["problems"] or len(found["cases"]) >= CASES_MAX:
            for one in found["problems"]:
                print(contract.visible(str(contract.Problem(*one)).replace("\n", " ")))
            print(f"Nothing was sent. The call becomes a case of {contract.FILES[2]}, so that file has to be right and to have room: at most {CASES_MAX}")
            return 1
        form = found["tool"]["arguments"]
        arguments: dict[str, Any] = {}
        for one in given:
            name, there, value = one.partition("=")
            if not there or name in arguments:
                raise Refused(f"{one[:40]}: an argument is NAME=VALUE, each once")
            arguments[name] = int(value) if form.get(name, {}).get("kind") == "integer" and re.fullmatch(r"-?[0-9]{1,9}", value) else value
        if wrong := contract.arguments_problem(found["tool"], arguments):
            print(wrong)
            return 1
        answer = _asked(path, {"name": folder.name, "files": [base64.b64encode(one).decode() for one in files], "arguments": arguments, "question": question})
        for one in answer.get("problems") or []:
            print(contract.visible(str(contract.Problem(*one)).replace("\n", " ")))
        for key in ("text", "told", "basis"):
            if answer.get(key):
                print(contract.visible(str(answer[key])))
        if not answer.get("text"):
            return 1
        good, told = recorded(folder, files, answer)
        print(told)
    except runs.NoWalls as error:
        raise Refused(f"{error}. Nothing was sent") from None
    except runs.Stopped:
        raise Refused("this machine ended the process of a tool, or could not begin it: it may lack memory. Run it again") from None
    except ModuleNotFoundError:
        raise Refused("this Python lacks PyYAML, which tool.yaml needs") from None
    except (KeyError, TypeError, IndexError):
        raise Refused("the answer is not one of this release. Is the site on the same release as these commands?") from None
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
    living.add_argument("--qualify", action="store_true", help="then compares the core's qualification without and with the live tools")
    living.add_argument("--model-id", default="", metavar="ID", help="the model of the models file that --qualify asks; by default its first")
    commands.add_parser("status", help="what is offered, what is not and why")
    lending = commands.add_parser("author", help="lends the right to try drafts to the account that the models work under")
    lending.add_argument("--url", required=True, help="the address of Open WebUI")
    lending.add_argument("--group", required=True, help="the group of that account on this machine")
    lending.add_argument("--ca-file", default="", metavar="FILE", help="the CA of the address, where this machine does not trust it")
    trying = commands.add_parser("try", help="one call of a tool that is not live yet, on live data")
    trying.add_argument("folder", type=Path, metavar="FOLDER")
    trying.add_argument("given", nargs="*", metavar="NAME=VALUE")
    trying.add_argument("--question", default="", metavar="TEXT", help="words beside the arguments, such as the z/OS system at a site with several")
    for one in (lending, trying):
        one.add_argument("--socket", default=SOCKET, metavar="PATH", help=f"by default {SOCKET}")
    commands.add_parser("after-a-release").add_argument("release")  # for airgap:deploy
    asked = parser.parse_args(argv)
    if asked.command == "deploy" and bool(asked.commit) is asked.none:
        parser.error("deploy takes a COMMIT, or --none")
    if asked.command == "deploy" and (asked.none and asked.qualify or asked.model_id and not (asked.qualify and re.fullmatch(r"[a-z0-9][a-z0-9-]*", asked.model_id))):
        parser.error("--qualify goes with a COMMIT, and --model-id, the id of a model, with --qualify")
    try:
        if asked.command == "new":
            return new(asked.name, asked.project)
        if asked.command == "check":
            return check(asked.project, asked.base, asked.compare)
        if asked.command == "status":
            return status()
        if asked.command == "author":
            return author(asked.url, asked.group, asked.socket, asked.ca_file)
        if asked.command == "try":
            return try_draft(asked.folder, asked.given, asked.question, asked.socket)
        if asked.command == "after-a-release":
            return after_a_release(asked.release)
        return deploy_none() if asked.none else deploy(asked.commit, asked.project, asked.qualify, asked.model_id)
    except Refused as refused:
        print(f"site_tools.py: {refused}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if asked.command in ("author", "try"):
            print("site_tools.py: stopped", file=sys.stderr)
            return 130
        print(f"site_tools.py: stopped. The live set is whole, as it was or as it was to be. Look with: {SELF} status", file=sys.stderr)
        return 130


if __name__ == "__main__":
    if sys.argv[1:2] == ["status"]:  # `status | head` ends quietly
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    sys.exit(main())
