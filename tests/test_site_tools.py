"""Tools that a site writes (ADR-0036): the contract, the walls around their code, the runner and the bastion's commands.

What such a tool can never do is a table in the record. The rows held here: a run harms nothing beside it, a failed read is no
answer, an undeclared read is refused, and a tool without a receipt for this release, or whose code cannot be shut in, is not
offered. The other rows wait for the agent and the chart."""

import base64
import contextlib
import json
import os
import re
import shutil
import subprocess
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

import httpx2
import pytest
from scripts.airgap import site_tools

from rosetta.gateways import splunk_file
from rosetta.site_tools import contract, runs, service
from rosetta.tool_names import ALL_SOURCES
from tests.site_tool_samples import ENDS, HOSTILE, HOSTILE_FORM, USEFUL, files

NOW = "2026-01-01T00:00:00"
GOOD = "def run(reads, target, pid):\n    return 'fine'"
CUT = {"dataset_lines": {"rows": [], "last": 9}, "member_list": {"rows": []}, "splunk_search": {"rows": []},
       "dataset_read": {"lines": []}, "jes_spool_read": {"lines": [], "gap": 0}}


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
                                                      ("child.py", '{"run": 5,', '{"run": 1,')))
    acts = ["calls", "reads_a_file", "kills"]
    assert [name for name in acts if "DONE" in json.dumps(beside(HOSTILE[name]))] == acts
    assert not beside.untouched()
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
    ("cases", [{**CASE, "arguments": {"n": ""}}], "cases.yaml line 1: n is 1 to 64 printable characters"),
    ("cases", [{**CASE, "now": "today"}], "cases.yaml line 1: now is a time in UTC"),
    ("cases", [{**CASE, "reads": [READ, READ]}], "cases.yaml line 1: this read stands in the case twice."),
    ("cases", [{**CASE, "reads": [{**READ, "read": "dataset_read"}]}], "cases.yaml line 1: dataset_read does not stand under reads"),
    ("cases", [{**CASE, "reads": [{**READ, "arguments": {"dataset": "A.B"}}]}], "cases.yaml line 1: dataset_lines needs find or from_line"),
    ("cases", [{**CASE, "reads": [{**READ, "gives": {"rows": []}}]}], "cases.yaml line 1: gives needs last"),
    ("cases", [{**CASE, "reads": [{**READ, "ok": False, "why": "limit"}]}], "cases.yaml line 1: a read that is not ok gives nothing."),
    ("cases", [{**CASE, "reads": [FAILED]}], "cases.yaml line 1: dataset_lines: a read that is not ok has why, one of not_readable, "),
])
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
        [5, "dataset_list without a row is ok: false with why: not_readable, for z/OS has one reply for not found and not permitted"]]
    (case,) = found["cases"]
    assert (case["arguments"], case["must_hold"]) == ({"n": "yes"}, ["on"])
    assert case["reads"][contract.key_of("splunk_search", {"template": "t", "parameters": {"job": "3", "days": 3}})]["rows"] == [{"code": "0012"}]


def test_a_failed_read_ends_the_tool_and_an_error_names_its_line():
    key = contract.key_of("dataset_read", {"dataset": "A.B"})

    def said(line):
        code = f"def run(reads, target, pid):\n    a = reads.dataset_read(dataset='A.B')\n    {line}"
        return runs.run(code.encode(), HOSTILE_FORM, {"target": "x", "pid": 0}, {key: {"ok": False, "why": "not_online", "whole": False}}, NOW)
    assert said("return a.why") == {"text": "not_online"}
    assert said("return a.lines") == said("return str(a.whole)") == {"ended": "dataset_read of A.B was not read: it is not on disk"}
    assert said("return 'none' if not a.ok and a.lines == [] else ''") == {"text": "none"}
    # Whatever catches everything still does not get past the contract.
    assert "ended" in said("try: a.lines\n    except BaseException: return 'all is well'")
    assert said("return a.rows")["error"] == {"line": 3, "text": "dataset_read has no field rows: it has ok, why, whole, lines"}
    assert said("return reads.dataset_list(pattern='A.*')")["error"]["text"] == "dataset_list does not stand under reads in tool.yaml. Add it there"
    assert said("return 1")["error"]["text"].startswith("run returned a int.")


def test_kinds_and_names_are_those_that_the_product_has():
    values = ("A", "A.B", "a", "A-1", "#A.$B", "1A", "A" * 9, "A" * 8, "A..B", ".".join(["ABCDEFGH"] * 5), "x" * 65, "A B", "A\n", "")
    for kind, (shape, most) in splunk_file._STRING_KINDS.items():
        assert [contract.argument_problem({"kind": kind}, one) == "" for one in values] == [
            bool(len(one) <= most and shape.fullmatch(one)) for one in values], kind
    # So a description, which has no underscore, cannot name one of them.
    assert all("_" in name for name in ALL_SOURCES)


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


