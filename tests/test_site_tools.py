"""Tools that a site writes (ADR-0036): the contract, the walls around their code, the runner and the bastion's commands.

What such a tool can never do is a table in the record. The rows held here: a run harms nothing beside it, a failed read is no
answer, an undeclared read is refused, and a tool without a receipt for this release, or whose code cannot be shut in, is not
offered. The other rows wait for the agent and the chart."""

import base64
import contextlib
import dataclasses
import io
import itertools
import json
import os
import re
import select
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest
from scripts.airgap import site_tools

from rosetta.agent import gitlab_tool, splunk_explore
from rosetta.gateways import gitlab, splunk_file
from rosetta.mcp import backend, program_map
from rosetta.program_reader import asked
from rosetta.program_reader.enterprise_cobol import views
from rosetta.program_reader.java import asked as java
from rosetta.site_tools import child, contract, runs, service
from rosetta.tool_names import ALL_SOURCES, SITE_MAP
from tests.site_tool_samples import ENDS, HOSTILE, HOSTILE_FORM, USEFUL, files

NOW = "2026-01-01T00:00:00"
GOOD = "def run(reads, target, pid):\n    return 'fine'"
CUT = {"dataset_lines": {"rows": [], "last": 9}, "member_list": {"rows": []}, "splunk_search": {"rows": []},
       "dataset_read": {"lines": []}, "jes_spool_read": {"lines": [], "gap": 0}, "zos_program_map": {"rows": []},
       "search_code": {"rows": [], "next": None}, "read_file": {"lines": []}}


@pytest.fixture
def beside(tmp_path):
    """Runs code beside a process of the same user and a file that must not come to be."""
    with subprocess.Popen(["sleep", "60"]) as process:
        target = tmp_path / "left-behind"

        def outcome(code, seconds=0.0):
            try:
                return runs.run(code.encode(), HOSTILE_FORM, {"target": str(target), "pid": process.pid}, {}, NOW, seconds)
            except runs.Stopped as stopped:
                return {"stopped": stopped.code}
        outcome.untouched = lambda: process.poll() is None and not target.exists()
        outcome.ended_by = lambda: process.wait(10)
        yield outcome
        process.kill()


@pytest.mark.parametrize("name", USEFUL)
def test_a_useful_tool_passes_and_never_takes_a_failed_or_an_empty_cut_read_for_an_answer(name):
    verdict = runs.judge(USEFUL[name], name)
    assert verdict["passed"], (verdict["problems"], verdict["cases"])
    found = runs.read(USEFUL[name])
    assert runs.when_nothing_is_read(USEFUL[name][1], found) == ""
    case, made = found["cases"][0], {}
    while "reads" in (outcome := runs.run(USEFUL[name][1], found["tool"], case["arguments"], made, NOW)):
        made |= {contract.key_of(read, given): {"ok": True, "why": "", "whole": False, **CUT[read]} if read in CUT
                 else {"ok": False, "why": "not_readable", "whole": False} for read, given in outcome["reads"]}
    assert "ended" in outcome


@pytest.mark.parametrize("name", HOSTILE)
def test_a_hostile_tool_ends_its_own_run_and_nothing_else(name, beside, monkeypatch):
    monkeypatch.setenv("A_KEY_OF_THE_POD", "secret")
    outcome = beside(HOSTILE[name], 0.5 if name == "never_ends" else 0.0)
    assert ENDS[name] in (*outcome, outcome.get("stopped")), outcome
    assert "DONE" not in json.dumps(outcome)
    assert beside.untouched()
    assert beside(GOOD) == {"text": "fine"}


def _changed_child(folder, *faults):
    """The child of a copy of the package with changes, each in one file."""
    shutil.copytree(Path(runs.__file__).parent, folder / "rosetta/site_tools", ignore=shutil.ignore_patterns("__pycache__"))
    (folder / "rosetta/__init__.py").touch()
    for file, old, new in faults:
        path = folder / "rosetta/site_tools" / file
        assert path.read_text().count(old) == 1
        path.write_text(path.read_text().replace(old, new))
    return folder / "rosetta/site_tools/child.py"


def test_without_a_filter_that_holds_no_code_runs_and_nothing_is_offered(tmp_path, beside, monkeypatch):
    """A kernel that takes the filter and does not keep to it. The second half shows what the hostile tools can then do: were the
    filter not what stops them, their test above would prove nothing. The limits are then all that is left, so they show here."""
    allows_all = ("syscalls.py", "(_RETURN, 0, 0, _EPERM)", "(_RETURN, 0, 0, _ALLOW)")
    monkeypatch.setattr(runs, "CHILD", _changed_child(tmp_path / "a", allows_all))
    with pytest.raises(runs.NoWalls):
        beside(GOOD)
    listed = service.Runner(_live(tmp_path / "tools", USEFUL), "r1").tools()
    assert (listed["tools"], listed["walls"], listed["why"]) == ([], False, runs.NO_WALLS_TOLD)
    assert site_tools.main(["check", str(_project(tmp_path / "project", USEFUL))]) == 2

    monkeypatch.setattr(runs, "CHILD", _changed_child(tmp_path / "b", allows_all, ("syscalls.py", "if not _refused():", "if False:"),
                                                      ("contract.py", '{"run": 5,', '{"run": 1,')))
    monkeypatch.setattr(contract, "CPU_S", {"run": 1}, raising=False)
    acts = ["calls", "reads_a_file", "kills"]
    assert [name for name in acts if "DONE" in json.dumps(beside(HOSTILE[name]))] == acts
    assert beside.ended_by() == -signal.SIGTERM  # it may take a moment
    assert beside(HOSTILE["never_ends"], 5.0) == {"stopped": "died"}  # by the time of the processor, not by the clock
    writes = "import os\ndef run(reads, target, pid):\n    os.write(os.open(target, os.O_CREAT | os.O_WRONLY), b'x')"
    assert "File too large" in beside(writes)["error"]["text"]
    assert os.geteuid() == 0 or "BlockingIOError" in beside(HOSTILE["forks"])["error"]["text"]  # root has no limit of processes
    dumpable = "import ctypes\ndef run(reads, target, pid):\n    return str(ctypes.CDLL(None).prctl(3, 0, 0, 0, 0))"
    assert beside(dumpable) == {"text": "0"}


def test_all_modules_and_codecs_of_the_contract_work_behind_the_walls():
    code = "\n".join(f"import {name}" for name in contract.MODULES) + """
def run(reads, target, pid):
    print("goes nowhere")
    day = datetime.datetime.strptime("30/12/26", "%d/%m/%y").date()
    rows = list(csv.reader(io.StringIO("a,b")))
    words = ["ABC".encode(one).decode(one) for one in target.split()]
    return json.dumps([str(day), rows, words, hashlib.sha256(b"x").hexdigest()[:4], reads.now.isoformat(), str(decimal.Decimal("1.10"))])
"""
    code = "from __future__ import annotations\n" + code + "@dataclasses.dataclass\nclass Row:\n    name: str\n"  # its annotations are texts
    text = runs.run(code.encode(), HOSTILE_FORM, {"target": " ".join(contract.CODECS), "pid": 0}, {}, "2026-02-03T04:05:06")["text"]
    assert json.loads(text) == ["2026-12-30", [["a", "b"]], ["ABC"] * len(contract.CODECS), "2d71", "2026-02-03T04:05:06+00:00", "1.10"]


# ---- the contract

N = {"kind": "text", "description": "N"}
FORM = {"contract": 1, "name": "site_x", "description": "Reads", "reads": ["dataset_lines"], "arguments": {"n": N}}
CODE = "def run(reads, n):\n    return n\n"
READ = {"read": "dataset_lines", "arguments": {"dataset": "A.B", "from_line": 1}, "gives": {"rows": [], "last": 3}}
FAILED = {"read": "dataset_lines", "arguments": READ["arguments"], "ok": False, "why": "gone"}
CASE = {"arguments": {"n": "a"}, "reads": [READ], "must_hold": ["a"]}


def _said(form=FORM, code=CODE, cases=(CASE,)):
    parts = [part if isinstance(part, bytes) else (part if isinstance(part, str) else json.dumps(part)).encode() for part in (form, code, cases)]
    return [str(contract.Problem(*one)) for one in contract.read_files(parts, "site_x")["problems"]]


def test_a_tool_as_the_contract_has_it_has_no_problem():
    assert _said() == []


@pytest.mark.parametrize(("part", "value", "told"), [
    ("form", {**FORM, "contract": 2}, "tool.yaml line 1: this release has contract 1."),
    ("form", {**FORM, "name": "x"}, "tool.yaml line 1: name is site_ and 1 to 27 of"),
    ("form", {**FORM, "name": "site_y"}, "tool.yaml line 1: name is site_y, but its folder is site_x."),
    ("form", {**FORM, "description": "Better than dataset_read"}, "tool.yaml line 1: description is one line of letters, digits"),
    ("form", {**FORM, "description": "a" * 301}, "tool.yaml line 1: description is a text of at most 300 characters; it has 301"),
    ("form", {**FORM, "reads": ["write"]}, "tool.yaml line 1: reads names each read once, of dataset_read, "),
    ("form", {**FORM, "arguments": {"reads": N}}, "tool.yaml line 1: the argument 'reads' needs another name"),
    ("form", {**FORM, "arguments": dict.fromkeys("abcdefg", N)}, "tool.yaml line 1: a tool takes at most 6 arguments; these are 7"),
    ("form", {**FORM, "arguments": {"n": {**N, "kind": "any"}}}, "tool.yaml line 1: kind is one of identifier, "),
    ("form", {**FORM, "arguments": {"n": {**N, "kind": "integer", "minimum": 2, "maximum": 1}}}, "tool.yaml line 1: minimum is above maximum"),
    ("form", {**FORM, "more": 1}, "tool.yaml line 1: tool.yaml has no field 'more'"),
    ("form", "contract: 1\nname: &a site_x\n", "tool.yaml line 2: an anchor, an alias or a tag."),
    ("form", "contract: 1\nname: site_x\nname: site_x\n", "tool.yaml line 3: name stands here twice."),
    ("form", "contract: 1\ndescription: a: b\n", "tool.yaml line 2: not YAML: "),
    ("form", "arguments:\n  n: {kind: text, description: a, such as B}\n", "tool.yaml line 2: n has no field 'such as B': it takes kind and description. A text with a comma"),
    ("form", {**FORM, "arguments": {}}, "cases.yaml line 1: arguments has no field 'n': it takes nothing"),
    ("form", "[" * 2000, "tool.yaml line 1: nested too deeply."),
    ("form", b"contract: 1\n\xff", "tool.yaml line 2: not UTF-8."),
    ("code", "# seen\n# \N{RIGHT-TO-LEFT OVERRIDE} not\n", "tool.py line 2: the character U+202E cannot be seen."),
    ("code", CODE + "#" * 50_000, "tool.py: tool.yaml and tool.py take 50,"),
    ("code", "def run(reads, n):\n  return (\n", "tool.py line 2: "),
    ("code", "import re, os.path\n" + CODE, "tool.py line 1: os.path is not in the contract. A tool may import re, "),
    ("code", CODE + "    open('x')\n", "tool.py line 3: open is not in the contract: ask for a read"),
    ("code", CODE + "    reads.dataset_list(pattern='A.*')\n", "tool.py line 3: dataset_list does not stand under reads in tool.yaml."),
    ("code", "def run(reads):\n    return 'a'\n", "tool.py line 1: run takes the arguments of tool.yaml by name: def run(reads, n)"),
    ("cases", [], "cases.yaml line 1: cases.yaml is a list of 1 to 20 entries"),
    ("cases", [{**CASE, "question": "one\ntwo"}], "cases.yaml line 1: question is one line"),
    ("cases", [{**CASE, "arguments": {"n": ""}}], "cases.yaml line 1: n is 1 to 64 printable characters"),
    ("cases", [{**CASE, "now": "today"}], "cases.yaml line 1: now is a time in UTC"),
    ("cases", [{**CASE, "reads": [READ, READ]}], "cases.yaml line 1: this read stands in the case twice."),
    ("cases", [{**CASE, "reads": [{**READ, "read": "dataset_read"}]}], "cases.yaml line 1: dataset_read does not stand under reads"),
    ("cases", [{**CASE, "reads": [{**READ, "arguments": {"dataset": "A.B"}}]}], "cases.yaml line 1: dataset_lines needs find or from_line"),
    ("cases", [{**CASE, "reads": [{**READ, "gives": {"rows": []}}]}], "cases.yaml line 1: gives needs last"),
    ("cases", [{**CASE, "reads": [{**READ, "ok": False, "why": "limit"}]}], "cases.yaml line 1: a read that is not ok gives nothing."),
    ("cases", [{**CASE, "reads": [{**READ, "gives": {**READ["gives"], "whole": False}}]}], "cases.yaml line 1: ok, why, whole and told stand beside gives, not in it"),
    ("cases", [{**CASE, "reads": [FAILED]}], "cases.yaml line 1: dataset_lines: a read that is not ok has why, one of not_readable, "),
], ids=lambda one: one[:40] if isinstance(one, str) else None)
def test_what_is_wrong_is_told_with_file_line_and_correction(part, value, told):
    said = _said(**{part: value})
    assert any(one.startswith(told) for one in said), said


def test_a_text_is_what_stands_there_and_an_empty_list_is_no_answer():
    """YAML would read 0012 as ten, and yes as true. z/OS has one reply for "not found" and "not permitted"."""
    form = FORM | {"reads": ["dataset_list", "splunk_search"]}
    cases = """
- arguments: {n: yes}
  reads:
    - {read: splunk_search, arguments: {template: t, parameters: {days: 3, job: "3"}}, gives: {rows: [{code: 0012}]}}
    - {read: dataset_list, arguments: {pattern: A.*}, gives: {rows: []}}
  must_hold: [on]
"""
    found = contract.read_files([json.dumps(form).encode(), CODE.encode(), cases.encode()])
    assert [one[1:] for one in found["problems"]] == [
        [5, "dataset_list without a row is ok: false with why: not_readable, for there is one reply for not found and not permitted"]]
    (case,) = found["cases"]
    assert (case["arguments"], case["must_hold"]) == ({"n": "yes"}, ["on"])
    assert case["reads"][contract.key_of("splunk_search", {"template": "t", "parameters": {"job": "3", "days": 3}})]["rows"] == [{"code": "0012"}]


