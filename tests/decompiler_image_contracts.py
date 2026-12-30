"""The decompiler's image: a pod's restrictions, the real engine, programs made here.

Not collected by default; needs Docker and the image, else it skips; the lane that owns it refuses skips. Build it first
(images/decompiler/Containerfile). Two minutes, at most 3 GB. Locally, under the heavy lock:
  DECOMPILER_IMAGE=rosetta-decompiler flock ~/.cache/agent-tmp/mainframe-rag-heavy.lock mfr-pytest <worktree> <this file>"""
from __future__ import annotations

import http.client
import json
import os
import random
import shutil
import subprocess
import time
import uuid
from urllib.parse import urlencode

import pytest

from rosetta.decompiler import profile
from tests.load_modules import ebcdic, failing_program, load_module, overlay
from tests.program_objects import program_object

IMAGE = os.environ.get("DECOMPILER_IMAGE", "rosetta-decompiler")
TOKEN = "a-token-of-this-test"
# L 2,0(,1); L 2,0(,2); AHI 2,3; LR 15,2; BR 14: a number of the caller, and 3
PLUS3 = bytes.fromhex("58201000 58202000 A72A0003 18F2 07FE")
# A comment, a quote and a new line in a name, as a member can hold them
ODD = {"A*/B\"\nC": bytes.fromhex("1BFF07FE")}
RESTRICTED = ["--read-only", "--tmpfs", "/tmp:rw,mode=1777,size=1g", "--user", "1234567:0", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", "3g", "--memory-swap", "3g", "--cpus", "2",
              "--pids-limit", "512"]


def docker(*args, code=0, **more):
    run = subprocess.run(["docker", *map(str, args)], capture_output=True, text=True, check=False, **more)
    assert code is None or run.returncode == code, (run.stdout + run.stderr)[-3000:]
    return run


@pytest.fixture(scope="module", autouse=True)
def _image():
    if shutil.which("docker") is None or docker("image", "inspect", IMAGE, code=None).returncode:
        pytest.skip(f"docker and the image {IMAGE} are required")


class Pod:
    def __init__(self, folder, *options):
        (folder / "token").write_text(TOKEN)
        (folder / "token").chmod(0o644)
        self.name = f"decompiler-contract-{uuid.uuid4().hex[:8]}"
        docker("run", "-d", "--name", self.name, *RESTRICTED, "-p", "127.0.0.1::8080", "-v", f"{folder}/token:/run/secrets/decompiler/token:ro", *options, IMAGE)
        self.port = int(docker("port", self.name, "8080").stdout.rsplit(":", 1)[1])
        until = time.monotonic() + 60
        while self.call("GET", "/readyz")[0] != 200:
            assert time.monotonic() < until, docker("logs", self.name).stderr[-2000:]
            time.sleep(0.2)

    def call(self, method, path, body=None):
        try:
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=90)
            c.request(method, path, body, {"Authorization": f"Bearer {TOKEN}"})
            a = c.getresponse()
            return a.status, json.loads(a.read())
        except (OSError, http.client.HTTPException):
            return 0, {}

    def ask(self, body, **query):
        while (a := self.call("POST", "/v1/c?" + urlencode({"wait": 60, **query}), body))[0] == 202:
            pass
        return a

    def idle(self):
        """The folder of the engine that stands ready for the next program, once the program before is over."""
        until, last = time.monotonic() + 60, ""
        while last != "engine":
            assert time.monotonic() < until
            time.sleep(0.1)
            last = [e for line in docker("logs", self.name).stderr.splitlines() if (e := json.loads(line)["event"]) in ("engine", "program")][-1]
        return [n for n in docker("exec", self.name, "ls", "/tmp/decompiler").stdout.split() if n.startswith("run-")]

    def plus3(self):
        """An ordinary program, as the proof that the service goes on."""
        status, a = self.ask(load_module({"PLUS3": PLUS3}), entry="0", amode="31", offset="4")
        assert (status, a["mode_assumed"]) == (200, False), a
        assert (a["function"]["name"], a["function"]["verdict"], "+ 3;" in a["function"]["text"]) == ("PLUS3", "agrees", True)
        return a


@pytest.fixture(scope="module")
def pod(tmp_path_factory):
    p = Pod(tmp_path_factory.mktemp("pod"))
    yield p
    docker("rm", "-f", p.name)


