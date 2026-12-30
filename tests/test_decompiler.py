"""The decompiler service, its profiles and its workbench. The server, its processes and its folders are real; the engine is
a small program that speaks the protocol of images/decompiler/engine and does what the "program" sent to it says.
The real engine: tests/decompiler_image_contracts.py."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode

import pytest

from rosetta.decompiler import engine as engines
from rosetta.decompiler import profile, service, workbench

REPO = Path(__file__).resolve().parents[1]
TOKEN = "a-token-of-this-test"
ENGINE = r"""
import json, os, struct, subprocess, sys, time
def say(**e): print(json.dumps(e), flush=True)
def number(): return struct.unpack(">i", sys.stdin.buffer.read(4))[0]
say(event="ready", ms=1)
data = sys.stdin.buffer.read(number())
do = json.loads(data[data.index(b"{"):])
open("notes", "wb").write(data)
if do.get("child"): subprocess.Popen([sys.executable, "-I", "-S", "-c", "import time; time.sleep(600)"])
def die(status): print("Terminating due to an error", flush=True); time.sleep(0.05); os._exit(status)
if "die" in do: die(do["die"])
if "grow" in do:
    os.symlink(sys.executable, "decompile"); p = subprocess.Popen(["./decompile", "-I", "-S", "-c", f"x = bytearray({do['grow']}); import time; time.sleep(600)"])
    do["functions"][0][3] = str(p.wait())
if "fill" in do: open("tmp/large", "wb").write(bytes(do["fill"]))
if "hang" in do or "fill" in do: time.sleep(600)
if "raw" in do: print(do["raw"], flush=True); time.sleep(600)
if "error" in do: say(event="error", code=do["error"]); sys.exit(0)
say(event="phase", name="load", ms=1)
while "until" in do and not os.path.exists(do["until"]): time.sleep(0.005)
say(event="phase", name="analysis", ms=1)
f = do["functions"]
say(event="functions", compiled="s390x zos", gaps=do.get("gaps", []), base=0x2A300000, sections=[["CODE", 0, 4096], ["MORE", 4096, 4096]], list=[[n, at, size if isinstance(size, list) else [[at, size]]] for n, at, size, _, _ in f])
def one(i):
    say(event="text", i=i, text=f[i][3], code=f[i][4])
    while "judge" in do and not os.path.exists(do["judge"]): time.sleep(0.005)
    if f[i][3] is not None: say(event="verdict", i=i, state=f[i][4], why="", line=-1, inputs=7, lines=3, of=4)
first = number()
if first >= 0: one(first)
if "then" in do: die(do["then"])
while "rest" in do and not os.path.exists(do["rest"]): time.sleep(0.005)
for i in range(len(f)):
    if i != first: one(i)