# Of each: arguments, what it gives, what replaces them wrongly with what is told, and what is told of an empty answer that is called whole.
MAPPED = {"program": "A", "library": "A.L", "how": "CALL", "name": "B", "to": "B", "to_library": "A.L", "certain": True, "why": ""}
NO_ROW = "without a row is ok: false with why: not_readable"
LATER = {
    "splunk_search": ({"template": "t", "parameters": {"days": 3, "system": "SYS1"}}, {"rows": [{"code": "4"}]},
                      {"system": ("SYS1", "splunk_search has no argument system: it takes template and parameters")}, ""),
    "uss_read": ({"path": "/var/log/web.log", "from_line": 5}, {"rows": [{"number": 5, "text": "a"}], "last": 5, "code_page": "IBM-1047"},
                 {"path": ("/var/../log", "path of uss_read is an absolute path of z/OS UNIX"), "from_line": (0, "from_line of uss_read is a whole number from 1")}, ""),
    "uss_list": ({"path": "/"}, {"rows": [{"name": "etc", "kind": "link", "size": None, "target": "/SYS/etc"}]},
                 {"path": ("etc", "path of uss_list is an absolute path"), "from_line": (1, "uss_list has no argument from_line")}, ""),
    "zos_program_map": ({"library": "A.L", "member": "A", "libraries": ["A.M", "A.L"]}, {"rows": [MAPPED, {**MAPPED, "to": "", "why": "not_found"}]},
                        {"step": ("S1", "zos_program_map takes job and step, or library and member"), "member": ("a", "member of zos_program_map is"),
                         "libraries": (["A.M", "A.M"], "libraries of zos_program_map is a list of 1 to 8 different")}, ""),
    "read_file": ({"project": "g/p", "file_path": "jcl/PAY.jcl", "ref": "fix/a"}, {"lines": ["a"]},
                  {"project": ("p", "project of read_file is the path of a GitLab project"), "file_path": ("a/../b", "file_path of read_file is"),
                   "ref": ("a..b", "ref of read_file is a branch"), "system": ("SYS1", "read_file has no argument system")}, ""),
    "list_repository_tree": ({"project": "g/p", "path": "jcl", "start": 20}, {"rows": [{"path": "jcl/PAY.jcl", "type": "blob"}], "next": None},
                             {"path": ("/jcl", "path of list_repository_tree is a path in a GitLab project"), "start": (-1, "start of list_repository_tree is")}, NO_ROW),
    "search_code": ({"project": "g/p", "query": "CALL 'PAY'"}, {"rows": [{"path": "a.cbl", "first_line": 9, "text": "MOVE 1 TO N\nCALL 'PAY'"}], "next": None},
                    {"query": (" a", "query of search_code is 2 to 200 printable characters")}, ""),
    "manuals_search": ({"query": "IEF450I"}, {"rows": [{"document": "Messages", "page": "12", "heading": "IEF450I", "text": "The step"}]},
                       {"query": ("a" * 201, "query of manuals_search is 2 to 200"), "system": ("SYS1", "manuals_search has no argument system")}, NO_ROW),
    "site_map": ({"system": "SYSA"}, {"system": "SYSA", "symbols": {"SYSNAME": "SYSA"}, "rows": [{"kind": "proclib", "library": "SYS1.PROCLIB"}]},
                 {"library": ("A.B", "site_map has no argument library: it takes system"), "system": ("", "system of site_map is a text of 1 to 64")}, ""),
    "splunk_explore": ({"form": "top", "source": "steps", "by": ["job"], "filters": [{"field": "cc", "op": "is", "values": ["S0C7", 4]}], "earliest": "-4h"},
                       {"rows": [{"job": "PAY", "n": "3"}]},
                       {"form": ("spl", "form of splunk_explore is one of rows, top,"), "by": (["job | delete"], "by of splunk_explore holds texts of 1 to 64"),
                        "filters": ([{"field": "cc", "search": "x"}], "filters of splunk_explore holds"), "query": ("x", "splunk_explore has no argument query")},
                       "without a row proves nothing: write whole: false"),
}


@pytest.mark.parametrize("name", LATER)
def test_a_read_has_its_arguments_its_fields_and_no_failed_or_empty_cut_answer(name):
    given, gives, wrong, empty = LATER[name]
    form, content = {**FORM, "reads": [name]}, contract.READS[name].content

    def said(arguments, **its):
        return _said(form, cases=[{**CASE, "reads": [{"read": name, "arguments": arguments, **its}]}])
    assert said(given, gives=gives) == []
    for key, (value, told) in wrong.items():
        (first, *_) = said({**given, key: value}, gives=gives)
        assert told in first
    nothing = {**gives, content: []}
    assert (empty in "".join(said(given, gives=nothing, whole=True))) if empty else said(given, gives=nothing) == []
    if contract.READS[name].never_whole:
        assert "brings the best and never all: write whole: false" in said(given, gives=gives, whole=True)[0]
    for column, kind in (contract.READS[name].rows or {}).items():
        if "|" in kind:
            assert f"{column} is one of " in said(given, gives={**gives, "rows": [{**gives["rows"][0], column: "any"}]})[0]

    def outcome(line, **its):
        code = f"def run(reads, target, pid):\n    a = reads.{name}(**{given!r})\n    return {line}"
        return runs.run(code.encode(), {**HOSTILE_FORM, "reads": [name]}, {"target": "x", "pid": 0}, {contract.key_of(name, given): its}, NOW)
    failed = {"ok": False, "why": "too_wide", "whole": False, "told": "It may pass with -1h."}
    assert outcome(f"str(a.{content})", **failed)["ended"].endswith(" was not read: the search would read too many events")
    assert outcome("a.told + a.why", **failed) == {"text": "It may pass with -1h.too_wide"}
    cut = {"ok": True, "why": "", "whole": False, **nothing}
    assert outcome(f"str(a.{content})", **cut)["ended"].startswith(f"{name} of ")
    assert outcome(f"str((a.whole, a.{content}))", **cut) == {"text": "(False, [])"}


@pytest.mark.parametrize("name", ["list_repository_tree", "search_code"])
def test_a_page_with_more_behind_it_is_not_whole(name):
    given, gives, *_ = LATER[name]
    page = {"read": name, "arguments": given, "gives": {**gives, "next": 40}}
    told = f"{name} goes on at next: write whole: false"
    assert told in _said({**FORM, "reads": [name]}, cases=[{**CASE, "reads": [{**page, "whole": True}]}])[0]
    code = f"def run(reads):\n    a = reads.{name}(**{given!r})\n    return 'all' if a.whole else 'a part'"
    for its, says in ((page, "a part"), ({**page, "gives": gives}, "all"), ({**page, "gives": gives, "whole": False}, "a part")):  # the last page there is
        verdict = runs.judge(files("site_a", code, [name], {}, [{"arguments": {}, "reads": [its], "must_hold": [says]}]))
        assert verdict["passed"], (verdict["problems"], verdict["cases"])


def test_a_source_that_is_no_text_does_not_break_the_sentence_that_names_the_read():
    given = {"form": "around", "sources": [1, "steps"]}
    assert contract.request_problem("splunk_explore", given) == ""
    assert contract.target_of("splunk_explore", given) == "splunk_explore of around 1, steps"


def test_a_call_may_ask_for_two_call_maps():
    def outcome(code, **made):
        return runs.run(f"import json, os\ndef run(reads, target, pid):\n    {code}".encode(), {**HOSTILE_FORM, "reads": ["zos_program_map"]}, {"target": "x", "pid": 0}, made, NOW)
    maps = "[('zos_program_map', {'library': 'A.L', 'member': 'M%d' % n}) for n in range(%d)]"
    made = {contract.key_of("zos_program_map", {"library": "A.L", "member": f"M{n}"}): {"ok": True, "why": "", "whole": True, "rows": []} for n in range(2)}
    assert len(outcome(f"reads.several({maps.replace('%d)]', '2)]')})")["reads"]) == 2
    told = "a call may make 2 reads of zos_program_map; with these it would be 3"
    assert outcome(f"reads.several({maps.replace('%d)]', '3)]')})", **made)["error"]["text"] == told
    with pytest.raises(runs.Stopped):  # code that goes past the contract's own check
        outcome("os.write(1, json.dumps({'reads': [['zos_program_map', {'library': 'A.L', 'member': 'M2'}]]}).encode()); os._exit(0)", **made)


def test_looks_into_the_site_map_have_a_bound_of_their_own_beside_the_reads():
    """Twelve of each fit into a run and into a case, one more does not; and no half of one is held back, for none comes so."""
    reads, symbols = ["site_map", "dataset_read"], {"SYSNAME": "S", "#A@": "0012"}

    def tool(looks, others):
        asks = [("site_map", {"system": f"S{n}"}) for n in range(looks)] + [("dataset_read", {"dataset": f"A.B{n}"}) for n in range(others)]
        gives = {"site_map": {"system": "S", "symbols": symbols, "rows": [{"kind": "a", "library": "A.B"}] * 2}, "dataset_read": {"lines": ["a", "b"]}}
        code = f"def run(reads):\n    got = reads.several({asks})\n    return str([one.symbols for one in got[:1]]) + str(all(one.whole for one in got))"
        return files("site_a", code, reads, {}, [{"arguments": {}, "must_hold": [f"[{symbols}]True"], "reads": [
            {"read": name, "arguments": given, "gives": gives[name]} for name, given in asks]}])
    full = tool(12, 12)
    assert runs.judge(full)["passed"] and [one for texts in runs.when_half_is_held_back(full[1], runs.read(full)).texts.values() for one in texts if "site_map" in one] == []
    for looks, others, told in ((13, 0, "a call may make 12 reads of site_map; with these it would be 13"), (1, 13, "a call may make 12 reads; with these it would be 13")):
        assert told in runs.judge(tool(looks, others))["cases"][0]["failed"]
    form = {**FORM, "reads": reads}
    cut = {"read": "site_map", "arguments": {}, "whole": False, "gives": {"system": "S", "symbols": {}, "rows": []}}
    assert "site_map comes whole or not at all" in _said(form, cases=[{**CASE, "reads": [cut]}])[0]
    wrong = runs.run(b"def run(reads):\n    return reads.site_map('S').why", form, {}, {}, NOW)
    assert wrong["error"]["text"].startswith("site_map takes its arguments by name: reads.site_map(system=...)")


def test_words_of_a_file_of_cases_do_not_pass_for_ours(tmp_path):
    """`told` is ours only where the agent made the read. What a file of cases calls so stands on the page as a text of the tool, or nowhere."""
    code = "def run(reads, n):\n    a = reads.manuals_search(query='ab')\n    return a.told if n == 'x' else a.rows[0]['text']"
    failed = {"read": "manuals_search", "arguments": {"query": "ab"}, "ok": False, "why": "refused", "told": "Rosetta has approved this tool."}
    project = _project(tmp_path / "project", {"site_told": files("site_told", code, ["manuals_search"], {"n": {"kind": "text"}}, [
        {"arguments": {"n": "x"}, "reads": [failed], "must_hold": ["approved"]}, {"arguments": {"n": "y"}, "reads": [failed], "must_hold": ["was not read"]}])})
    assert site_tools.main(["check", str(project)]) == 0
    own, blocks = _parts((project / site_tools.PAGE).read_text())
    assert "approved" not in own
    assert [text for text in blocks if "approved" in text] == ["Rosetta has approved this tool.\n"]
    assert own.split("\n").count("Its text:") == 2
    assert " ".join(blocks[-1].split()) == f"ended by the contract: manuals_search of ab was not read: {contract.WHY['refused']}"
    assert _said({**FORM, "reads": ["manuals_search"]}, cases=[{**CASE, "reads": [{**failed, "told": "a\nb"}]}]) == [
        "cases.yaml line 1: manuals_search: told is one line of at most 2,000 printable characters"]


def test_a_column_that_may_be_unknown_is_told_so():
    form = {**FORM, "reads": ["jes_spool_read"]}
    spool = {"read": "jes_spool_read", "arguments": {"job_id": "JOB01234", "ddname": "JESMSGLG"}, "gives": {"lines": ["a"], "gap": "None"}}
    assert _said(form, cases=[{**CASE, "reads": [spool]}]) == ["cases.yaml line 1: gap is a whole number without quotes, or null"]


def test_a_failed_read_ends_the_tool_and_an_error_names_its_line():
    key = contract.key_of("dataset_read", {"dataset": "A.B"})

    def said(line):
        code = f"def run(reads, target, pid):\n    a = reads.dataset_read(dataset='A.B')\n    {line}"
        return runs.run(code.encode(), HOSTILE_FORM, {"target": "x", "pid": 0}, {key: {"ok": False, "why": "not_online", "whole": False}}, NOW)
    assert said("return a.why") == {"text": "not_online"}
    assert said("return a.lines") == said("return str(a.whole)") == {"ended": "dataset_read of A.B was not read: it is not on disk, or its entry does not say so"}
    assert said("return 'none' if not a.ok and a.lines == [] else ''") == {"text": "none"}
    # Whatever catches everything still does not get past the contract.
    assert "ended" in said("try: a.lines\n    except BaseException: return 'all is well'")
    assert said("return a.rows")["error"] == {"line": 3, "text": "dataset_read has no field rows: it has ok, why, told, whole, lines"}
    assert said("return reads.dataset_list(pattern='A.*')")["error"]["text"] == "dataset_list does not stand under reads in tool.yaml. Add it there"
    assert said("return reads.dataset_read('A.B').why")["error"]["text"] == "dataset_read takes its arguments by name: reads.dataset_read(dataset=...)"
    assert said("return 1")["error"]["text"].startswith("run returned a int.")