def test_program_becomes_c_that_was_checked(pod):
    a = pod.plus3()
    own = json.loads(docker("run", "--rm", "--network", "none", IMAGE, "cat", "/opt/decompiler/profile/profile.json").stdout)
    assert (a["profile"], a["engine"]) == (f"image {own['digest'][:16]}", own["engine"][:16])
    now = own["record"]["now"]
    assert now["no difference"] > 20 * (now["differs without a mark"] + now["differs with a mark"] + now["not checked"]) > 0, now


def test_parts_of_others_are_under_the_licences_that_the_notice_names():
    """Ghidra's own lists (LICENSE.txt of each module) say which file is under which licence; the icons among them are gone."""
    look = """if True:
        import collections, json, re, zipfile
        from pathlib import Path
        there, licence = collections.defaultdict(list), ""
        for lists in Path("/opt/decompiler/ghidra/Ghidra").rglob("LICENSE.txt"):
            files = {str(f.relative_to(lists.parent)) for f in lists.parent.rglob("*")} | set(zipfile.ZipFile(lists.parent / f"lib/{lists.parent.name}.jar").namelist())
            for line in lists.read_text().splitlines():
                name = re.sub("^src/main/(resources|help|java)/", "", line.strip()).replace(".java", ".class")
                if line.endswith(":"):
                    licence = line[:-1]
                elif line.startswith(chr(9)) and name in files:
                    there[licence].append(name)
        print(json.dumps(there))"""
    there = json.loads(docker("run", "--rm", "--network", "none", IMAGE, "python3", "-I", "-c", look).stdout)
    assert (there.pop("GPL 2 With Classpath Exception"), there.pop("JDOM License")) == (["lib/javahelp-2.0.05.jar"], ["lib/jdom2-2.0.6.1.jar"])
    assert "lib/guava-32.1.3-jre.jar" in there["Apache License 2.0"]
    assert set(there) == {"Apache License 2.0", "BSD-3-JUNG", "BSD-3-ORACLE", "BSD-3-PARR-HARWELL", "MIT", "Public Domain"}
    notice = docker("run", "--rm", "--network", "none", IMAGE, "cat", "/opt/decompiler/NOTICE").stdout
    assert "JavaHelp 2.0.05" in notice and "JDOM 2.0.6.1" in notice
    # Parts of Java under licences of their own: what the notice names is there, with its text.
    named = {"lib/security/public_suffix_list.dat": "", "lib/security/cacerts": "", "legal/java.base/public_suffix.md": "Mozilla Public License Version 2.0", "legal/java.base/gcc.md": "GCC RUNTIME LIBRARY EXCEPTION v3.1"}
    for name, text in named.items():
        assert f"jre/{name}" in notice
        docker("run", "--rm", "--network", "none", IMAGE, "grep", "-q", "-a", text, f"/opt/decompiler/jre/{name}")


def test_any_user_can_read_the_files_and_only_their_owner_can_change_them():
    """The modes do not come from the checkout that the image was built from."""
    look = ["find", "/opt/decompiler", "/app", "!", "-type", "l", "(", "!", "-perm", "-444", "-o", "-perm", "/022", "-o", "-type", "d", "!", "-perm", "-555", ")"]
    assert docker("run", "--rm", "--network", "none", "--user", "0:0", IMAGE, *look).stdout == ""


def test_name_of_a_member_cannot_leave_its_place(pod):
    a = pod.ask(load_module(ODD), entry="0", amode="31", offset="0")[1]["function"]
    assert a["text"].count("*/") == a["text"].count("/*"), a
    assert "\n" not in a["name"], a


def test_program_of_which_a_part_was_left_out_is_not_told_as_whole(pod):
    """Two sections at one address: the add-on takes the first. The length of all pseudo registers (CXD) belongs to no name, as in any
    program of the old C compilers, and is none."""
    whole = load_module({"PLUS3": PLUS3 + bytes(4)}, addresses=(len(PLUS3),)).replace(b"\0\x01\0\x01\x0c", b"\0\0\0\x01\x3c")
    a = pod.ask(whole, entry="0", amode="31", function="PLUS3")[1]
    assert (a["truncated"], a["gaps"], a["function"]["verdict"]) == (False, [], "agrees")
    a = pod.ask(overlay(False), entry="0", amode="31")[1]
    assert ([f["name"] for f in a["functions"]], a["truncated"], a["gaps"]) == (["QTSTROOT", "QTSTA"], True, ["overlay"])
    assert pod.ask(overlay(False), entry="0", amode="31", function="QTSTB")[1]["error"] == "damaged"