say(event="end")
"""
F = [["main", 0x10, 0x20, "int main(void) {\n  /* CHECK: half of\n     r3 */\n}", "agrees"], ["other", 0x1040, 8, "void other(void) {}", "differs"]]


class Home(engines.Home):
    def command(self, scratch, warm):
        return [sys.executable, "-I", "-S", "-c", ENGINE]


def program(**do):
    return json.dumps({"functions": F, **do}).encode()


class Client:
    def __init__(self, folder, budget_s=30.0, most=1 << 30):
        self.folder = folder / "scratch"
        self.folder.mkdir()
        self.service = service.Service(Home(folder, folder, folder), self.folder, budget_s, most, {"engine": "e", "profile": "p"}, alone=False)
        handler = type("Handler", (service.Handler,), {"service": self.service, "token": TOKEN.encode()})
        self.server = service.Server(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def call(self, method, path, body=None, token=TOKEN, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=30)
        c.request(method, path, body, {"Authorization": f"Bearer {token}", **headers})
        a = c.getresponse()
        return a.status, json.loads(a.read())

    def ask(self, body, **query):
        return self.call("POST", "/v1/c?" + urlencode({"wait": 20, **query}), body)

    def finished(self, body):
        while (a := self.ask(body))[1].get("state") == "running":
            time.sleep(0.005)
        return a

    def idle(self):
        """Waits until the next engine stands ready, so that nothing is left of the program before."""
        with self.service.changed:
            assert self.service.changed.wait_for(lambda: self.service.now is None and self.service.ready, 20)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(service.Service, "tick", 0.01)
    made = []

    def make(**over):
        made.append(Client(tmp_path, **over))
        return made[-1]

    yield make
    for c in made:
        c.server.shutdown()
        c.server.server_close()
        c.service.close()


@pytest.mark.parametrize("where", [{"function": "main"}, {"offset": "2F"}, {"section": "CODE", "offset": "10"}])
def test_function_comes_with_its_verdict_and_what_is_not_sure(client, where):
    status, a = client().ask(program(), **where)
    assert (status, a["functions_total"], a["engine"], a["profile"], a["mode_assumed"], a["base"]) == (200, 2, "e", "p", False, "2A300000")
    assert a["function"] == {"name": "main", "section": "CODE", "offset": "10", "length": 32, "verdict": "agrees", "why": "", "line": -1, "inputs": 7, "lines": [3, 4],
                             "marks": ["half of r3"], "marks_total": 1, "text": F[0][3], "from": 0, "chars": len(F[0][3]), "same_name": 1}


def test_a_function_longer_than_an_answer_is_given_from_the_character_that_is_asked_for(client):
    text = "".join(f"  step({n:07});\n" for n in range(30_000))
    c, body = client(), program(functions=[["main", 0x10, 8, text, "agrees"]])
    first, rest = (c.ask(body, function="main", **more)[1] for more in ({}, {"from": f"{service.ANSWER_CHARS:X}"}))
    assert first["function"]["text"] + rest["function"]["text"] == text and (first["truncated"], rest["truncated"]) == (True, False)
    assert [(a["function"]["from"], a["function"]["chars"]) for a in (first, rest)] == [(0, len(text)), (service.ANSWER_CHARS, len(text))]
    assert [c.ask(body, **wrong)[0] for wrong in ({"from": "10"}, {"function": "main", "from": "-1"})] == [400, 400]


def test_length_goes_to_the_end_of_the_last_piece_of_a_function(client):
    """Constants stand between the pieces, so the sum of these ends before the last instruction does."""
    a = client().ask(program(functions=[["main", 0x10, [[0x10, 4], [0x20, 8]], "x", "agrees"]]), offset="22")[1]
    assert (a["function"]["offset"], a["function"]["length"], a["functions"][0]["length"]) == ("10", 0x18, 0x18)


def test_list_alone_waits_for_every_text_and_counts_marks_and_checks(client):
    status, a = client().ask(program(functions=[*F, ["third", 0x1080, 8, "void third(void) {}", "not_checked"]]))
    assert (status, a["function"], a["truncated"], a["functions_total"], a["checked"]) == (200, None, False, 3, 2)
    assert [(f["name"], f["section"], f["offset"], f["marks"]) for f in a["functions"]] == [("main", "CODE", "10", 1), ("other", "MORE", "1040", 0), ("third", "MORE", "1080", 0)]


def test_long_work_says_where_it_stands_and_the_same_bytes_fetch_it(client, tmp_path):
    c, body = client(), program(until=str(tmp_path / "go"))
    status, a = c.ask(body, wait=0, function="main")
    assert (status, a["state"], a["phase"] in ("waiting", "analysis")) == (202, "running", True)
    (tmp_path / "go").touch()
    assert c.ask(body, function="main")[1]["function"]["verdict"] == "agrees"
    c.idle()
    (tmp_path / "go").unlink()  # it would not come to its end a second time
    assert c.ask(body, wait=0, function="other")[1]["function"]["verdict"] == "differs"


@pytest.mark.parametrize(("status", "code", "path", "token", "headers"), [
    (401, "unauthorized", "/v1/c", "another", {}), (401, "unauthorized", "/v1/c", "", {}), (404, "no_such_path", "/v1/d", TOKEN, {}),
    (411, "length_required", "/v1/c", TOKEN, {"Transfer-Encoding": "chunked"}), (411, "length_required", "/v1/c", TOKEN, {"Content-Length": "\xb2"}), (413, "too_large", "/v1/c", TOKEN, {"Content-Length": str((8 << 20) + 1)}),
    *[(400, "bad_request", "/v1/c?" + q, TOKEN, {}) for q in ("file=/etc/passwd", "offset=xyz", "offset=1000000", "wait=61", "wait=-1", "wait=%C2%B2", "amode=32", "function=" + "f" * 201,
                                                                          "function=main&offset=10", "function=main&section=CODE", "section=CODE")]])
def test_request_that_is_not_one_starts_nothing(client, capfd, status, code, path, token, headers):
    c = client()
    assert c.call("POST", path, b"", token, **headers) == (status, {"error": code})
    assert c.service.now is None
    assert f'"status": {status}, "code": "{code}"' in capfd.readouterr().err


@pytest.mark.parametrize(("status", "path", "token"), [(401, "/v1/c", "another"), (400, "/v1/c?file=x", TOKEN), (413, "/v1/c", TOKEN)])
def test_refusal_reaches_a_client_that_still_sends_its_program(client, status, path, token):
    """Closed with a body unread, a connection breaks: the reason would be lost, and it would look like a fault of the network."""
    assert client().call("POST", path, bytes(service.BODY_MAX + (status == 413)), token)[0] == status


@pytest.mark.parametrize(("do", "status", "code"), [({"hang": 1}, 504, "timeout"), ({"die": 3}, 413, "too_large"), ({"die": 134}, 422, "damaged"), ({"fill": 3_000_000}, 413, "too_large"),
                                                   ({"error": "damaged"}, 422, "damaged"), ({"error": "/etc/passwd"}, 422, "damaged"),
                                                   ({"raw": "[" * 100_000}, 422, "damaged"), ({"raw": '{"event": "text", "i": 1e999}'}, 422, "damaged")])
def test_hostile_program_costs_one_request_and_leaves_nothing(client, monkeypatch, do, status, code):
    monkeypatch.setattr(service, "SCRATCH_MAX", 2_000_000)
    c = client(budget_s=0.5 if "hang" in do else 30.0)
    c.idle()
    group = c.service.engine.process.pid
    assert c.ask(program(child=1, **do), function="main") == (status, {"error": code, "engine": "e", "profile": "p"})
    c.idle()
    with pytest.raises(ProcessLookupError):  # its processes, the one that it started included
        os.killpg(group, 0)
    assert [p.name for f in c.folder.iterdir() for p in f.rglob("*") if p.is_file()] == []
    assert c.ask(program(), function="main")[0] == 200


def test_program_whose_limits_cannot_be_watched_is_ended(client, monkeypatch):
    monkeypatch.setattr(engines.Engine, "bound", lambda *a: {}["/proc"])
    assert client().ask(program(hang=1), wait=5, function="main")[:1] == (422,)


def test_decompiler_that_takes_too_much_storage_costs_one_function(client):
    a = client(most=150_000_000).ask(program(grow=300_000_000), function="main")[1]
    assert (a["function"]["text"], a["functions_total"]) == ("-9", 2)


@pytest.mark.parametrize(("storage", "cpu", "found"), [("3221225472", "200000 100000", (3221225472 - 471859200, 2)), ("max", "max 100000", (3221225472 - 471859200, 2)),
                                                      ("1073741824", "50000 100000", (1073741824 - 471859200, 1)), (None, None, (3221225472 - 471859200, 2))])
def test_room_for_the_engine_follows_the_limits_of_the_container(tmp_path, storage, cpu, found):
    for name, text in (("memory.max", storage), ("cpu.max", cpu)):
        if text:
            (tmp_path / name).write_text(text + "\n")
    assert service.room(tmp_path) == found


def test_program_asked_for_waits_and_one_that_nobody_waits_for_makes_room(client, tmp_path):
    c, first = client(), program(until=str(tmp_path / "go"), rest=str(tmp_path / "never"))
    assert c.ask(first, wait=0, function="main")[0] == 202
    assert c.ask(program(n=2), wait=0) == (503, {"error": "busy", "engine": "e", "profile": "p"})
    (tmp_path / "go").touch()
    assert c.ask(first, function="main")[1]["state"] == "running"
    assert c.ask(program(n=2), function="other")[1]["function"]["text"] == F[1][3]
    (tmp_path / "never").touch()
    assert [f["verdict"] for f in c.finished(first)[1]["functions"]] == ["agrees", "differs"]  # taken up again, not told as finished


def test_function_without_a_text_holds_up_no_other_program(client, tmp_path):
    c, first = client(), program(functions=[["slow", 64, 16, None, "timeout"], F[1]], rest=str(tmp_path / "never"))
    assert c.ask(first, function="slow")[0] == 504
    assert c.ask(program(), wait=2, function="main")[0] == 200


def test_program_asked_for_again_while_it_makes_room_is_no_timeout(client, tmp_path, monkeypatch):
    c, first, come, go = client(), program(rest=str(tmp_path / "never")), threading.Semaphore(0), threading.Event()
    assert c.ask(first, function="main")[0] == 200
    begin, fate = service.Service._begin, engines.Engine.fate
    monkeypatch.setattr(service.Service, "_begin", lambda *a: come.release() or begin(*a))
    monkeypatch.setattr(engines.Engine, "fate", lambda e: go.wait(20) and fate(e))
    with ThreadPoolExecutor() as x:
        second = x.submit(c.ask, program(), function="main")
        assert come.acquire(timeout=20)
        again = x.submit(c.ask, first, function="other")
        assert come.acquire(timeout=20)
        go.set()
        assert (second.result()[0], again.result()[0]) == (200, 200)


@pytest.mark.parametrize(("limit", "most", "left"), [("KEPT_MOST", 1, 1), ("KEPT_BYTES", 2500, 1), ("KEPT_S", 0.3, 0)])
def test_results_are_kept_within_their_limits(client, monkeypatch, limit, most, left):
    """Storage counts the lists too, and an hour is over also when nobody asks for anything any more."""
    monkeypatch.setattr(service, limit, most)
    c, until = client(), time.monotonic() + 5
    for n in (1, 2):
        c.finished(program(n=n))
    c.idle()
    while len(c.service.kept) != left:
        assert time.monotonic() < until
        time.sleep(0.005)


def test_text_comes_before_its_verdict_and_says_so(client, tmp_path):
    c, body = client(), program(judge=str(tmp_path / "go"))
    while (a := c.ask(body, wait=0, function="main"))[0] == 202:
        time.sleep(0.01)
    assert (a[0], a[1]["state"], a[1]["function"]["verdict"], a[1]["function"]["why"], a[1]["function"]["text"]) == (200, "running", "not_checked", "running", F[0][3])
    (tmp_path / "go").touch()
    assert c.ask(body, function="main")[1]["function"]["verdict"] == "agrees"


@pytest.mark.parametrize(("said", "status", "code", "why"), [("timeout", 504, "timeout", "longer than"), ("too_large", 413, "too_large", "more storage"), ("damaged", 422, "damaged", "failed"),
                                                             ("/etc/passwd", 422, "damaged", "failed")])
def test_function_without_a_text_is_told_with_its_reason(client, said, status, code, why):
    c, body = client(), program(functions=[F[0], ["slow", 64, 16, None, said]])
    assert c.ask(body, function="slow") == (status, {"error": code, "engine": "e", "profile": "p"})
    [one, none] = c.finished(body)[1]["functions"]
    assert (one["why"], none["verdict"], none["why"].startswith("no text: "), why in none["why"]) == ("", "not_checked", True, True)  # the connector tells it by these words


@pytest.mark.parametrize(("gaps", "status", "code", "cut"), [([], 404, "not_found", False), (["marks", "time"], 504, "timeout", True), (["relocation", "section"], 422, "damaged", True), (["marks"], 404, "not_found", False)])
def test_function_is_denied_only_when_the_whole_program_was_looked_at(client, gaps, status, code, cut):
    c, body = client(), program(gaps=gaps)
    assert c.ask(body, function="PAYROLL") == (status, {"error": code, "engine": "e", "profile": "p"})
    a = c.ask(body, function="main")[1]
    assert (a["truncated"], a["gaps"]) == (cut, gaps[::-1])  # in the order of the list in the docs


def test_every_word_for_a_gap_stands_in_the_docs_in_its_order():
    said = re.findall(r"^\| `(\w+)` \| (yes|no) \|", (REPO / "docs/decompiler.md").read_text(), re.MULTILINE)
    assert said == [(g, "no" if g == "marks" else "yes") for g in engines.GAPS]
    assert {g for g in engines.GAPS if engines.Result(gaps=[g]).lost} == {g for g, missing in said if missing == "yes"}


@pytest.mark.parametrize(("status", "why"), [(3, "storage"), (134, "failed")])
def test_functions_behind_the_end_of_an_engine_that_died_are_not_told_as_out_of_time(client, status, why):
    c, body = client(), program(then=status)
    assert c.ask(body, function="main")[1]["function"]["verdict"] == "agrees"
    [one, none] = c.finished(body)[1]["functions"]
    assert (one["verdict"], none["verdict"], why in none["why"]) == ("agrees", "not_checked", True)


def test_two_functions_of_one_name_are_counted(client):
    assert client().ask(program(functions=[F[0], [*F[0][:1], 0x200, 8, "void main(void) {}", "agrees"]]), function="main")[1]["function"]["same_name"] == 2


def test_engine_that_died_while_nobody_asked_is_nobodys_fault(client):
    c = client()
    c.idle()
    c.service.engine.process.kill()
    c.service.engine.process.wait()
    assert c.ask(program(), function="main")[0] == 200


def test_engine_that_never_gets_ready_gives_way_to_another(client, monkeypatch):
    commands, real = [], Home.command
    monkeypatch.setattr(service, "START_S", 0.3)
    monkeypatch.setattr(Home, "command", lambda *a: commands.append(1) or ([sys.executable, "-I", "-S", "-c", "import time; time.sleep(600)"] if len(commands) == 1 else real(*a)))
    assert client().ask(program(), function="main")[0] == 200


def test_log_holds_no_name_and_no_text_of_a_program(client, capfd, monkeypatch):
    c = client()
    c.ask(program(), function="main")
    c.ask(program(), function="PAYROLL")
    c.idle()
    monkeypatch.setattr(c.service, "answer", lambda *a: {}["PAYROLL"])  # a fault of ours, whose words come from a program
    with pytest.raises(http.client.HTTPException):
        c.ask(program())
    out = capfd.readouterr()
    assert '"event": "program"' in out.err and '{"event": "failed", "kind": "KeyError"}' in out.err
    assert not [w for w in ("main", "PAYROLL", "CHECK", "Traceback", TOKEN) if w in out.err + out.out]


@pytest.mark.parametrize(("command", "kind"), [(["/no/such/program"], "FileNotFoundError"), ([sys.executable, "-I", "-S", "-c", ""], "ChildProcessError")], ids=["no process", "no engine"])
def test_kubelet_hears_that_no_engine_can_be_had_any_more(client, monkeypatch, capfd, command, kind):
    """Else the pod stands there for ever and works out no program."""
    c = client()
    c.idle()
    monkeypatch.setattr(Home, "command", lambda *a: command)
    assert c.call("GET", "/healthz") == (200, {"status": "ok"})
    c.finished(program())
    c.ask(program(n=2), wait=0)  # one that waits makes nothing ready
    c.service.worker.join(20)
    assert (c.call("GET", "/healthz"), c.call("GET", "/readyz")[0]) == ((503, {"status": "failed"}), 503)
    assert json.dumps({"event": "failed", "kind": kind}) in capfd.readouterr().err


def test_mode_and_entry_of_a_load_module_stand_in_a_directory_entry_before_it(client):
    # name 8, place 3, indicator with the halfwords of what follows; there: entry point at 15, attributes 19 with the mode in its last two bits
    seen, c = [], client()
    c.service.answer = lambda data, place, wait, assumed, begin: (seen.append((data, assumed)), (200, {}))[1]
    for q in ({}, {"entry": "1A2B"}, {"entry": "1A2B", "amode": "64"}, {"amode": "any"}):
        c.ask(b"\x20rest", **q)
    c.ask(b"IEWPLMH", entry="1A2B", amode="64")  # a program object says it itself
    assert [a for _, a in seen] == [True, True, False, False, False]
    assert (seen[0][0], seen[4][0]) == (b"\x20rest", b"IEWPLMH")
    for (data, _), entry, mode in zip(seen[1:4], (0x1A2B, 0x1A2B, 0), (0b10, 0b01, 0b11), strict=True):
        assert (data[:8], data[8:10], int.from_bytes(data[10:12], "big"), data[-5:]) == (b"ZOSPDS21", b"\0\1", len(data) - 5 - 12, b"\x20rest")
        one = data[12:-5]
        assert (len(one), int.from_bytes(one[12 + 15:12 + 18], "big"), one[12 + 19]) == (12 + 2 * (one[11] & 31), entry, mode)


# ---- profiles


RECORD = {"against": None, "built": {"s390x64.sla": "1" * 64}, "functions": 2, "gained_wrong": 0, "lost": 0, "programs": 1, "set": "2" * 64, "table": "3" * 64,
          "now": {"no difference": 2, "not checked": 0, "differs with a mark": 0, "differs without a mark": 0}}
OWN = (REPO / "src/rosetta/decompiler/ENGINE").read_text().strip()


def made(**over):
    p = {"format": 1, "version": "7", "engine": OWN, "before": None, "base": {}, "files": {"site/functions.txt": "f:pz"}, "settings": {}, "record": RECORD, **over}
    return {k: v for k, v in p.items() if v is not ...}


@pytest.mark.parametrize(("over", "said"), [
    ({"files": {"../../app/service.py": "x"}}, "files"), ({"files": {"languages/s390x64.sla": "x"}}, "files"), ({"files": {"tools/gen_core.py": "x"}}, "files"),
    ({"code": "x"}, "top"), ({"format": 2}, "format"), ({"settings": {"limits": {"program_s": 999999}}}, "program_s"), ({"settings": {"limits": {"program_s": True}}}, "program_s"),
    ({"settings": {"decompiler": {"line_width": "80; id"}}}, "line_width"), ({"settings": {"decompiler": {"none": 1}}}, "decompiler"), ({"settings": {"jvm": {}}}, "settings"),
    ({"settings": {"analysis": {"a\nlimit.program_s\t9": 1}}}, "analysis"), ({"record": {**RECORD, "note": 1}}, "record"), ({"files": {"site/functions.txt": "x" * 900_000}}, "larger")])
def test_profile_with_anything_that_it_may_not_hold_is_refused(over, said):
    with pytest.raises(profile.Refused, match=said):
        profile.read(profile.written(made(**over)))


@pytest.mark.parametrize(("over", "wanted", "said"), [
    ({}, "f" * 64, "no file"), ({"record": ...}, None, "not sealed"), ({"engine": "e" * 64}, None, "another engine"),
    ({"record": {**RECORD, "lost": 1}}, None, "regression"), ({"record": {**RECORD, "gained_wrong": 1}}, None, "regression")])
def test_bastion_and_service_refuse_what_must_not_run(tmp_path, monkeypatch, capfd, over, wanted, said):
    p = profile.read(profile.written(made(**over)))
    (tmp_path / "decompiler-profile-7.json").write_bytes(profile.written(p))
    assert profile.main([wanted or p["digest"], str(tmp_path)]) == 1
    assert said in capfd.readouterr().err
    monkeypatch.setattr(service, "ROOT", tmp_path)
    monkeypatch.setenv("DECOMPILER_PROFILE_DIGEST", wanted or p["digest"])
    (tmp_path / "ENGINE").write_text(OWN)
    assert service.main(["prepare", str(tmp_path / "decompiler-profile-7.json"), str(tmp_path)]) == 1
    assert (said if wanted is None else "not the profile") in capfd.readouterr().err


def test_service_runs_no_profile_that_no_setting_names(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(service, "ROOT", tmp_path)
    monkeypatch.delenv("DECOMPILER_PROFILE_DIGEST", raising=False)
    (tmp_path / "ENGINE").write_text(OWN)
    (tmp_path / "given.json").write_bytes(profile.written(made()))
    assert service.main(["prepare", str(tmp_path / "given.json"), str(tmp_path)]) == 1
    assert "the settings name none" in capfd.readouterr().err


def test_bastion_finds_the_profile_by_its_digest_alone(tmp_path):
    for n in ("7", "8"):
        (tmp_path / f"decompiler-profile-{n}.json").write_bytes(profile.written(made(version=n)))
    changed = tmp_path / "decompiler-profile-9.json"
    changed.write_text(profile.written(made(version="9")).decode().replace("f:pz", "f:pp"))
    run = subprocess.run([sys.executable, "-I", "-B", REPO / "src/rosetta/decompiler/profile.py", profile.digest(made(version="8")), tmp_path], capture_output=True, text=True, check=False)
    assert (run.returncode, run.stdout.strip(), run.stderr) == (0, str(tmp_path / "decompiler-profile-8.json"), "")


@pytest.mark.parametrize("missing", ["folder", "file"])
def test_what_the_bastion_cannot_read_is_not_told_as_absent(tmp_path, capfd, missing):
    if missing == "file":
        (tmp_path / "decompiler-profile-7.json").mkdir()  # as unreadable as one without permission, also for root
    assert profile.main(["f" * 64, str(tmp_path / "none" if missing == "folder" else tmp_path)]) == 1
    assert "cannot be read" in capfd.readouterr().err


@pytest.fixture(scope="module")
def build():
    spec = importlib.util.spec_from_file_location("decompiler_build", REPO / "images/decompiler/build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_recorded_engine_is_the_one_of_these_sources(build):
    """Else a profile sealed for one engine would run on another: python3 images/decompiler/build.py engine"""
    assert build.engine(REPO / "images/decompiler", REPO / "src/rosetta/decompiler") == OWN


def test_notice_of_the_image_names_the_versions_that_it_is_built_from():
    """Another version can bring other parts, under other licences: read its lists, and write down where its source is."""
    notice = (REPO / "images/decompiler/NOTICE").read_text()
    pins = [line.split() for line in (REPO / "images/decompiler/pins.txt").read_text().splitlines() if line[:1] != "#"]
    assert [name for name, version, *_ in pins if version not in notice] == []


def test_archive_that_came_cut_does_not_stand_in_the_way_of_the_next_try(build, tmp_path):
    (tmp_path / "to").mkdir()
    (tmp_path / "jdk.tar.gz").write_bytes(b"whole")
    (tmp_path / "pins.txt").write_text(f"jdk 1 {build.sha(tmp_path / 'jdk.tar.gz')} {(tmp_path / 'jdk.tar.gz').as_uri()}\n")
    (tmp_path / "jdk.tar.gz").write_bytes(b"who")
    with pytest.raises(SystemExit, match="is not the archive"):
        build.archives(tmp_path / "to", tmp_path, fetch=True)
    (tmp_path / "jdk.tar.gz").write_bytes(b"whole")
    assert build.archives(tmp_path / "to", tmp_path, fetch=True)["jdk"].read_bytes() == b"whole"


def test_generators_write_what_stands_beside_them_and_a_profile_has_the_last_word(tmp_path):
    class Laid(engines.Home):
        def java(self, *arguments, scratch):
            return [sys.executable, "-I", "-S", "-c", ""]  # without the compiler of the instructions

    addon = REPO / "images/decompiler/addon"
    (tmp_path / "addon").mkdir()
    (tmp_path / "addon/source").symlink_to(addon)
    texts = {str(f.relative_to(addon / "data")): f.read_text() for f in (addon / "data").rglob("*") if f.is_file()}
    mine = {n: "mine" for n, t in texts.items() if "GENERATED by" in t[:200]}
    for name, files in (("a", {}), ("b", mine)):
        assert Laid(tmp_path, tmp_path / name, tmp_path).lay(files) == ""
        assert {n: (tmp_path / name / "data" / n).read_text() for n in texts} == texts | files
    assert len(mine) > 9


def test_each_file_of_the_add_ons_author_that_we_changed_says_so():
    addon = REPO / "images/decompiler/addon"
    named = [line.split()[0] for line in (addon / "CHANGES").read_text().split("one of its first lines:")[1].split("stand here unchanged")[0].splitlines() if line.startswith("    ")]
    marked = sorted(str(f.relative_to(addon)) for d in ("data", "loaders", "tools") for f in (addon / d).rglob("*") if f.is_file() and "Changed by the Rosetta project" in f.read_text()[:300])
    assert sorted(named) == marked != []


# ---- the workbench


@pytest.fixture
def bench(tmp_path, monkeypatch):
    """An image in a folder: the engine judges a function by the word that the profile's own text holds for it."""
    root = tmp_path / "root"
    for n, t in {"addon/source/data/site/functions.txt": "# none\n", "addon/source/data/languages/core.sinc": "one\n", "own/a.bin": "a"}.items():
        (root / n).parent.mkdir(parents=True, exist_ok=True)
        (root / n).write_text(t)
    (root / "ENGINE").write_text(OWN)

    def lay(home, files):
        to = home.module / "data/languages"
        to.mkdir(parents=True)
        (to / "s390x64.sla").write_text(json.dumps(files))
        (home.module / "words").write_text(files.get("site/functions.txt", (root / "addon/source/data/site/functions.txt").read_text()))
        return "line 1: no viable alternative" if "bad" in files.get("languages/core.sinc", "") else ""

    def judged(home, data):
        words = dict(x.split(":") for x in (home.module / "words").read_text().split() if ":" in x)
        r = engines.Result(functions=[(n, i, [(i, 1)]) for i, n in enumerate(("f", "g"))], early="died" in words, gaps=["time"] if "late" in words else [])
        for i, (n, _, _) in enumerate(r.functions):
            state, _, mark = words.get(n, "agrees").partition("+")
            r.texts[i], r.verdicts[i] = "/* CHECK: x */" if mark else "x", {"state": state, "why": "", "line": -1}
        return r

    monkeypatch.setattr(workbench, "ROOT", root)
    monkeypatch.setattr(workbench, "BASE", root / "addon/source/data")
    monkeypatch.setattr(engines.Home, "lay", lay)
    monkeypatch.setattr(workbench, "judged", judged)
    (root / "profile").mkdir()
    return tmp_path