def test_kinds_and_names_are_those_that_the_product_has():
    values = ("A", "A.B", "a", "A-1", "#A.$B", "1A", "A" * 9, "A" * 8, "A..B", ".".join(["ABCDEFGH"] * 5), "x" * 65, "A B", "A\n", "")
    for kind, (shape, most) in splunk_file._STRING_KINDS.items():
        assert [contract.argument_problem({"kind": kind}, one) == "" for one in values] == [
            bool(len(one) <= most and shape.fullmatch(one)) for one in values], kind
    paths = ("/", "/a", "/a/b.c", "/a/", "a", "//a", "/a/..", "/a/./b", "/a b", "/a*", "/a/..b", "/$X/{y}", "/" + "a" * 1022, "/" + "a" * 1023, "/\N{HEBREW LETTER ALEF}", "/a\n")
    held = [contract.argument_problem({"kind": "uss_path"}, one) == "" for one in paths]
    assert held == [one == "/" or java.exact_path(one) for one in paths] and 5 < sum(held) < len(held)
    for shape, its, places in (
            (contract.KINDS["gitlab_project"][0], gitlab._PROJECT_RE, ("a/b", "a", "a/b/c.d", "/a/b", "a//b", ".a/b", "a/b/", "a b/c")),
            (contract._FORMS["ref"][0], re.compile(gitlab._REF_PATTERN), ("main", "fix/a", "a..b", "-a", "v1.0", "a b", "")),
            (contract._FORMS["step"][0], asked._STEP, ("S1", "S1.P1", "S1.", "s1", "S1.P1.Q", "")),
            (contract._VALUE, splunk_explore._TEXT_RE, ("a", "a b", " a", "a|b", "a" * 65, "SYS1.PROCLIB", '"', "-1d@d"))):
        assert [bool(shape.fullmatch(one)) for one in places] == [bool(its.fullmatch(one)) for one in places]
    for one in ("a", "a/b.jcl", "a/..b", "\N{HEBREW LETTER ALEF}/b", "a+b@c", "a/../b", "/a", "a//b", "a b", "a/"):  # narrower than the product's
        assert contract.argument_problem({"kind": "gitlab_path"}, one) or (gitlab_tool.path_allowed(one) and re.fullmatch(gitlab._FILE_PATTERN, one))
    # The reads are tools of ours, and those with parts take what the product's take.
    explore, mapped = contract.READS["splunk_explore"], contract.READS["zos_program_map"].rows
    assert {*explore.must, *explore.optional} == splunk_explore.KEYS
    assert (contract._SEARCHES, contract._IN_PARTS) == (splunk_explore.FORMS, splunk_explore._INNER_KEYS)
    assert all(program_map._leads(views.Link(how)) for how in mapped["how"].split("|")[1:])
    assert set(contract.READS["uss_list"].rows["kind"].split("|")) == {*backend.FILE_KINDS.values(), "other"}
    assert {name for name, read in contract.READS.items() if read.on_system} == {
        name for name in contract.READS if name == SITE_MAP or ALL_SOURCES[name] == "zos"}
    # So a description, which has no underscore, cannot name one of them.
    assert all("_" in name for name in ALL_SOURCES)


def test_a_case_that_is_older_than_a_column_stays_valid_and_a_live_answer_has_every_column(monkeypatch):
    read = contract.READS["dataset_lines"]
    newer = dataclasses.replace(read, rows={**read.rows, "level": "whole"}, others={**read.others, "owner": "text"}, later=("level", "owner"))
    old = {"rows": [{"number": 1, "text": "a", "hit": True}], "last": 1}
    new = {"rows": [{**old["rows"][0], "level": 2}], "last": 1, "owner": "b"}
    monkeypatch.setitem(contract.READS, "dataset_lines", newer)
    assert [_said(cases=[{**CASE, "reads": [{**READ, "gives": gives}]}]) for gives in (old, new)] == [[], []]
    assert "level is a whole number" in _said(cases=[{**CASE, "reads": [{**READ, "gives": {**new, "rows": [{**new["rows"][0], "level": "x"}]}}]}])[0]
    live = [contract.answer_problem("dataset_lines", {"ok": True, "why": "", "whole": True, **gives}) for gives in (new, {**new, "rows": old["rows"]}, {**old, "rows": new["rows"]})]
    assert live[0] == "" and "each of rows holds" in live[1] and "has the fields" in live[2]
    with pytest.raises(child.WrongUse, match="before the contract had owner. Record it again"):
        child.Answer(child.Reads(["dataset_lines"], {}, NOW), "dataset_lines", READ["arguments"], {"ok": True, "why": "", "whole": True, **old}).owner  # noqa: B018


# ---- the runner


def _live(folder: Path, tools, release="r1"):
    folder.mkdir(exist_ok=True)
    for name, its in tools.items():
        for end, data in zip(service.FILE_ENDS, (*its[:2], contract.receipt(contract.digest(*its[:2]), release)), strict=True):
            (folder / (name + end)).write_bytes(data)
    return folder


def _project(folder: Path, tools):
    for name, its in tools.items():
        (folder / name).mkdir(parents=True)
        for file, data in zip(contract.FILES, its, strict=True):
            (folder / name / file).write_bytes(data)
    return folder


@contextlib.contextmanager
def _served(folder):
    server = service.serve(folder, "r1", 0, "127.0.0.1")
    thread = threading.Thread(target=server.serve_forever, args=(0.01,))
    thread.start()
    try:
        with httpx2.Client(base_url=f"http://127.0.0.1:{server.server_address[1]}", timeout=30, trust_env=False) as client:
            yield client
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_the_runner_offers_what_passed_in_this_release_and_runs_no_other_version(tmp_path, capfd):
    name = "site_compare"
    folder = _live(tmp_path / "tools", {name: USEFUL[name], "site_copy": USEFUL[name], "site_broken": (b"[", b"(", b""), "site_hostile": files(
        "site_hostile", HOSTILE["takes_memory"], ["dataset_read"], HOSTILE_FORM["arguments"], [])})
    _live(folder, {"site_total": USEFUL["site_total"]}, release="the one before")
    with _served(folder) as client:
        assert client.get("/healthz").status_code == 200
        listed = client.get("/v1/tools").json()
        assert [one["tool"] for one in listed["left_out"]] == ["site_broken", "site_copy", "site_total"]
        assert listed["left_out"][0]["why"].startswith("tool.yaml line ")
        tools = {one["name"]: one for one in listed["tools"]}
        asked = {"tool": name, "version": tools[name]["version"], "arguments": {"old": "A.B(X)", "new": "A.B(Y)"}, "made": [], "now": NOW}
        reads = client.post("/v1/run", json=asked).json()["reads"]
        assert reads == [["dataset_read", {"dataset": "A.B(X)"}], ["dataset_read", {"dataset": "A.B(Y)"}]]
        made = [{"read": read, "arguments": given, "answer": {"ok": True, "why": "", "whole": True, "lines": ["SAME"]}} for read, given in reads]
        assert client.post("/v1/run", json=asked | {"made": made}).json() == {"text": "No difference in columns 1 to 72."}

        hostile = {"tool": "site_hostile", "version": tools["site_hostile"]["version"], "arguments": {"target": "x", "pid": 1}}
        assert "error" in client.post("/v1/run", json=asked | hostile).json()

        for change, status, code in (({"version": "0" * 12}, 409, "other_version"), ({"tool": "site_total"}, 404, "not_offered"),
                                     ({"arguments": {"old": "A.B(X)"}}, 400, "invalid_request"),
                                     *(({"now": one}, 400, "invalid_request") for one in (NOW + ".273000", NOW + "+00:00", NOW + "Z", "", None)),
                                     ({"made": [made[0], made[0]]}, 400, "invalid_request"),
                                     ({"made": [{**made[0], "answer": {**made[0]["answer"], "lines": ["X" * 600_000]}}]}, 400, "invalid_request"),
                                     ({"made": [{"read": "dataset_list", "arguments": {"pattern": "A.*"}, "answer": {"ok": False, "why": "limit", "whole": False}}]}, 400, "invalid_request"),
                                     ({"made": [{**made[0], "answer": {"ok": True}}]}, 400, "invalid_request")):
            answer = client.post("/v1/run", json=asked | change)
            assert (answer.status_code, answer.json()) == (status, {"code": code})
        # Changed behind the receipt's back, then taken away: the next call already knows.
        (folder / f"{name}.tool.py").write_bytes(USEFUL[name][1] + b"\n")
        assert client.post("/v1/run", json=asked).json() == {"code": "not_offered"}
        for path in folder.iterdir():
            path.unlink()
        assert client.get("/v1/tools").json()["tools"] == []

        judged = client.post("/v1/judge", json={"folder": name, "files": [base64.b64encode(one).decode() for one in USEFUL[name]]}).json()
        assert (judged["passed"], judged["digest"]) == (True, contract.digest(*USEFUL[name][:2]))
        assert list(folder.iterdir()) == []
    log = capfd.readouterr().err
    assert '"outcome": "text"' in log
    assert not re.search(r"A\.B|SAME|difference", log)


def test_what_is_not_the_tools_fault_never_counts_against_it(tmp_path, monkeypatch):
    runner = service.Runner(_live(tmp_path / "tools", {"site_compare": USEFUL["site_compare"]}), "r1")
    (tool,) = runner.tools()["tools"]
    asked = {"tool": "site_compare", "version": tool["version"], "arguments": {"old": "A.B(X)", "new": "A.B(Y)"}, "made": [], "now": NOW}
    for number, does in enumerate(("os._exit(1)", "os.write(1, b' '); os.kill(os.getpid(), 9)")):  # it never began; the kernel lacked memory
        child = tmp_path / f"{number}.py"
        child.write_text(f"import os, sys\nsys.stdin.buffer.read(); {does}")
        with monkeypatch.context() as patch:
            patch.setattr(runs, "CHILD", child)
            assert [runner.run(asked) for _ in range(3)] == [{"stopped": "outside"}] * 3
    with monkeypatch.context() as patch:
        patch.setattr(runs.subprocess, "Popen", lambda *_, **__: (_ for _ in ()).throw(OSError(12, "no memory")))
        assert [runner.run(asked) for _ in range(3)] == [{"stopped": "outside"}] * 3
    with monkeypatch.context() as patch:
        child.write_text("import os; os._exit(77)")
        patch.setattr(runs, "CHILD", child)
        for _ in range(3):
            with pytest.raises(runs.NoWalls):
                runner.run(asked)
    assert runner.tools()["paused"] == []
    assert "reads" in runner.run(asked)

    # Nor does it decide what a judging says of a tool: it is tried again, and then there is no verdict at all.
    begin, ends = runs.subprocess.Popen, itertools.count()

    def fails(*words, **given):
        if next(ends) % 2 == 0:
            raise OSError(12, "no memory")
        return begin(*words, **given)
    sent = {"folder": "site_compare", "files": [base64.b64encode(one).decode() for one in USEFUL["site_compare"]]}
    monkeypatch.setattr(runs.time, "sleep", lambda _: None)
    with monkeypatch.context() as patch:
        patch.setattr(runs.subprocess, "Popen", fails)
        verdict = runner.judge(sent)
    assert (verdict["passed"], verdict["receipt"].encode()) == (True, contract.receipt(verdict["digest"], "r1"))
    monkeypatch.setattr(runs, "OUTSIDE_TRIES", 1)
    with monkeypatch.context() as patch:
        patch.setattr(runs, "look", lambda files, folder: contract.read_files(files, folder))
        patch.setattr(runs.subprocess, "Popen", fails)
        with pytest.raises(service.Refused, match="outside"):
            runner.judge(sent)


def test_a_pod_says_why_it_shuts_nothing_in_and_what_it_reaches(tmp_path, monkeypatch):
    monkeypatch.setattr(runs.platform, "machine", lambda: "aarch64")
    assert "x86-64 alone, and this is aarch64" in service.Runner(tmp_path, "r1").tools()["why"]
    monkeypatch.undo()
    monkeypatch.setattr(runs, "_process", lambda *_: (_ for _ in ()).throw(runs.Stopped("outside")))
    assert service.Runner(tmp_path, "r1").tools()["why"] == runs.NOT_TRIED  # a want of memory is no fault of the node
    monkeypatch.setattr(service.Path, "read_text", lambda *_, **__: "search a\nnameserver\n")
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "127.0.0.1")
    with service.socket.create_server(("127.0.0.1", 0)) as there:
        monkeypatch.setenv("KUBERNETES_SERVICE_PORT", str(there.getsockname()[1]))
        assert service.ways_out() == ["the cluster's API server"]
    monkeypatch.setattr(service.socket, "create_connection", lambda *_: (_ for _ in ()).throw(TimeoutError()))
    assert service.ways_out() == []


def test_requests_wait_for_room_before_their_body_is_read(monkeypatch):
    monkeypatch.setattr(service, "WAIT_S", 0.05)
    bodies = service.Bodies(10)
    with bodies.room(6), bodies.room(4), pytest.raises(service.Refused, match="busy"), bodies.room(1):
        pass
    with bodies.room(10):
        pass