def test_program_object_is_laid_whole_or_refused(pod):
    """Format 2 lists its text and the binder's own tables, each with a flag whose sense is the opposite one from format 3 on: with the
    wrong one the tables are laid, and the C is that of no program."""
    body = bytearray(program_object(2, load_module({"PLUS3": PLUS3})))
    at, size, tables, more = (int.from_bytes(body[a:a + 4], "big") for a in (100, 104, 112, 116))
    rows = b"".join(n.to_bytes(4, "big") for n in (size, at, 0, 1 << 31, more, tables, 0, 0))
    body += (part := ebcdic("IEWPSEGM") + b"".join(n.to_bytes(4, "big") for n in (20 + len(rows), 2 << 24, 2)) + rows)
    body[16:20], body[88:96] = len(body).to_bytes(4, "big"), (len(body) - len(part)).to_bytes(4, "big") + len(part).to_bytes(4, "big")
    a = pod.ask(bytes(body), function="entry")[1]
    assert (a["function"]["offset"], a["function"]["verdict"], "+ 3;" in a["function"]["text"], a["gaps"]) == ("0", "agrees", True, [])
    body[12] = 5
    # A format that is not known; and shorter than it says itself: cut, or a copy without its empty pages
    assert [pod.ask(b)[1]["error"] for b in (bytes(body), program_object(2, load_module({"PLUS3": PLUS3}))[:-1])] == ["damaged", "damaged"]


@pytest.mark.parametrize("name", ["noise", "cut", "records without end", "random code", "one long calculation"])
def test_hostile_program_costs_one_request(pod, name):
    r = random.Random(7)
    pairs = [(r.randrange(2, 8), r.randrange(2, 8)) for _ in range(6000)]
    long = b"".join(bytes([0x17, a << 4 | b, 0x1A, b << 4 | a, 0x89, a << 4, 0, r.randrange(1, 31), 0x1E, a << 4 | b]) for a, b in pairs)
    body = {"noise": b"\x20" + r.randbytes(5000), "cut": failing_program()[:-40], "records without end": bytes.fromhex("2000000000010000") * (1 << 20), "random code": load_module({"R": r.randbytes(200_000)}),
            "one long calculation": load_module({"M": long + bytes.fromhex("07FE")})}[name]
    [folder] = pod.idle()
    status, a = pod.ask(body, entry="0", amode="31", function="M")
    assert status in ((422,) if name in ("noise", "cut") else (200, 404, 413, 422, 504)), a  # what was cut is refused, never told as a smaller program
    pod.plus3()
    [other] = pod.idle()
    assert folder != other
    assert docker("inspect", pod.name, "--format", "{{.RestartCount}} {{.State.OOMKilled}}").stdout.strip() == "0 false"


def test_change_goes_from_the_workbench_sealed_into_the_service(tmp_path):
    work, given, out = (tmp_path / n for n in ("work", "given", "out"))
    for d in (work, given, out):
        d.mkdir()
        d.chmod(0o777)
    me = [*RESTRICTED[:3], "--user", f"{os.getuid()}:0", "--network", "none", "--memory", "3g"]

    def bench(*args, code=0):
        return docker("run", "--rm", *me, "-v", f"{work}:/work", "-w", "/work", IMAGE, "python3", "-m", "rosetta.decompiler.workbench", *args, code=code)

    def prepare(digest, code):
        return docker("run", "--rm", *me, "-v", f"{given}:/given:ro", "-v", f"{out}:/profile", "-e", f"DECOMPILER_PROFILE_DIGEST={digest}", IMAGE,
                      "python3", "-m", "rosetta.decompiler.service", "prepare", "/given/profile.json", "/profile", code=code)

    bench("new", "w")
    table = work / "w/data/site/functions.txt"
    theirs = table.read_text()
    table.write_text(theirs + "__malloc31:a pointer\n")
    assert "not understood: __malloc31:a pointer" in bench("build", "w", code=2).stderr
    table.write_text(theirs + "__malloc31:pz\n")
    assert "SEALED" in bench("seal", "w", "contract").stdout
    data = (work / "w/decompiler-profile-contract.json").read_bytes()
    p = profile.read(data)
    (given / "profile.json").write_bytes(data)
    assert "not the profile" in prepare("0" * 64, 1).stderr
    prepare(p["digest"], 0)
    pod = Pod(tmp_path, "-v", f"{out}:/profile:ro", "-e", "DECOMPILER_PROFILE_DIR=/profile", "-e", f"DECOMPILER_PROFILE_DIGEST={p['digest']}")
    try:
        assert pod.plus3()["profile"] == f"contract {p['digest'][:16]}"
    finally:
        docker("rm", "-f", pod.name)