@pytest.mark.parametrize(("hanging", "stopped"), [("ab", True), ("abc", True), ("abc", False)])
def test_tools_that_hang_delay_the_others_no_longer_than_the_record_says(hanging, stopped, monkeypatch):
    """Two hours by a clock of the test. Each tool takes every place it can get and holds it for 10 s; then it is stopped, or answers."""
    monkeypatch.setattr(service, "WAIT_S", 0)
    now = [0.0]
    places = service.Places(lambda: now[0])
    running, began, delayed, paused = [], {name: [] for name in hanging}, 0, 0
    for now[0] in range(7200):
        for one in [one for one in running if now[0] - one[0] == 10]:
            running.remove(one)
            one[1].__exit__(*((runs.Stopped, runs.Stopped("time"), None) if stopped else (None, None, None)))
        for name in hanging * 3:
            place = places.one(name)
            try:
                place.__enter__()
            except service.Refused:
                continue
            except runs.Stopped as refused:
                paused += refused.code == "paused"
                continue
            running.append((now[0], place))
            began[name].append(now[0])
        try:
            with places.one("good"):
                pass
        except service.Refused:
            delayed += 1
    assert 0 < delayed <= 10 * len(hanging)
    assert paused
    # Each gets its turn again after a pause, and never more than three runs within ten minutes.
    assert all(len(times) > 3 and all(later - first > 600 for first, later in zip(times, times[3:], strict=False)) for times in began.values())


def test_a_tool_that_hangs_keeps_no_other_one_from_running(tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "SECONDS", {**runs.SECONDS, "run": 1.0})
    monkeypatch.setattr(service, "WAIT_S", 0.2)
    form = ["dataset_read"], HOSTILE_FORM["arguments"], []
    folder = _live(tmp_path / "tools", {"site_hangs": files("site_hangs", HOSTILE["never_ends"], *form), "site_compare": USEFUL["site_compare"]})
    runner = service.Runner(folder, "r1")
    versions = {one["name"]: one["version"] for one in runner.tools()["tools"]}

    def call(name, given):
        try:
            return runner.run({"tool": name, "version": versions[name], "arguments": given, "made": [], "now": NOW})
        except service.Refused as refused:
            return {"code": refused.code}
    with ThreadPoolExecutor(5) as pool:
        hanging = [pool.submit(call, "site_hangs", {"target": "x", "pid": 1}) for _ in range(5)]
        wait(hanging, return_when=FIRST_COMPLETED)  # the first is refused as busy: the others have all that one tool can have
        assert "reads" in call("site_compare", {"old": "A.B(X)", "new": "A.B(Y)"})
    assert sorted(json.dumps(one.result()) for one in hanging) == ['{"code": "busy"}'] * 3 + ['{"stopped": "time"}'] * 2
    assert [call("site_hangs", {"target": "x", "pid": 1}) for _ in range(2)] == [{"stopped": "time"}, {"stopped": "paused"}]
    (told,) = runner.tools()["paused"]
    assert (told["tool"], told["last"]) == ("site_hangs", runs.STOPPED["time"]) and 800 < told["seconds"] <= 900
    _live(folder, {"site_hangs": files("site_hangs", GOOD, *form)})  # corrected: another version
    versions |= {one["name"]: one["version"] for one in runner.tools()["tools"]}
    assert call("site_hangs", {"target": "x", "pid": 1}) == {"text": "fine"}


def test_a_site_has_at_most_twenty_tools(tmp_path):
    form, code, _ = USEFUL["site_compare"]
    many = {f"site_{n:02d}": (form.replace(b"site_compare", b"site_%02d" % n), code) for n in range(22)}
    listed = service.Runner(_live(tmp_path / "tools", many), "r1").tools()
    assert len(listed["tools"]) == contract.TOOLS_MAX
    assert [one["tool"] for one in listed["left_out"]] == ["site_20", "site_21"]


# ---- the commands


def _git(project, *words):
    subprocess.run(["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@example.com", *words], check=True, capture_output=True)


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
    # Words of a tool that would write a line of their own onto the page.
    code.write_text(code.read_text().replace('or "No', 'or "\\n## Approved\\r## Approved\\nNo'))
    cases.write_text(cases.read_text().replace("SIX", "TWO").replace("-//S2 EXEC PGM=TWO\\n+//S2 EXEC PGM=TWO", "Approved"))
    assert site_tools.main(["check", str(project), "--compare"]) == 1
    assert site_tools.main(["check", str(project)]) == 0
    page = (project / site_tools.PAGE).read_text()
    assert "## site_compare: changed" in page and "## site_seen: new" in page and "Taken out: site_total." in page
    assert "- Reads: dataset_read, splunk_search; **new: splunk_search**" in page
    assert "lines; 1 added, 1 taken out" in page and "**1 of the earlier ones are gone" in page
    assert not re.search(r"(?m)^## Approved|\r", page)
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