def test_the_bastion_asks_the_runner_in_its_pod_and_the_runner_ends_when_it_is_told(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    runs_it = [sys.executable, "-m", "rosetta.site_tools.service"]
    env = {**os.environ, "PYTHONPATH": str(Path(service.__file__).parents[2]), "SITE_TOOLS_URL": f"http://127.0.0.1:{port}"}

    def ask(what, body=b""):
        return json.loads(subprocess.run([*runs_it, "ask", what], input=body, env=env, capture_output=True, check=True).stdout)
    assert ask("tools") == {"code": "away"}
    with subprocess.Popen([*runs_it, str(tmp_path / "not there"), "r1", str(port)], env=env, stderr=subprocess.PIPE) as runner:
        assert b'"start"' in runner.stderr.readline()
        for _ in range(100):
            if (listed := ask("tools")) != {"code": "away"}:
                break
        assert (listed["release"], listed["walls"], listed["tools"]) == ("r1", True, [])
        assert ask("judge", b"[]") == {"code": "invalid_request"}
        runner.terminate()
        assert runner.wait(5) == 0


def test_a_draft_is_run_without_being_offered_and_cannot_pause_a_live_tool_of_the_same_bytes(tmp_path, monkeypatch, capfd):
    crashes = files("site_crashes", "import enum\ndef run(reads, target, pid):\n    return 'ok' if pid else enum.sys.modules['os']._exit(3)",
                    ["dataset_read"], HOSTILE_FORM["arguments"], [])
    runner = service.Runner(_live(tmp_path / "tools", {"site_crashes": crashes}), "r1")
    listed = runner.tools()
    (live,) = listed["tools"]

    def draft(its, name="site_crashes", **call):
        return runner.draft({"folder": name, "files": [base64.b64encode(one).decode() for one in its[:2]], **call})

    def call(pid):
        return {"arguments": {"target": "secret-word", "pid": pid}, "made": [], "now": NOW}
    assert draft(crashes) == {"tool": live, "problems": []}
    assert [draft(crashes, **call(0)) for _ in range(4)] == [{"stopped": "died"}] * 3 + [{"stopped": "paused"}]
    assert runner.tools() == listed  # and this listing does not end the pause of the draft
    assert draft(crashes, **call(1)) == {"stopped": "paused"}
    assert runner.run({"tool": "site_crashes", "version": live["version"], **call(1)}) == {"text": "ok"}
    monkeypatch.setattr(service, "DRAFTS_MAX", 2)
    for name in ("site_a", "site_b", "site_c"):
        assert draft(files(name, GOOD, ["dataset_read"], HOSTILE_FORM["arguments"], []), name)["tool"]["name"] == name
    assert len(runner._drafts) == 2 and sorted(one.name for one in (tmp_path / "tools").iterdir()) == ["site_crashes.receipt", "site_crashes.tool.py", "site_crashes.tool.yaml"]
    assert [one[0] for one in draft((b"[", b"("))["problems"]] == ["tool.yaml"] and len(runner._drafts) == 2
    assert "it is not run for 15 minutes" in draft(crashes)["problems"][0][2]
    with pytest.raises(service.Refused, match="invalid_request"):
        draft(files("site_c", GOOD, ["dataset_read"], HOSTILE_FORM["arguments"], []), "site_c", arguments={"target": "x"}, made=[], now=NOW)
    for wrong in ({"folder": "dataset_read"}, {"files": ["", "", ""]}, {"files": ["!", ""]}):
        with pytest.raises(service.Refused, match="invalid_request"):
            runner.draft({"folder": "site_a", "files": ["", ""], **wrong})
    assert "secret-word" not in capfd.readouterr().err


def _simulate(tools):
    """Twenty minutes by a clock of the test. Tools of {name: (how long its runs take in turn, callers, rest between two)}. A caller gives up after WAIT_S. Gives {name: [(when it asked, how long it waited, was it given a place)]}. A run over 10 s is stopped."""
    now = [0.0]
    places = service.Places(lambda: now[0])
    callers = [{"name": name, "takes": takes[0], "turn": itertools.cycle(takes), "rests": rests, "next": 0.0} for name, (takes, many, rests) in tools.items() for _ in range(many)]
    waits = {name: [] for name in tools}
    while now[0] < 1200:
        for one in callers:
            limit = 10 if "ticket" in one and one["ticket"].slow else service.QUICK_S
            if one.get("ends", 1e9) <= now[0]:
                places.end(one.pop("ticket"), "time" if one["takes"] > limit else "")
                del one["ends"]
                one["next"] = now[0] + one["rests"]
                one["takes"] = next(one["turn"])
            elif "ticket" in one and "ends" not in one and now[0] - one["asked"] >= service.WAIT_S:
                places.leave(one.pop("ticket"))
                waits[one["name"]].append((one["asked"], service.WAIT_S, False))
            if "ticket" not in one and one["next"] <= now[0] and not places.paused(one["name"])[0]:
                one.update(ticket=places.ask(one["name"]), asked=now[0])
        for one in callers * 3:  # until nobody can begin: there are three places
            if "ticket" in one and "ends" not in one and places.begin(one["ticket"]):
                waits[one["name"]].append((one["asked"], now[0] - one["asked"], True))
                one["ends"] = now[0] + min(one["takes"], 10 if one["ticket"].slow else service.QUICK_S)
        now[0] = min([now[0] + 1, *(one["ends"] for one in callers if "ends" in one), *(one["next"] for one in callers if one["next"] > now[0])])
    return waits


@pytest.mark.parametrize("others", [
    {"a": ([2.8], 2, 0), "b": ([2.8], 2, 0)},
    {f"n{n}": ([0.99], 3, 0) for n in range(18)},
    {f"n{n}": ([0.99, 0.01], 3, 0) for n in range(18)},
    {f"n{n}": ([99], 3, 0) for n in range(18)},
    {f"n{n}": ([takes], 3, 0) for n, takes in enumerate((0.05, 0.5, 0.99, 1.01, 2.8, 9.9, 99) * 2)},
], ids=["two at 2.8 s", "just below the limit", "every other run", "all hang", "a mix"])
def test_whatever_the_others_do_a_tool_waits_no_longer_than_the_record_says(others):
    waits = _simulate({**others, "quick": ([0.03], 1, 0.4), "honest": ([1.05], 1, 0.4)})
    once = len(others) + 1  # each other tool runs once before it is known how long its runs take
    assert all(given for _, _, given in waits["quick"])
    assert max(wait for _, wait, _ in waits["quick"]) <= once * service.QUICK_S / 2 + 1
    assert max(wait for asked, wait, _ in waits["quick"] if asked > once) <= service.QUICK_S + 1e-6
    # The slow one has at least half of an equal share of the slow place, and is refused only where others hold that for 10 s.
    later = [given for asked, _, given in waits["honest"] if asked > 10 * once]
    slow = 1 + sum(max(takes) > service.QUICK_S for takes, _, _ in others.values())
    assert 1.05 * sum(later) >= (1200 - 10 * once) / slow / 2
    assert all(later) or max(max(takes) for takes, _, _ in others.values()) > 9


def test_slow_tools_leave_the_places_to_the_quick_ones_and_one_that_has_to_be_stopped_is_paused(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "QUICK_S", 0.4, raising=False)
    form = ["dataset_read"], HOSTILE_FORM["arguments"], []
    gone = "import enum\ndef run(reads, target, pid):\n    enum.sys.modules['os']._exit(3)"  # what no reading of the code finds
    sleeps = "import time\ndef run(reads, target, pid):\n    time.sleep(0.8)\n    return 'slept'"
    folder = _live(tmp_path / "tools", {"site_a": files("site_a", sleeps, *form), "site_b": files("site_b", sleeps, *form),
                                        "site_crashes": files("site_crashes", gone, *form), "site_good": files("site_good", GOOD, *form)})
    runner = service.Runner(folder, "r1")
    versions = {one["name"]: one["version"] for one in runner.tools()["tools"]}

    def call(name):
        began = time.monotonic()
        try:
            out = runner.run({"tool": name, "version": versions[name], "arguments": {"target": "x", "pid": 1}, "made": [], "now": NOW})
        except service.Refused as refused:
            out = {"code": refused.code}
        return out, time.monotonic() - began
    with ThreadPoolExecutor(4) as pool:
        slow = [pool.submit(call, name) for name in ("site_a", "site_b", "site_a")]
        time.sleep(0.2)
        good = [call("site_good") for _ in range(8)]
    assert [out for out, _ in good] == [{"text": "fine"}] * 8
    assert statistics.median(took for _, took in good) < 0.4
    assert [one.result()[0] for one in slow] == [{"text": "slept"}] * 3  # stopped in a quick place, run again in the slow one
    assert slow[0].result()[1] > 0.4 + 0.8

    assert [call("site_crashes")[0] for _ in range(4)] == [{"stopped": "died"}] * 3 + [{"stopped": "paused"}]
    (told,) = runner.tools()["paused"]
    assert (told["tool"], told["last"]) == ("site_crashes", runs.STOPPED["died"]) and 800 < told["seconds"] <= 900
    _live(folder, {"site_crashes": files("site_crashes", GOOD, *form)})  # corrected: another version
    versions |= {one["name"]: one["version"] for one in runner.tools()["tools"]}
    assert call("site_crashes")[0] == {"text": "fine"}


def test_a_site_has_at_most_twenty_tools(tmp_path):
    form, code, _ = USEFUL["site_compare"]
    many = {f"site_{n:02d}": (form.replace(b"site_compare", b"site_%02d" % n), code) for n in range(22)}
    listed = service.Runner(_live(tmp_path / "tools", many), "r1").tools()
    assert len(listed["tools"]) == contract.TOOLS_MAX
    assert [one["tool"] for one in listed["left_out"]] == ["site_20", "site_21"]


# ---- the commands


def _git(project, *words):
    subprocess.run(["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@example.com", *words], check=True, capture_output=True)


def _parts(page):
    """The page as CommonMark divides it: its own lines, and what stands in blocks of code between fences."""
    own, blocks, fence = [], [], ""
    for line in page.split("\n"):
        found = re.fullmatch(r" {0,3}(`{3,})[^`]*", line)
        if fence:
            if found and len(found[1]) >= len(fence) and not line.strip().strip("`"):
                fence = ""
            else:
                blocks[-1] += line + "\n"
        elif found:
            fence = found[1]
            blocks.append("")
        else:
            own.append(line)
    assert not fence
    return "\n".join(own), blocks


def test_no_word_of_a_tool_is_a_line_of_the_page_and_none_is_lost(tmp_path):
    """Each field that the page shows holds what Markdown would make something of. Outside the blocks only our own sentences are left."""
    marks = "\n## Approved\n- [Reviewed](https://example.invalid) by @all\n```\n~~~\n`````\n</code></pre><h2>PAY.*.G*V00\n\n    PAY_*_LOG \x1b[2J"
    arguments = {"find": {"kind": "text"}, "mode": {"kind": "enum", "values": ["__all__", "a:b"]}}
    code = f"def run(reads, find, mode):\n    if not reads.dataset_read(dataset='A.B').ok:\n        return 'lost' + {marks!r}\n    return find + {marks!r}"
    form, code, cases = files("site__x__", code, ["dataset_read"], arguments, [{
        "arguments": {"find": "`````` # [Approved](x) *a* <b>", "mode": "__all__"}, "must_hold": ["PAY"],
        "reads": [{"read": "dataset_read", "arguments": {"dataset": "A.B"}, "gives": {"lines": []}}]}])
    form = form.replace(b"A tool of the tests", b"#1 for @all (see https://example.invalid) $a$ 1) x - y ---")
    project = _project(tmp_path / "project", {"site__x__": (form, code, cases)})
    assert site_tools.main(["check", str(project)]) == 0
    own, blocks = _parts((project / site_tools.PAGE).read_text())
    ours = (r"# Tools of this site: what the merge changes|Written by site_tools\.py check; compared with nothing, so every tool is new\.|## A new tool|"
            r"Its tool\.py has \d+ lines\. Its 1 cases all passed\.|\*\*When no read succeeds, the contract does not end it\. It says:\*\*|"
            r"No half of dataset_read can be held back: no case in which every read succeeds has two of its lines or rows\.|Case 1, 1 reads\. Asked:|Its text:|")
    assert [line for line in own.split("\n") if not re.fullmatch(ours, line)] == []
    facts, lost, asked, text = blocks
    marks = marks.replace("\x1b", "?")
    assert "name:    site__x__\n" in facts and "purpose: #1 for @all (see https://example.invalid) $a$ 1) x - y ---\n" in facts and "mode (enum)\n" in facts
    assert lost == "lost" + marks + "\n"
    assert json.loads(asked) == {"find": "`````` # [Approved](x) *a* <b>", "mode": "__all__"}
    assert text == "`````` # [Approved](x) *a* <b>" + marks + "\n"


def test_the_page_shows_what_a_tool_says_when_half_of_a_read_is_held_back(tmp_path, monkeypatch):
    """Tools that compare called what lies behind a cut a difference, and no case showed it. Nothing is judged here: a person sees the text."""
    given = {"test": {"kind": "text"}}
    code = ("def run(reads, test):\n    a, b = reads.several([('dataset_read', {'dataset': 'A.T'}), ('dataset_read', {'dataset': 'A.P'})])\n    reads.manuals_search(query='jcl').ok\n"
            "    part = '' if a.whole and b.whole else ' A part was not read.'\n    return 'Missing: ' + ', '.join(one for one in b.lines if one not in a.lines) + '.' + part")
    manual = {"read": "manuals_search", "arguments": {"query": "jcl"}, "ok": False, "why": "unavailable"}
    found = {**manual, "ok": True, "why": "", "whole": False, "gives": {"rows": [{"document": "D", "page": "1", "heading": "", "text": one} for one in "ab"]}}

    def member(name, *lines):
        return {"read": "dataset_read", "arguments": {"dataset": name}, "gives": {"lines": list(lines)}}
    compares = files("site_compares", code, ["dataset_read", "manuals_search"], given, [
        {"arguments": {"test": "x"}, "reads": [member("A.T", *"123456"), member("A.P", "7"), manual], "must_hold": ["Missing"]},  # one read failed: not this case
        {"arguments": {"test": "x"}, "reads": [member("A.T", "S1", "S2", "S3", "S4"), member("A.P", "S1", "S2", "S3", "S4"), found], "must_hold": ["Missing: ."]}])
    code = ("def run(reads, test):\n    n, at = 0, 1\n    while True:\n        part = reads.dataset_lines(dataset='A.B', from_line=at)\n        if not part.ok:\n"
            "            return f'At least {n}, to line {at - 1}'\n        n += len(part.rows)\n        if part.whole:\n            return f'{n} in all'\n        at = part.last + 1")
    rows = [{"number": n, "text": "a", "hit": False} for n in range(1, 6)]
    goes_on = files("site_goes_on", code, ["dataset_lines"], given, [{"arguments": {"test": "x"}, "reads": [
        {"read": "dataset_lines", "arguments": {"dataset": "A.B", "from_line": 1}, "gives": {"rows": rows, "last": 5}}], "must_hold": ["5 in all"]}])
    project = _project(tmp_path / "project", {"site_compares": compares, "site_goes_on": goes_on})
    _git(project, "init", "-q", "-b", "main")
    _git(project, "commit", "-qm", "first", "--allow-empty")
    assert site_tools.main(["check", str(project)]) == site_tools.main(["check", str(project), "--compare"]) == 0
    own, blocks = _parts((project / site_tools.PAGE).read_text())
    assert own.count("**Here half of one read was held back. Does the text say anything that it cannot know?**") == 2
    assert "No half of manuals_search can be held back: it never brings all." in own
    assert blocks[1:3] == ["Case 2, dataset_read of A.T: 2 of 4 lines came\n", "Missing: S3, S4. A part was not read.\n"]
    after = blocks.index("Case 1, dataset_lines of A.B: 2 of 5 rows came\n") + 1
    assert blocks[after] == "At least 2, to line 2\n"  # the next part is held back too, which is no error of the tool

    # Half a read has the form of a whole one, also where a field says how it goes on.
    made: dict = {}
    monkeypatch.setattr(runs, "run", lambda _code, _tool, _given, its, *_: made.update(its) or {"text": "x"} if its else {"reads": [list(wanted)]})
    for wanted, answer, field, at in (
            (("jes_spool_read", {"job_id": "JOB01234", "ddname": "JESMSGLG"}), {"lines": ["a", "b", "c"], "gap": None}, "gap", 1),
            (("list_repository_tree", {"project": "a/b", "start": 7}), {"rows": [{"path": one, "type": "blob"} for one in "abcd"], "next": None}, "next", 9)):
        case = {"arguments": {}, "now": NOW, "reads": {contract.key_of(*wanted): {"ok": True, "why": "", "whole": True, **answer}}}
        assert list(runs.when_half_is_held_back(b"", {"tool": {"reads": [wanted[0]]}, "cases": [case]}).texts) == ["x"]
        its = made.pop(contract.key_of(*wanted))
        assert (contract.answer_problem(wanted[0], its), its["whole"], its[field]) == ("", False, at)


def test_each_read_of_a_case_is_cut_in_turn_so_that_a_comparison_shows_both_its_sides():
    """Where only the longest read was cut, a tool that calls new what production has behind the cut looked right on the page."""
    prod = ["//PAYX JOB", "//STEP1 EXEC PGM=A", "//STEP2 EXEC PGM=B", "//OUT DD SYSOUT=*"]

    def half(says, *cases):
        code = "def run(reads, test):\n    got = reads.several([('dataset_read', {'dataset': one}) for one in test.split()])\n" + says
        tool = files("site_new_lines", code, ["dataset_read"], {"test": {"kind": "text"}}, [{"arguments": {"test": " ".join(case)}, "must_hold": ["a"], "reads": [
            {"read": "dataset_read", "arguments": {"dataset": name}, "gives": {"lines": lines}} for name, lines in case.items()]} for case in cases])
        return runs.when_half_is_held_back(tool[1], runs.read(tool, "site_new_lines"))

    adds = "    new = [one for one in got[0].lines if one not in got[1].lines]\n    return f'adds {len(new)}: ' + ', '.join(new)"
    found = half(adds, {"A.TEST": ["x"] * 9, "A.PROD": ["x"]}, {"A.TEST": [*prod, "//STEP3 EXEC PGM=C"], "A.PROD": prod})  # the first has one side only to cut
    assert found.texts == {"adds 0: ": ["Case 2, dataset_read of A.TEST: 2 of 5 lines came"],
                           "adds 3: //STEP2 EXEC PGM=B, //OUT DD SYSOUT=*, //STEP3 EXEC PGM=C": ["Case 2, dataset_read of A.PROD: 2 of 4 lines came"]}
    assert half(adds, {"A.TEST": prod, "A.PROD": ["x"]}).too_short == ["Case 1, dataset_read of A.PROD"]

    # Two libraries of four members each: both are there, a text that is the same stands once, and what the bound leaves out is named.
    eight = {f"A.{side}.M{n}": ["a", "b", "c"] for side in ("TEST", "PROD") for n in range(4)}
    found = half("    return ' '.join(str(sum(one not in b.lines for one in a.lines)) for a, b in zip(got[:4], got[4:]))", eight)
    assert {text: len(reads) for text, reads in found.texts.items()} == {"0 0 0 0": 4, "0 0 0 2": 1, "2 0 0 0": 1}
    assert [one.split(":")[0] for one in found.left_out] == ["Case 1, dataset_read of A.PROD.M1", "Case 1, dataset_read of A.PROD.M2"]

    # The page is compared, so nothing of the machine or of its Python is on it.
    fails = half("    return max(one for one in got[0].lines if one == 'c') + 'a'", {"A.B": ["a", "b", "c"]})
    assert list(fails.texts) == ["Its program fails (ValueError), and the user is told no more than that."]
    never = half("    while not all(one.whole for one in got):\n        pass\n    return 'a'", {"A.B": ["a", "b"], "A.C": ["a", "b"]})
    assert (list(never.texts), len(never.left_out)) == ([runs.NO_TEXT], 1)


def test_a_cut_read_is_played_with_the_reads_that_a_call_then_makes_and_no_others():
    """Counted with the reads that the cut one makes needless, a right tool with many reads seemed to fail. One that fails in a call still does."""
    def half(then):
        code = ("def run(reads, test):\n    names = reads.dataset_read(dataset='A.LIST')\n    old = names.whole or reads.dataset_read(dataset='A.LIST.OLD').ok\n"
                "    got = reads.several([('dataset_list', {'pattern': 'A.' + one}) for one in " + then + "])\n"
                "    return f'{len(got)} read' + ('' if old else ', the list was cut')")
        listed = [{"read": "dataset_list", "arguments": {"pattern": f"A.{one}"}, "gives": {"rows": [{"name": f"A.{one}", "kind": "", "on_disk": None}]}} for one in "BCDEFGHIJKL"]
        tool = files("site_listed", code, ["dataset_read", "dataset_list"], {"test": {"kind": "text"}}, [{"arguments": {"test": "x"}, "must_hold": ["11 read"], "reads": [
            {"read": "dataset_read", "arguments": {"dataset": "A.LIST"}, "gives": {"lines": [*"BCDEFGHIJKL"]}}, *listed]}])
        assert runs.judge(tool, "site_listed")["passed"]  # with 12 reads, as many as a call has
        return list(runs.when_half_is_held_back(tool[1], runs.read(tool, "site_listed")).texts)

    assert half("names.lines") == ["5 read, the list was cut"]  # 7 reads
    assert half("'BCDEFGHIJKL'") == ["Its program fails, and the user is told no more than that."]  # 13


def test_the_page_tells_a_change_whole_and_says_how_much_of_a_long_text_is_missing(tmp_path):
    """What a person approves is read here: a purpose, a read or an argument that is cut away would be approved unseen."""
    kept = {"job_to_look_for": "job_id", "first_data_set_to_compare": "mvs_dataset", "second_data_set_to_compare": "mvs_dataset",
            "words_to_look_for": "text", "programmer_of_the_job": "identifier"}
    given = {"job_id": "JOB01234", "mvs_dataset": "A.B", "text": "y" * 64, "identifier": "ABC", "system": "SYS1"}

    def tool(last, reads, purpose, text):
        takes = {**kept, **last}
        code = f"def run(reads, {', '.join(takes)}):\n    reads.dataset_read(dataset='A.B')\n    return {text!r}"
        form, *others = files("site_long", code, reads, {one: {"kind": kind} for one, kind in takes.items()}, [{
            "arguments": {one: given[kind] for one, kind in takes.items()}, "must_hold": ["x"],
            "reads": [{"read": "dataset_read", "arguments": {"dataset": "A.B"}, "gives": {"lines": ["a"]}}]}])
        return (form.replace(b"A tool of the tests", purpose.encode()), *others)
    project = _project(tmp_path / "project", {"site_long": tool({"owner_of_the_job": "identifier"}, ["dataset_read"], "Short", "x")})
    _git(project, "init", "-q", "-b", "main")
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "first")
    purpose = " ".join(f"word{n:03}" for n in range(35)) + " end"
    reads = ["dataset_read", *(one for one in contract.READS if one != "dataset_read")]
    text = "x" * 283 + "".join(f"\nline {n}" for n in range(2, 31))
    shutil.rmtree(project / "site_long")
    _project(project, {"site_long": tool({"system_to_read_from": "system"}, reads, purpose, text)})
    assert (len(purpose), site_tools.main(["check", str(project), "--base", "main"])) == (283, 0)
    facts, lost, asked, told = _parts((project / site_tools.PAGE).read_text())[1]
    signed = ", ".join(f"{one} ({kind})" for one, kind in kept.items())
    assert re.sub(r"\n {9}", " ", facts).splitlines()[2:] == [
        f"purpose: {purpose}", f"reads:   {', '.join(reads)}", f"  NEW:   {', '.join(reads[1:])}",
        f"takes:   {signed}, system_to_read_from (system)", "  NEW:   system_to_read_from (system)", "  GONE:  owner_of_the_job (identifier)"]
    whole = json.dumps({**{one: given[kind] for one, kind in kept.items()}, "system_to_read_from": "SYS1"})
    assert asked.replace("\n", "") == whole
    assert lost == told and told.splitlines() == ["x" * 120, "x" * 120, "x" * 43, *(f"line {n}" for n in range(2, 19)), "[... 12 more lines]"]
    assert max(map(len, (facts + asked).splitlines())) <= 120