@pytest.mark.parametrize(("before", "after", "code"), [
    ("", "f:partly", 1), ("", "f:not_checked", 1), ("", "f:differs+mark", 1), ("f:differs+mark", "f:differs", 1), ("f:not_checked", "f:differs", 1),
    ("f:differs", "f:differs g:agrees", 0), ("f:not_checked", "f:differs+mark", 0), ("f:partly", "f:agrees", 0)])
def test_seal_is_given_only_when_nothing_right_is_lost_and_nothing_wrong_is_new(bench, monkeypatch, capsys, before, after, code):
    (bench / "w").mkdir()
    monkeypatch.setattr(workbench, "table", lambda p, built, folder: workbench.rows(workbench.lay(p, built), p, workbench.programs(folder))[0])
    base = profile.read(profile.written(made(version="image", files={"site/functions.txt": before})))
    monkeypatch.setattr(workbench, "before", lambda folder: base)
    workbench.fill(bench / "w", {"site/functions.txt": after}, {})
    assert workbench.main(["seal", str(bench / "w"), "8"]) == code
    sealed = list((bench / "w").glob("decompiler-profile-8.json"))
    assert (len(sealed), "NOT SEALED" in capsys.readouterr().out) == (1 - code, bool(code))
    for f in sealed:
        profile.usable(profile.read(f.read_bytes()), OWN, None)