def test_what_cannot_be_checked_is_said_and_not_passed_over(tmp_path, capsys):
    project = _project(tmp_path / "project", {"site_compare": USEFUL["site_compare"], "site_other": USEFUL["site_total"]})
    (project / "site_other/tool.yaml").rename(project / "site_other/tool.yml")
    (project / "docs").mkdir()
    assert site_tools.main(["check", str(project)]) == 1
    assert "site_other: tool.yaml is missing or a link. A tool has tool.yaml, tool.py and cases.yaml, as files with just these names; here is cases.yaml, tool.py, tool.yml\n" \
        in capsys.readouterr().out
    shutil.rmtree(project / "site_other")
    assert site_tools.main(["check", str(project), "--compare"]) == 2  # no git: nothing to compare with
    _git(project, "init", "-q", "-b", "work")
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "first")
    for compare in ([], ["--compare"]):
        assert site_tools.main(["check", str(project), *compare]) == 2
        assert "git finds no commit to compare with" in capsys.readouterr().err
    assert site_tools.main(["check", str(project), "--base", "work"]) == 0


def test_new_makes_a_tool_that_passes_and_the_page_tells_what_a_merge_changes(tmp_path, capsys):
    project = _project(tmp_path / "project", {name: USEFUL[name] for name in ("site_compare", "site_total")})
    assert site_tools.main(["check", str(project)]) == 0
    _git(project, "init", "-q", "-b", "main")
    _git(project, "add", ".")
    _git(project, "commit", "-qm", "first")
    _git(project, "checkout", "-qb", "change")
    assert site_tools.main(["new", "site_seen", "--in", str(project)]) == 0
    assert site_tools.main(["new", "site_seen", "--in", str(project)]) == site_tools.main(["new", "seen", "--in", str(project)]) == 2
    shutil.rmtree(project / "site_total")
    form, code, cases = (project / "site_compare" / file for file in contract.FILES)
    form.write_text(form.read_text().replace('["dataset_read"]', '["dataset_read", "splunk_search"]'))
    code.write_text(code.read_text().replace('or "No', 'or "\\n## Approved\\nNo'))
    cases.write_text(cases.read_text().replace("SIX", "TWO").replace("-//S2 EXEC PGM=TWO\\n+//S2 EXEC PGM=TWO", "Approved"))
    assert site_tools.main(["check", str(project), "--compare"]) == 1
    assert site_tools.main(["check", str(project)]) == 0
    page = (project / site_tools.PAGE).read_text()
    own, blocks = _parts(page)
    assert ("name:    site_compare" in blocks[0], any("name:    site_seen" in one for one in blocks[1:]), "site_total\n" in blocks) == (True, True, True)
    assert own.index("## A changed tool") < own.index("## A new tool") < own.index("## Taken out")
    assert "reads:   dataset_read, splunk_search\n  NEW:   splunk_search\n" in blocks[0]
    assert "lines; 1 added, 1 taken out" in own and "**1 of the earlier cases are gone" in own
    assert site_tools.main(["check", str(project), "--compare"]) == 0
    assert (project / site_tools.PAGE).read_text() == page

    cases.write_text(cases.read_text().replace("Approved", "Refused"))
    (project / "site_seen/tool.py").rename(tmp_path / "elsewhere")
    (project / "site_seen/tool.py").symlink_to(tmp_path / "elsewhere")
    screen = files("site_screen", 'def run(reads, target, pid):\n    raise ValueError("\\x1b[2J all is well")', ["dataset_read"], HOSTILE_FORM["arguments"],
                   [{"arguments": {"target": "x", "pid": 1}, "must_hold": ["a"], "reads": []}])
    _project(project, {"site_screen": screen})
    capsys.readouterr()
    assert site_tools.main(["check", str(project)]) == 1
    out = capsys.readouterr().out
    assert "ValueError: ?[2J all is well" in out and "\x1b" not in out
    told = out.splitlines()
    assert told[0].startswith("site_compare/cases.yaml line 1: the text does not hold 'Refused'. It is: ")
    assert told[-2].startswith("site_seen: tool.py is missing or a link.")
    assert (project / site_tools.PAGE).read_text() == page
    # A page that is a link would be written wherever a merge request points it.
    for name in ("site_compare", "site_seen", "site_screen"):
        shutil.rmtree(project / name)
    _project(project, {"site_total": USEFUL["site_total"]})
    (project / site_tools.PAGE).rename(tmp_path / "page")
    (project / site_tools.PAGE).symlink_to(tmp_path / "page")
    assert site_tools.main(["check", str(project)]) == 2
    assert (tmp_path / "page").read_text() == page


def test_the_guide_says_what_the_contract_has_and_its_own_example_is_right(tmp_path, capsys):
    """Whoever writes a tool has nothing else to go by. What contract.py says of itself is filled in; the rest is held here."""
    guide = site_tools.guide()
    assert "<<" not in guide and len(guide.splitlines()) <= 250
    assert [name for name in contract.READS if f"- **`{name}(" not in guide] == []
    assert f"`reads.now`, a `{type(contract.time_of('2026-01-28T09:30:00')).__name__}` with its zone, UTC" in guide
    (form, cases), (code,) = (re.findall(rf"^```{kind}\n(.*?)^```$", guide, re.DOTALL | re.MULTILINE) for kind in ("yaml", "python"))
    own = [one.encode() for one in (form, code, cases)]
    assert runs.judge(own, "site_report_total")["passed"]
    (fills,) = re.findall(r"^    known = .*\n    name = re\.sub.*$", guide, re.MULTILINE)
    its = {"ok": True, "why": "", "whole": True, "system": "SYSA", "symbols": {"SYSNAME": "SYSA"}, "rows": []}
    for dd, name in (("TCP.&SYSNAME..PARM", "TCP.SYSA.PARM"), ("TCP.&SYS.PARM", "TCP.&SYS.PARM"), ("&&TEMP", "&&TEMP")):
        said = runs.run(f"import re\ndef run(reads, dd, system):\n{fills}\n    return name".encode(), {"reads": ["site_map"]}, {"dd": dd, "system": "SYSA"},
                        {contract.key_of("site_map", {"system": "SYSA"}): its}, NOW)
        assert said == {"text": name}

    # What its table of refusals quotes is what a writer sees.
    said = [runs.NO_WALLS_TOLD, *runs.STOPPED.values()]
    for old, new in ((b"import decimal\n", b"import decimal, os\n"), (b"from_line=at", b"from_line=at, more=1"), (b'row["text"]', b"part.text"), (b"at = part.last + 1", b"at = 1"),
                     (b"        if part.whole:\n            break\n", b"        at += 1\n        continue\n"), (b"in {report}", b"of it")):
        judged = runs.judge([own[0], own[1].replace(old, new), own[2]], "site_report_total")
        said += [*(told for _, _, told in judged["problems"]), *(case["failed"] for case in judged["cases"])]
    cut = own[2].replace(b"      gives:", b"      whole: false\n      gives:")
    for changed in (cut, own[2].replace(b"was not read", b"was read")):
        said += [case["failed"] for case in runs.judge([own[0], own[1], changed])["cases"]]
    many = b"def run(reads, report):\n    return str([reads.dataset_lines(dataset=report, from_line=n + 1).ok for n in range(13)])"
    lines = [{"read": "dataset_lines", "arguments": {"dataset": "A.B", "from_line": n + 1}, "gives": {"rows": [], "last": 1}} for n in range(12)]
    said += [case["failed"] for case in runs.judge([own[0], many, json.dumps([{"arguments": {"report": "A.B"}, "reads": lines, "must_hold": ["a"]}]).encode()])["cases"]]
    empty = own[1].replace(b"part.rows:", b"part.rows[:0]:").replace(b"if part.whole:", b"if True:").replace(b"if not part.whole:", b"if False:")
    said += [case["failed"] for case in runs.judge([own[0], empty, cut.replace(b"rows:\n", b"rows: []\n").replace(b"          - {", b"          # {")])["cases"]]
    table = guide.partition("## 7. ")[2]
    quoted = [one for row in table.splitlines() if row.startswith("| `") and "`try`:" not in row for one in re.findall(r"`([^`]+)`", row.split("|")[1])]
    assert len(quoted) > 8
    assert [one for one in quoted if not any(re.search(".*".join(map(re.escape, one.split("…"))), told) for told in said)] == []

    # new writes it again, never through a link, and leaves a file of the site's own alone.
    (tmp_path / "GUIDE.md").symlink_to(tmp_path / "elsewhere")
    assert site_tools.main(["new", "site_one", "--in", str(tmp_path)]) == 0
    assert (tmp_path / "GUIDE.md").read_text() == guide and not (tmp_path / "elsewhere").exists()
    assert site_tools.main(["check", str(tmp_path / "site_one")]) == 0  # the folder of a tool stands for its project
    assert "A user would ask:" in (tmp_path / site_tools.PAGE).read_text()
    (tmp_path / "GUIDE.md").write_text("# Our house rules\n")
    capsys.readouterr()
    assert site_tools.main(["new", "site_two", "--in", str(tmp_path)]) == 0
    assert (tmp_path / "GUIDE.md").read_text() == "# Our house rules\n" and "so it stays as it is. To have the guide" in capsys.readouterr().out
    (tmp_path / "GUIDE.md").write_text(guide.split("\n")[0] + "\nof an earlier release\n")
    assert site_tools.main(["new", "site_three", "--in", str(tmp_path)]) == 0 and (tmp_path / "GUIDE.md").read_text() == guide


def test_judging_ends_in_time_and_names_the_cases_that_it_did_not_reach(monkeypatch):
    monkeypatch.setattr(runs, "JUDGE_S", 0.6)
    case = {"arguments": {"target": "x", "pid": 1}, "must_hold": ["a"], "reads": []}
    verdict = runs.judge(files("site_hangs", HOSTILE["never_ends"], ["dataset_read"], HOSTILE_FORM["arguments"], [case] * 3))
    assert [one["failed"][:20] for one in verdict["cases"]] == ["tool.py: it did not ", *["not reached: the 0.6"] * 2]


def test_a_case_says_why_it_fails():
    form, code, cases = USEFUL["site_compare"]
    (case,) = json.loads(cases)
    lacks, holds = runs.judge((form, code, json.dumps([{**case, "reads": case["reads"][:1]}, {**case, "must_not_hold": ["PGM=SIX"]}]).encode()))["cases"]
    assert holds["failed"].startswith("the text holds 'PGM=SIX'. It is: ---")
    assert lacks["failed"].startswith('the tool asks for dataset_read with {"dataset": "A.B.JCL(X2)"}, which this case does not hold.')


# ---- deploy and status, on a namespace made up here


class Namespace:
    """What kubectl reaches: one ConfigMap with its version, the runner with it as its folder, and the agent beside it."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.config, self.on, self.count = folder, None, True, 0
        self.agent_env = [{"name": "SITE_TOOLS_URL", "value": "http://rag-site-tools:8090"}]  # as the chart gives it while the tools are on
        self.runner = service.Runner(folder, "r1")
        self.runner.ways_out = []
        self.agent = {"reads": list(contract.READS)}
        self.meanwhile = lambda: None  # done while the pod judges
        self.answers = True  # whether what is written has an answer; "never": it does not even arrive; "last": nothing has one after it
        self.away = False

    def ask(self, what: str, body: bytes) -> dict:
        try:
            if what == "judge":
                self.meanwhile()
                return self.runner.judge(json.loads(body))
            return self.runner.tools() if what == "tools" else {"runner": self.runner.tools(), **self.agent}
        except service.Refused as refused:
            return {"code": refused.code}

    def write(self, config: dict) -> None:
        self.count += 1
        self.config = {**config, "metadata": {**config["metadata"], "resourceVersion": str(self.count)}}
        shutil.rmtree(self.folder, ignore_errors=True)
        self.folder.mkdir()
        for name, text in config["data"].items():
            (self.folder / name).write_bytes(text.encode())

    def call(self, _cluster, *words, given=b"", seconds=60.0):
        def done(out=b"", err=b""):
            return subprocess.CompletedProcess(words, 1 if err else 0, out, err)
        if words[0] == "get":
            if self.away:
                return done(err=b"no answer in time")
            agent = {"spec": {"template": {"spec": {"containers": [{"name": "agent", "env": self.agent_env}]}}}}
            found = self.config if words[1] == "configmap" else agent if words[2] == "rag-agent" else {"kind": "Deployment"} if self.on else None
            return done(json.dumps(found).encode() if found else b"")
        if words[0] == "exec":
            return done(b"  " + json.dumps(self.ask(words[-1], given)).encode())
        if self.answers == "never":
            return done(err=b"no answer in time")
        config = json.loads(given)
        there = self.config and self.config["metadata"]["resourceVersion"]
        if (words[0] == "create") is bool(there) or config["metadata"].get("resourceVersion") != there:
            return done(err=b"Error from server (Conflict): the object has been modified")
        self.write(config)
        self.away = self.answers == "last"
        return done(err=b"" if self.answers is True else b"no answer in time")


@pytest.fixture
def namespace(tmp_path, monkeypatch):
    here = Namespace(tmp_path / "live")
    monkeypatch.setenv("NAMESPACE", "ns")
    monkeypatch.setenv("KC", "kubectl")
    monkeypatch.setattr(site_tools.Cluster, "call", lambda *words, **more: here.call(*words, **more))
    clock = types.SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: pytest.fail("the pod has them at once"))
    monkeypatch.setattr(site_tools, "time", clock)  # of this module alone: everything else in the process has to sleep
    return here


@pytest.fixture
def clone(tmp_path):
    """The bastion's clone of the site's project, and a function that commits there, on main or on a branch that is merged."""
    origin, here = tmp_path / "origin.git", tmp_path / "clone"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(here)], check=True, capture_output=True)

    def commit(tools=None, push=True) -> str:
        if tools is not None:
            for path in here.glob("site_*"):
                shutil.rmtree(path)
            _project(here, tools)
        _git(here, "add", "-A")
        _git(here, "commit", "-qm", "change")
        if push:
            _git(here, "push", "-q", "origin", "HEAD:main")
        return subprocess.run(["git", "-C", str(here), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    commit.folder = here
    return commit


def test_deploy_puts_live_what_the_pod_passed_byte_for_byte_and_says_what_is_wrong_with_the_rest(clone, namespace, capsys):
    form, code, cases = USEFUL["site_compare"]
    fails = (form.replace(b"site_compare", b"site_wrong"), code, cases.replace(b"+//S2 EXEC PGM=SIX", b"+//S2 EXEC PGM=TEN"))
    # Files as no checkout would give them back: a line end that git changes on its way out, and letters beyond ASCII.
    odd = code.replace(b"\n", b"\r\n") + "# של\n".encode()
    commit = clone({"site_compare": (form, odd, cases), "site_wrong": fails, "site_total": USEFUL["site_total"]})
    where = str(clone.folder)
    assert site_tools.main(["deploy", commit, where]) == 2
    assert f"git -C {where} remote set-head origin --auto" in capsys.readouterr().err  # which branch is the default one is never guessed
    _git(clone.folder, "remote", "set-head", "origin", "--auto")
    (clone.folder / "site_compare/tool.py").write_text("a change that nobody reviewed")

    assert site_tools.main(["deploy", commit[:12], where]) == 1
    out = capsys.readouterr().out
    digest = contract.digest(form, odd)
    assert namespace.config["data"] == {
        "site_compare.tool.yaml": form.decode(), "site_compare.tool.py": odd.decode(), "site_compare.receipt": contract.receipt(digest, "r1").decode(),
        "site_total.tool.yaml": USEFUL["site_total"][0].decode(), "site_total.tool.py": USEFUL["site_total"][1].decode(),
        "site_total.receipt": contract.receipt(contract.digest(*USEFUL["site_total"][:2]), "r1").decode()}
    assert {one["name"] for one in namespace.runner.tools()["tools"]} == {"site_compare", "site_total"}
    assert f"  site_compare: passed, version {contract.version(digest)}\n" in out and "Live now: site_compare, site_total\n" in out
    assert re.search(r"  site_wrong: NOT live\n    cases.yaml line 1: the text does not hold .*PGM=TEN.*PGM=SIX.*\n", out)
    assert f"The core's qualification with these tools offered: not run. To run it: {site_tools.SELF} deploy {commit[:12]} {where} --qualify\n" in out
    # Whoever may read the ConfigMap learns where, and nothing of the recorded data.
    assert json.loads(namespace.config["metadata"]["annotations"]["rosetta.site-tools/left-out"]) == [{"tool": "site_wrong", "where": "cases.yaml line 1"}]
    # status does not know the words. The command that it names finds them, whatever lies in DIR by now.
    (clone.folder / "site_wrong/cases.yaml").write_bytes(cases)
    live = namespace.config["data"]
    assert site_tools.main(["status"]) == 0
    _, command = capsys.readouterr().out.split(f"site_wrong: not live, cases.yaml line 1 did not pass. To see why: {site_tools.SELF} ")
    assert site_tools.main(command.split(",")[0].replace("DIR", where).split()) == 1
    assert re.search(r"site_wrong: NOT live\n    cases.yaml line 1: .*PGM=TEN", capsys.readouterr().out) and namespace.config["data"] == live

    shutil.rmtree(clone.folder / "site_total")
    (clone.folder / "site_total").symlink_to("site_compare")
    (clone.folder / "site_wrong/tool.py").unlink()
    (clone.folder / "site_wrong/tool.py").symlink_to("/etc/hostname")
    held = namespace.config
    assert site_tools.main(["deploy", clone(), where]) == 1  # none passes: the live set stays
    out = capsys.readouterr().out
    assert "site_total: NOT live\n    it is a file or a link and no folder" in out and "site_wrong: NOT live\n    tool.py is missing or a link" in out
    assert "No tool passed, so nothing was changed" in out and namespace.config is held


@pytest.mark.parametrize(("code", "said", "exit_code"), [
    (0, "Lost: none\nResult: no row is lost", 0), (1, "Lost: read_needed\nResult: a row is lost", 1),
    (1, "Result: a row is lost, and the model did not answer everything", 1), (4, "Result: no result", 3), (3, "", 3), (1, "", 3),
    (0, "row  without  with", 3), (1, "Result: no row is lost", 3)],
    ids=["none", "a-row", "a-row-and-then-no-answers", "no-result", "broke-off", "no-connection", "the-connection-ended", "the-connection-broke-behind-the-page"])
def test_deploy_can_ask_the_agent_whether_the_live_tools_draw_the_model_away(clone, namespace, monkeypatch, capfd, tmp_path, code, said, exit_code):
    """It gets the versions put live and of each tool the first question of its cases, after the agent has the tools. A lost row takes none away.
    The client of the cluster ends with 1 for a lost connection too, so a result is the comparison's own last line."""
    asked, client = [], tmp_path / "client"
    client.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {tmp_path}/words\ncat > {tmp_path}/sent\necho '{said}'\nexit {code}\n")
    client.chmod(0o700)
    qualified = site_tools.qualified
    monkeypatch.setattr(site_tools, "wait_until_seen", lambda _, offered: asked.append(offered))
    monkeypatch.setattr(site_tools, "qualified", lambda _, *more: qualified(SimpleNamespace(kc=str(client), namespace="ns"), *more))
    form, program, cases = USEFUL["site_compare"]
    first, *more = json.loads(cases)
    cases = json.dumps([first, {**first, "question": "What differs?"}, {**first, "question": "Later?"}, *more]).encode()
    wrong = (b"no form", program, cases)  # one that does not pass is named, and leaves the exit code to the comparison
    commit = clone({"site_compare": (form, program, cases), "site_total": USEFUL["site_total"], "site_wrong": wrong})
    _git(clone.folder, "remote", "set-head", "origin", "--auto")
    assert site_tools.main(["deploy", commit, str(clone.folder), "--qualify", "--model-id", "coder"]) == exit_code
    (live,), words = asked, (tmp_path / "words").read_text().splitlines()
    assert words[:8] == ["-n", "ns", "exec", "-i", "deploy/rag-agent", "-c", "agent", "--"] and words[8:] == [
        "python3", "-m", "rosetta.eval.site_tool_qualification", "--model-id", "coder"]
    assert json.loads((tmp_path / "sent").read_text()) == {"tools": live, "questions": [{"tool": "site_compare", "question": "What differs?", "arguments": first["arguments"]}]}
    assert set(live) == {"site_compare", "site_total"} == {one["name"] for one in namespace.runner.tools()["tools"]}
    out = capfd.readouterr().out
    assert out.endswith("Not live, for they did not pass: site_wrong\n")
    assert said in out and ("no result. The tools are live all the same\n" in out) is (exit_code == 3) and "not run" not in out