def test_function_that_is_no_longer_found_is_told_also_when_it_was_not_right(capsys):
    assert workbench.screen([("p", "10", "f", "differs", 0)], []) == (0, 0)
    assert "no longer found: 1" in capsys.readouterr().out


@pytest.mark.parametrize("fate", ["died", "late"])
def test_regression_that_did_not_see_a_whole_program_is_none_and_is_not_kept(bench, capsys, fate):
    w = bench / "w"
    assert [workbench.main(["first"]), workbench.main(["new", str(w)])] == [0, 0]
    (w / "data/site/functions.txt").write_text(f"{fate}:x")
    assert workbench.main(["regress", str(w)]) == 2
    assert ("not worked out whole: a.bin" in capsys.readouterr().err, list((w / "tables").iterdir())) == (True, [])
    assert workbench.main(["check", str(w), str(bench / "root/own/a.bin")]) == 0
    assert "functions can be missing" in capsys.readouterr().out


def test_image_gets_no_profile_from_an_engine_that_died(bench, capsys):
    (bench / "root/addon/source/data/site/functions.txt").write_text("died:x")
    assert workbench.main(["first"]) == 2
    assert ("not worked out whole" in capsys.readouterr().err, (bench / "root/profile/profile.json").exists()) == (True, False)


def test_workbench_from_a_new_folder_to_a_sealed_profile_and_back(bench, capsys):
    w = str(bench / "w")
    assert workbench.main(["first"]) == 0
    assert workbench.main(["new", w]) == 0
    assert workbench.main(["build", w]) == 0
    assert workbench.main(["seal", w, "8"]) == 2  # nothing differs
    text = bench / "w/data/site/functions.txt"
    text.write_text("# none\nmine\n")
    assert [workbench.main([c, w]) for c in ("build", "regress", "compare")] == [0, 0, 0]
    assert workbench.main(["seal", w, "8"]) == 0
    p = profile.read((bench / "w/decompiler-profile-8.json").read_bytes())
    own = profile.read((bench / "root/profile/profile.json").read_bytes())
    assert (p["files"], p["before"], p["record"]["against"]) == ({"site/functions.txt": "# none\nmine\n"}, own["digest"], own["digest"])
    assert workbench.main(["undo", w]) == 0
    assert text.read_text() == "# none\n"
    (bench / "w/data/languages/core.sinc").write_text("bad")
    capsys.readouterr()
    assert workbench.main(["build", w]) == 2
    assert "no viable alternative" in capsys.readouterr().err


def test_profile_for_an_older_engine_starts_a_new_one_without_undoing_the_add_on(bench, capsys):
    assert workbench.main(["first"]) == 0
    old = made(engine="e" * 64, files={"site/functions.txt": "mine", "languages/core.sinc": "two", "names/list": "n"}, base={"site/functions.txt": "0" * 64, "languages/core.sinc": "0" * 64})
    (bench / "old.json").write_bytes(profile.written(old))
    assert workbench.main(["new", str(bench / "w"), str(bench / "old.json")]) == 0
    data = bench / "w/data"
    assert [(data / n).read_text() for n in ("site/functions.txt", "languages/core.sinc", "names/list")] == ["mine", "one\n", "n"]
    assert ((bench / "w/old/languages-core.sinc").read_text(), "not taken over: languages/core.sinc" in capsys.readouterr().out) == ("two", True)
    assert workbench.before(bench / "w")["engine"] == OWN