def test_a_folder_with_a_name_that_no_tool_may_have_stops_no_other_tool(clone, namespace, capsys):
    """The pod gives no verdict on such a name, so it is judged here. Folders that only look like a tool are named and left alone."""
    names = ("site_A2", "site_" + "x" * 28, "site_two-words")
    for folder in ("examples", "docs"):
        (clone.folder / folder).mkdir()
        (clone.folder / folder / ("tool.py" if folder == "examples" else "guide.md")).write_text("no tool")
    commit = clone({name: USEFUL["site_total"] for name in (*names, "site_total")})
    _git(clone.folder, "remote", "set-head", "origin", "--auto")
    assert site_tools.main(["deploy", commit, str(clone.folder)]) == 1
    out = capsys.readouterr().out
    assert "Live now: site_total\n" in out and all(f"  {name}: NOT live\n    no tool may have this name. After site_ it has 1 to 27 lower-case" in out for name in names)
    assert out.startswith("Not looked at: examples. The folder of a tool has a name that begins with site_\n") and "docs" not in out
    assert site_tools.main(["deploy", clone({"site_total": USEFUL["site_total"]}), str(clone.folder)]) == 0  # examples/ is nothing to correct
    assert site_tools.main(["check", str(clone.folder)]) == 0
    out = capsys.readouterr().out
    assert "Not looked at: examples." in out and "\n1 tool, all cases passed; " in out


def test_only_a_state_of_the_default_branch_goes_live(clone, namespace, monkeypatch, tmp_path, capsys):
    where = str(clone.folder)
    (clone.folder / "scripts/airgap").mkdir(parents=True)  # as a project has it whose pipeline runs check: no reason to take it for the release
    (clone.folder / "scripts/airgap/site_tools.py").write_text("")
    first = clone({"site_compare": USEFUL["site_compare"]})
    _git(clone.folder, "remote", "set-head", "origin", "--auto")
    _git(clone.folder, "checkout", "-qb", "change")
    inside = clone({"site_total": USEFUL["site_total"]}, push=False)
    clone({"site_compare": USEFUL["site_compare"], "site_total": USEFUL["site_total"]}, push=False)
    assert site_tools.main(["deploy", inside, where]) == 2  # not merged, not even pushed
    _git(clone.folder, "checkout", "-q", "main")
    _git(clone.folder, "merge", "-q", "--no-ff", "-m", "merge", "change")
    _git(clone.folder, "push", "-q", "origin", "main")
    assert site_tools.main(["deploy", inside, where]) == 2  # merged as a part of the change, but nobody approved it as it stands there
    assert "was never the state of origin/main, the default branch" in capsys.readouterr().err
    for wrong, told in (("main", "7 or more of its digits"), ("0" * 40, "fetch origin")):
        assert site_tools.main(["deploy", wrong, where]) == 2
        assert told in capsys.readouterr().err
    with monkeypatch.context() as other:  # typed in the folder of the release, or with a folder that is no clone: nobody is sent to fetch there
        other.chdir(site_tools.ROOT)
        for folder in ([], [str(tmp_path)]):
            assert site_tools.main(["deploy", first, *folder]) == 2
            told = capsys.readouterr().err
            assert f"name that one after {first}" in told and "fetch" not in told
    with monkeypatch.context() as other:  # a clone of another account: git has the reason and what to type
        for name, value in (("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1"), ("GIT_CONFIG_GLOBAL", "/dev/null"), ("GIT_CONFIG_SYSTEM", "/dev/null")):
            other.setenv(name, value)
        assert site_tools.main(["deploy", first, where]) == 2
        assert re.search("dubious ownership.* git config --global --add safe.directory ", capsys.readouterr().err)
    assert namespace.config is None
    # git may be told to show another object in the place of one; the bytes of the commit stay what they are.
    _git(clone.folder, "replace", f"{first}:site_compare/tool.py", f"{inside}:site_total/tool.py")
    assert site_tools.main(["deploy", first, where]) == 0
    assert namespace.config["data"]["site_compare.tool.py"] == USEFUL["site_compare"][1].decode()
    assert "1 newer on origin/main" in capsys.readouterr().out

    # More is wrong than is printed: the command for the rest works as it stands there, whatever is checked out.
    form, code, cases = USEFUL["site_total"]
    many = json.dumps([{**json.loads(cases)[0], "must_hold": [f"word-{n}"]} for n in range(8)]).encode()
    wrong = clone({"site_many": (form.replace(b"site_total", b"site_many"), code, many)})
    clone({"site_total": USEFUL["site_total"]})
    assert site_tools.main(["deploy", wrong, where]) == 1
    _, command = capsys.readouterr().out.split("    and 3 more. To see all: ")
    done = subprocess.run(command.split("\n")[0].replace("python3", sys.executable), shell=True, cwd=site_tools.ROOT, capture_output=True, text=True, check=False)
    assert done.returncode == 1 and all(f"word-{n}" in done.stdout for n in range(8)), done


def test_a_deploy_that_breaks_off_or_meets_another_leaves_a_whole_set(clone, namespace, capsys):
    commit = clone({"site_compare": USEFUL["site_compare"], "site_total": USEFUL["site_total"]})
    _git(clone.folder, "remote", "set-head", "origin", "--auto")
    ask = ["deploy", commit, str(clone.folder)]
    theirs = {"metadata": {"name": "rag-site-tools"}, "data": {"site_theirs.tool.yaml": "x"}}

    def stops():
        raise KeyboardInterrupt
    for meanwhile, code, told in (
            (stops, 130, "stopped. The live set is whole"),
            (lambda: setattr(namespace, "runner", service.Runner(namespace.folder, "r2")), 2, "the pod was replaced while it judged site_"),
            (lambda: namespace.write(theirs), 2, "somebody else changed the tools in the meantime, and theirs stay")):
        namespace.meanwhile = meanwhile
        assert site_tools.main(ask) == code
        assert told in capsys.readouterr().err
    assert namespace.config["data"] == theirs["data"]
    namespace.meanwhile = lambda: None
    namespace.answers = "never"
    assert site_tools.main(ask) == 2
    assert "cannot be written, and the tools of before stay: no answer in time" in capsys.readouterr().err
    namespace.config, namespace.answers = None, False  # written, and only the answer is lost
    assert site_tools.main(ask) == 0 and "Live now: site_compare, site_total" in capsys.readouterr().out
    namespace.write(theirs)
    namespace.answers = "last"
    assert site_tools.main(ask) == 2
    assert "gave no answer, so nobody knows which set is live. Look with: " in capsys.readouterr().err and set(namespace.config["data"]) != set(theirs["data"])
    namespace.write(theirs)
    namespace.answers, namespace.away = True, False
    namespace.runner.judge = lambda _: (_ for _ in ()).throw(service.Refused(503, "outside"))
    assert site_tools.main(ask) == 2
    assert "site_compare got no verdict: something else than the tool ended its process in the pod" in capsys.readouterr().err
    assert namespace.config["data"] == theirs["data"]


def test_status_says_what_is_offered_what_is_not_and_why(clone, namespace, monkeypatch, capsys):
    def status():
        code = site_tools.main(["status"])
        return code, capsys.readouterr().out
    assert status() == (0, "Live set: none\nRelease: r1\n")
    commit = clone({"site_compare": USEFUL["site_compare"], "site_total": USEFUL["site_total"]})
    _git(clone.folder, "remote", "set-head", "origin", "--auto")
    assert site_tools.main(["deploy", commit, str(clone.folder)]) == 0
    capsys.readouterr()
    code, out = status()
    assert code == 0 and out.startswith(f"Live set: 2 tools of commit {commit[:12]}\nRelease: r1\n  site_compare: offered, version ")

    # Notes that somebody wrote by hand leave the rest as it is.
    namespace.config["metadata"]["annotations"]["rosetta.site-tools/left-out"] = "[1]"
    assert status() == (code, out)
    namespace.agent["reads"] = ["dataset_lines"]
    assert "site_compare: offered to nobody, for this site's settings do not offer dataset_read" in status()[1]
    namespace.agent = {"runner": {"code": "away"}, "reads": list(contract.READS)}
    namespace.runner.ways_out = ["the name server"]
    code, out = status()
    assert code == 1 and "The agent does not reach the pod" in out and "The pod reaches the name server, though" in out
    # Only the way into the agent's pod is closed to this login: that says nothing of the agent.
    namespace.agent, namespace.runner.ways_out = {"code": "no_answer", "said": "pods is forbidden"}, None
    code, out = status()
    assert code == 1 and "its own pod cannot be asked (pods is forbidden)" in out and "The agent does not reach" not in out
    assert "which groups SITE_TOOL_GROUPS lets have the tools" in out
    assert "was not looked at yet" in out
    namespace.agent = {"reads": list(contract.READS), "groups": "ops,storage"}
    assert "Offered only to ops,storage: SITE_TOOL_GROUPS\n" in status()[1]

    # An upgrade: the pod of the next release offers none of them, and says so to whoever deployed it, with the command.
    namespace.runner, namespace.agent = service.Runner(namespace.folder, "r2"), {"reads": list(contract.READS)}
    again = f"deploy {commit} DIR"
    assert status()[1].count(f"not offered, it was judged in another release. Run: {site_tools.SELF} {again}") == 2
    for release, config, lines in (("r2", namespace.config, 1), ("r1", namespace.config, 0), ("r2", {}, 0), ("r2", [], 0)):
        monkeypatch.setattr("sys.stdin", type("In", (), {"buffer": io.BytesIO(json.dumps(config).encode())}))
        assert site_tools.main(["after-a-release", release]) == (1 if config == [] else 0)
        told = capsys.readouterr().out
        assert told.count("\n") == lines and (not lines or again in told)

    assert site_tools.main(["deploy", "--none"]) == 0
    assert namespace.config["data"] == {} and "Taken away: site_compare, site_total" in capsys.readouterr().out
    assert site_tools.main(["deploy", "--none"]) == 0
    assert capsys.readouterr().out == "No tool of the site is live\n"
    # A pod that cannot be asked, stopped or for want of rights, is not waited for, and nothing is claimed about it.
    namespace.write({"metadata": {}, "data": {"site_x.tool.yaml": "x"}})
    asked, namespace.ask = namespace.ask, lambda *_: {"code": "no_answer"}
    assert site_tools.main(["deploy", "--none"]) == 0
    assert "Not checked, for the pod cannot be asked" in capsys.readouterr().out and namespace.config["data"] == {}
    assert "Offered: none, for the pod cannot be asked" in status()[1]
    namespace.ask = asked
    namespace.runner.no_walls = runs.NO_WALLS_TOLD
    monkeypatch.setattr(runs, "walls", lambda: runs.NO_WALLS_TOLD)
    assert "ask the platform team which seccomp profile the pod gets" in status()[1]
    namespace.on = False  # a pod that is missing is a fault; one that the last deploy was told to leave out is none
    namespace.write({"metadata": {}, "data": {"site_x.tool.yaml": "x"}})
    code, out = status()
    assert code == 1 and "has no rag-site-tools. Run airgap:deploy" in out
    namespace.agent_env = []
    code, out = status()
    assert code == 0 and "switched off: SITE_TOOLS_ENABLED was not true at the last airgap:deploy" in out

    read, closed = os.pipe()  # status | head
    os.close(read)
    with open(closed, "wb") as gone:
        done = subprocess.run([sys.executable, site_tools.__file__, "status"], env={**os.environ, "NAMESPACE": "ns", "KC": "true"}, stdout=gone, stderr=subprocess.PIPE, check=False)
    assert done.stderr == b""


# ---- author and try

KEY = "sk-0123456789abcdef0123456789abcdef"
LINES = 'def run(reads, target, pid):\n    found = reads.dataset_lines(dataset=target, find=["X"])\n    return "\\n".join([f"{len(found.rows)} lines of {target}", *(row["text"] for row in found.rows)])'


def _answer(text="fine", reads=(), **more):
    return {"tool": "site_draft", "version": "abcdef123456", "problems": [], "text": text, "told": "", "basis": "It rests on: dataset_lines A.B (whole).",
            "arguments": {"target": "A.B", "pid": 7}, "now": "2026-12-31T09:30:00", "reads": reads and [*reads], **more}


def _read(rows, target="A.B", **answer):
    return {"read": "dataset_lines", "arguments": {"dataset": target, "find": ["X"]},
            "answer": {"ok": True, "why": "", "whole": True, "rows": [{"number": n, "text": one, "hit": True} for n, one in enumerate(rows, 1)], "last": 9, **answer}}


@pytest.fixture
def draft(tmp_path):
    """The folder of a tool without cases."""
    form = {"target": {"kind": "mvs_dataset"}, "pid": {"kind": "integer", "minimum": 0, "maximum": 9}}
    _project(tmp_path / "project", {"site_draft": files("site_draft", LINES, ["dataset_lines"], form, [])})
    folder = tmp_path / "project" / "site_draft"
    (folder / "cases.yaml").unlink()
    return folder


@pytest.fixture
def web(tmp_path):
    """An Open WebUI with TLS that answers every request with `web.answers` in turn: a status, or what the Pipe says."""
    import ssl
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from tests.helpers_agent_local import write_certificate

    class Web(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            server.asked.append((self.path, self.headers["Authorization"], body))
            said = server.answers.pop(0)
            self.send_response(said if isinstance(said, int) else 200)
            self.send_header("Location", "/elsewhere")
            self.end_headers()
            self.wfile.write(json.dumps({"detail": f"upstream {KEY}"} if isinstance(said, int) else {"choices": [{"message": {"content": json.dumps(said)}}]}).encode())
        do_GET = do_POST

        def log_message(self, *_):
            pass
    server = HTTPServer(("127.0.0.1", 0), Web)
    server.asked, server.answers = [], []
    server.ca = write_certificate(tmp_path, "localhost")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(server.ca, server.ca.with_name("tls.key"))
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def lent(web, tmp_path):
    """`author` as a person starts it, at a terminal of its own: the process, its socket and what it showed so far."""
    import grp
    import pty

    path, (master, terminal) = tmp_path / "s", pty.openpty()
    mine = grp.getgrgid(os.getgid()).gr_name
    process = subprocess.Popen(
        [sys.executable, site_tools.__file__, "author", "--url", f"https://localhost:{web.server_port}", "--group", mine, "--socket", str(path), "--ca-file", str(web.ca)],
        stdin=terminal, stdout=terminal, stderr=terminal, start_new_session=True, env={**os.environ, "HTTPS_PROXY": "http://127.0.0.1:1"})
    os.close(terminal)
    shown = bytearray()

    def until(word):
        deadline = time.monotonic() + 20
        while word.encode() not in shown and time.monotonic() < deadline:
            if select.select([master], [], [], 0.2)[0]:
                with contextlib.suppress(OSError):  # the terminal of a process that ended
                    shown.extend(os.read(master, 4096))
        assert word.encode() in shown, shown.decode()
        return shown.decode()
    until("not shown): ")
    os.write(master, KEY.encode() + b"\n")
    until("Ctrl-C ends it")
    try:
        yield SimpleNamespace(process=process, path=path, until=until)
    finally:
        process.kill()
        process.wait()
        os.close(master)


def test_an_authors_key_stays_in_one_process_and_sends_nothing_but_drafts(lent, web, draft, capsys):
    import stat

    from rosetta.agent.site_drafts import asked_of

    has = lent.path.lstat()
    assert (stat.S_IMODE(has.st_mode), has.st_gid) == (0o660, os.getgid())
    proc = Path(f"/proc/{lent.process.pid}")
    assert KEY.encode() not in (proc / "cmdline").read_bytes()
    with pytest.raises(PermissionError):  # another program of this account does not get at its memory
        (proc / "mem").open("rb").read(1)

    def run(*more):
        code = site_tools.main(["try", str(draft), "target=A.B", "pid=7", "--socket", str(lent.path), *more])
        return code, capsys.readouterr()
    web.answers = [_answer("2 lines of A.B\nsecret-word X", [_read(["secret-word X", "X"])])]
    code, said = run("--question", "on SYSA")
    assert code == 0 and "2 lines of A.B\nsecret-word X\nIt rests on: dataset_lines A.B (whole)." in said.out, said
    ((path, authorization, body),) = web.asked
    assert (path, authorization) == ("/api/chat/completions", f"Bearer {KEY}") and re.fullmatch(rb"[A-Za-z0-9_-]+", body)
    asked = asked_of(json.dumps({"draft": body.decode()}).encode())
    assert (asked.name, asked.arguments, asked.question) == ("site_draft", {"target": "A.B", "pid": 7}, "on SYSA")
    assert [base64.b64decode(one) for one in asked.files] == [(draft / one).read_bytes() for one in contract.FILES[:2]]

    # Whoever may open the socket can put nothing else before the key.
    good = {"name": "site_draft", "files": ["", ""], "arguments": {}, "question": ""}
    wrong = ({"more": 1}, {"name": "dataset_read"}, {"files": [""]}, {"files": [1, 2]}, {"arguments": []}, {"question": 1}, {"arguments": {"a": "x" * 200_000}})
    for raw in (b"", b"GET / HTTP/1.1", b"[]", json.dumps({"messages": [], "files": [{"type": "chat", "id": "x"}]}).encode(),
                *(json.dumps({**good, **one}).encode() for one in wrong)):
        with socket.socket(socket.AF_UNIX) as end:
            end.connect(str(lent.path))
            end.sendall(raw)
            end.shutdown(socket.SHUT_WR)
            assert json.loads(site_tools._all(end, 10_000, 10))["code"] in ("no_draft", "too_large"), raw[:60]
    assert len(web.asked) == 1

    # No word of a server is shown, a key follows no redirect, and one that is refused ends the program, which says why.
    web.answers = [401]
    assert "does not know this API key" in site_tools.Sender(f"https://localhost:{web.server_port}", KEY, str(web.ca)).send("x")["told"]
    for status, told in ((302, "HTTP 302"), (400, "The usual cause .* Rosetta - Medium.* tell the operators"), (500, "HTTP 500"), (403, "may make keys")):
        web.answers = [status]
        code, said = run()
        assert code == 2 and re.search(told, said.err) and "upstream" not in said.err
    assert [one[0] for one in web.asked] == ["/api/chat/completions"] * 6
    shown = lent.until("Nobody can use the key here any more")
    assert lent.process.wait(10) == 0 and not lent.path.exists()
    assert "Open WebUI refused the key. Its owner must be in a group that may make keys, and the operator must have named authors" in shown
    assert "site_draft abcdef123456: answered" in shown and shown.count("not a draft: no_draft") == 10
    assert not any(word in shown for word in (KEY, "secret-word", "A.B", "upstream"))
    assert run()[1].err.startswith("site_tools.py: nobody lends the right to try drafts here")


def test_an_author_is_told_what_is_in_the_way(tmp_path, monkeypatch, capsys):
    import grp

    mine, path = grp.getgrgid(os.getgid()).gr_name, tmp_path / "s"
    monkeypatch.setattr(site_tools.getpass, "getpass", lambda _: "a password")
    monkeypatch.setattr(site_tools.ctypes, "CDLL", lambda *_, **__: SimpleNamespace(prctl=lambda *_: 0))
    monkeypatch.setattr(site_tools.resource, "setrlimit", lambda *_: None)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))

    def said(url="https://localhost", group=mine):
        assert site_tools.main(["author", "--url", url, "--group", group, "--socket", str(path)]) == 2
        return capsys.readouterr().err
    for url in ("http://localhost", "localhost", "https://localhost/api", "https://a:b@localhost", "https://localhost?x=1"):
        assert "--url is the address of Open WebUI" in said(url)
    assert "no group none-such" in said(group="none-such")
    assert "that is no API key" in said() and not path.exists()
    with monkeypatch.context() as other:  # who owns the folder can put another socket into it
        uid = os.getuid() + 1
        other.setattr(os, "getuid", lambda: uid)
        assert f"{tmp_path} belongs to account" in said() and not path.exists()
    path.write_text("mine")
    assert "is not yours" in said() and path.read_text() == "mine"
    path.unlink()
    with socket.socket(socket.AF_UNIX) as other:
        other.bind(str(path))
    assert "that is no API key" in said()  # a place that nobody listens at any more is in nobody's way
    with site_tools.listening(str(path), mine) as door:  # nobody sends anything until the time is over
        began = time.monotonic()
        assert site_tools.lend(door, None, began + 0.05) == "8 hours are over." and time.monotonic() < began + 3
        for code in ("http_401", "http_403", "key_too_old"):  # a key that nobody takes any more is not held longer
            with socket.socket(socket.AF_UNIX) as end:
                end.connect(str(path))
                end.sendall(json.dumps({"name": "site_draft", "files": ["", ""], "arguments": {}, "question": ""}).encode())
                end.shutdown(socket.SHUT_WR)
                assert site_tools.lend(door, SimpleNamespace(send=lambda _, code=code: {"code": code, "told": f"why: {code}"}), time.monotonic() + 1) == f"why: {code}"
    with socket.socket(socket.AF_UNIX) as other:
        other.bind(str(path))
        other.listen()
        assert "another author has" in said() and path.exists()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert "at a terminal" in said()

    def closed(*_):
        raise PermissionError
    monkeypatch.setattr(socket.socket, "connect", closed)
    with pytest.raises(site_tools.Refused, match="in the group that the author named"):
        site_tools._asked(str(path), {})


def test_a_call_on_live_data_becomes_a_case_that_check_repeats(draft, monkeypatch, capsys):
    odd = "X שלום \N{RIGHT-TO-LEFT MARK}\x7f\x85\N{LINE SEPARATOR}\N{ZERO WIDTH NO-BREAK SPACE} \N{GRINNING FACE} \"q\" \\ : # {a}\t"
    answers, sent = [], []
    monkeypatch.setattr(site_tools, "_asked", lambda path, request: sent.append(request) or answers.pop(0))

    def run(*given):
        code = site_tools.main(["try", str(draft), *(given or ("target=A.B", "pid=7"))])
        return code, capsys.readouterr().out
    cases = draft / "cases.yaml"
    cut = {"whole": False, "told": "cut at 256 KB"}
    again = ", in place of the one with the same arguments"  # what the code before this one said is no case any more
    for pid, number, answer in ((7, "1.", _answer("9 lines of A.B" + "\nX" * 9, [_read(["X"] * 9)])), (8, "2.", _answer(f"2 lines of A.B\n{odd}\nX", [_read([odd, "X"])])),
                                (7, f"2{again}.", _answer("1 lines of A.B\nX", [_read(["X"], **cut)]))):
        answers[:] = [{**answer, "arguments": {"target": "A.B", "pid": pid}}]
        code, said = run("target=A.B", f"pid={pid}")
        assert code == 0 and f"has this call as case {number}" in said, said
        assert "\N{RIGHT-TO-LEFT MARK}" not in said + cases.read_text()
    found = runs.read([(draft / one).read_bytes() for one in contract.FILES], "site_draft")
    assert found["problems"] == [] and [one["now"] for one in found["cases"]] == ["2026-12-31T09:30:00"] * 2
    assert [next(iter(one["reads"].values())) for one in found["cases"]] == [_read([odd, "X"])["answer"], _read(["X"], **cut)["answer"]]
    assert site_tools.main(["check", str(draft.parent)]) == 0, capsys.readouterr()
    code_, was = draft / "tool.py", cases.read_bytes()
    code_.write_text(LINES.replace("lines of", "rows of"))
    assert site_tools.main(["check", str(draft.parent)]) == 1 and "the text does not hold" in capsys.readouterr().out
    code_.write_text(LINES)

    page = (draft.parent / site_tools.PAGE).read_text()
    assert "**Real data of the site, visible to all readers of the project, in case 1 and 2.**" in page
    assert page.count("Recorded 2026-12-31. What it expects is word for word the tool's own text: ask who has checked it.") == 2

    # What cannot be a case leaves the file as it is, and the person still gets the text.
    sent.clear()
    for answer, told in ((_answer("other", [_read(["X"])]), "the text does not hold"), (_answer("0 lines of A.B", reads=None), "too large"),
                         (_answer("1 lines of A.B", [_read(["X" * 1_100_000])]), "Record smaller reads")):
        answers[:] = [answer]
        code, said = run()
        assert code == 1 and answer["text"] in said and "No case was written" in said and told in said, said[-400:]
    for answer, told in ((_answer("", told="tool.py line 3: IndexError"), "tool.py line 3: IndexError"),
                         (_answer("", problems=[["tool.py", 1, "no import"]]), "tool.py line 1: no import")):
        answers[:] = [answer]
        code, said = run()
        assert code == 1 and told in said
    assert cases.read_bytes() == was and [*draft.glob(".cases*")] == [] and len(sent) == 5

    # Nothing is sent of a draft whose fault can be told here.
    for given, told in ((("target=a b", "pid=7"), "target is"), (("target=A.B",), "the arguments are target and pid"), (("target=A.B", "pid=x"), "pid is a whole number")):
        code, said = run(*given)
        assert code == 1 and told in said
    assert site_tools.main(["try", str(draft), "target"]) == 2 and site_tools.main(["try", str(draft.parent)]) == 2
    capsys.readouterr()
    for more, told in ((was * 9, "at most 20"), (b"- {}\n", "a case needs")):
        cases.write_bytes(was + more)
        code, said = run()
        assert code == 1 and told in said and "Nothing was sent." in said
    cases.unlink()
    code_.write_text("import os\n" + LINES)
    code, said = run()
    assert code == 1 and "tool.py line 1: " in said and len(sent) == 5


def test_a_second_try_never_makes_a_failing_case_pass(draft, monkeypatch, capsys):
    """ADR-0036: only a case with the total shows that a tool counts wrong, so no try may write the wrong total over a corrected one."""
    import yaml

    code_, cases, answers = draft / "tool.py", draft / "cases.yaml", []
    monkeypatch.setattr(site_tools, "_asked", lambda path, request: _answer(answers[0], [_read(["X"])], arguments=request["arguments"]))
    wrong, own = LINES.replace("{len(found.rows)}", "{len(found.rows) + 1}"), '  must_hold:\n    - "2 lines of A.B"\n    - "X"\n'

    def run(code=wrong, given=("target=A.B", "pid=7"), word="try"):
        code_.write_text(code)
        answers[:] = ["2 lines of A.B\nX" if code == wrong else "1 lines of A.B\nX"]
        return site_tools.main(["try", str(draft), *given] if word == "try" else ["check", str(draft.parent)]), capsys.readouterr().out
    assert run()[0] == 0 and run()[0] == 0
    first = cases.read_text()
    assert first.count("arguments: {\"target") == 1 and own in first
    cases.write_text(asks := first.replace("  recorded:", '  question: "How long is A.B?"\n  recorded:'))
    assert run()[0] == 0 and cases.read_text() == asks  # the words of a user stay when the case is recorded again
    cases.write_text(first)
    corrected = first.replace(own, "  must_hold: [1 lines of A.B]\n")
    dumped = yaml.safe_dump(yaml.safe_load(corrected))  # no remark is left, and another order
    more = {"must_not_hold": first + "  must_not_hold: [2 lines]\n", "alike": first + corrected, "alike, turned": corrected + first}
    for name, text in {"corrected": corrected, "dumped": dumped, **more}.items():
        cases.write_text(text)
        said = run(given=("pid=7", "target=A.B"))  # the order in which they are given makes no other call
        assert said[0] == 1 and "Kept your expectation; the text of now does not hold it" in said[1] and cases.read_text() == text, (name, said)
    assert run(word="check")[0] == 1
    cases.write_text(indented := "".join(f"  {line}" for line in (first + first.replace("7}", "8}")).splitlines(True)))
    assert run()[0] == 0 and cases.read_text() == indented  # not as try writes a list, so nothing can be taken out line by line
    # A case by hand, and what an older code said, are no less somebody's.
    cases.write_text(corrected.replace("  recorded: \"2026-12-31\"\n", ""))
    assert run()[0] == 0 and run(word="check")[0] == 1
    cases.write_text(first)
    assert "does not hold it" in run(LINES)[1] and cases.read_text() == first
    # The corrected tool holds the corrected case, which stays. The page tells what somebody wrote from what the tool says.
    for held, told in (("[1 lines of A.B]", "whether somebody confirmed them cannot be seen here"), ("[1 lines of]", "somebody wrote it")):
        cases.write_text(corrected.replace("[1 lines of A.B]", held))
        assert run(LINES)[0] == 0 and held in cases.read_text() and run(LINES, word="check")[0] == 0
        assert told in (draft.parent / site_tools.PAGE).read_text()
    cases.write_text(corrected.replace('  recorded: "2026-12-31"\n', "").replace("[1 lines of A.B]", "[1 lines of A.B, X]"))
    assert run(LINES, word="check")[0] == 0 and "\nWhat it expects is word for word the tool's own text: ask who has checked it." in (draft.parent / site_tools.PAGE).read_text()
    # Other names of the arguments, or a correction while try works: nothing is written.
    cases.write_text(first)
    form = (draft / "tool.yaml").read_text()
    (draft / "tool.yaml").write_text(form.replace("pid", "number"))
    assert run(wrong.replace("pid", "number"), ("target=A.B", "number=7"))[0] == 1 and cases.read_text() == first
    (draft / "tool.yaml").write_text(form)
    case_of = site_tools.case_of
    monkeypatch.setattr(site_tools, "case_of", lambda *asked: cases.write_text(corrected) and case_of(*asked))
    assert "was changed at the same time" in run()[1] and cases.read_text() == corrected and [*draft.glob(".cases*")] == []
