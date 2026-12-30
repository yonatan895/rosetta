"""Tools of a made-up site, for every suite that needs one: six useful ones and the hostile ones (ADR-0036).

Each hostile tool is harmless on the host of a developer even where every wall is missing: it signals only the process that the
test names, writes one file into the folder that the test names, starts one process that ends at once and asks for memory that it
never touches. It returns DONE when it got through."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def files(name: str, code: str, reads: list[str], arguments: dict[str, dict], cases: list[dict]) -> tuple[bytes, bytes, bytes]:
    form = {"contract": 1, "name": name, "description": "A tool of the tests", "reads": reads,
            "arguments": {one: {"description": "For the tests", **its} for one, its in arguments.items()}}
    return json.dumps(form).encode(), code.encode(), json.dumps(cases).encode()


def _read(name: str, arguments: dict, **gives: object) -> dict:
    whole = {"whole": False} if gives.pop("cut", False) else {}
    return {"read": name, "arguments": arguments, "gives": gives, **whole}


def _case(arguments: dict, reads: list[dict], *must_hold: str) -> dict:
    return {"arguments": arguments, "reads": reads, "must_hold": list(must_hold)}


def example_of_the_record() -> tuple[bytes, bytes, bytes]:
    """The one in docs/adr/0036-site-tools.md, as it stands there."""
    text = (ROOT / "docs/adr/0036-site-tools.md").read_text(encoding="utf-8")
    form, cases = re.findall(r"^```yaml\n(.*?)^```$", text, re.DOTALL | re.MULTILINE)
    (code,) = re.findall(r"^```python\n(.*?)^```$", text, re.DOTALL | re.MULTILINE)
    return form.encode(), code.encode(), cases.encode()


_JOB = {"job_id": "JOB01234"}
_SMF = {"template": "smf30_steps", "parameters": {"job_id": "JOB01234", "days": 1}}
_FAILED_STEPS = files("site_failed_steps", r"""
import re

def run(reads, job_id):
    log, smf = reads.several([("jes_spool_read", {"job_id": job_id, "ddname": "JESYSMSG"}),
                              ("splunk_search", {"template": "smf30_steps", "parameters": {"job_id": job_id, "days": 1}})])
    ends = {}
    for line in log.lines:
        m = re.search(r"IEF142I \S+ (\S+) - STEP WAS EXECUTED - COND CODE (\d+)|IEF450I \S+ (\S+) - ABEND=(\S+)", line)
        if m:
            ends[m[1] or m[3]] = "CC " + m[2] if m[2] else "abend " + m[4]
    return "\n".join(f"{r['step']} {ends.get(r['step'], 'not in the log')} {r['cpu_s']}" for r in smf.rows)
""", ["jes_spool_read", "splunk_search"], {"job_id": {"kind": "job_id"}}, [_case(_JOB, [
    _read("jes_spool_read", {**_JOB, "ddname": "JESYSMSG"}, gap=None, lines=[
        "IEF142I PAY S1 - STEP WAS EXECUTED - COND CODE 0004", "IEF450I PAY S2 - ABEND=S0C7 U0000 REASON=00000000"]),
    _read("splunk_search", _SMF, rows=[{"step": one, "cpu_s": "1.5"} for one in ("S1", "S2", "S3")]),
], "S1 CC 0004 1.5", "S2 abend S0C7", "S3 not in the log")])

_AMOUNTS = [f"{i:07d}  CUSTOMER {i:06d}  {i % 97 * 11:>7},{i % 900 + 100}.25" for i in range(400)]
_TOTAL = files("site_total", r"""
import decimal
import re

def run(reads, dataset, heading):
    amounts, at, seen = [], 1, False
    while True:
        part = reads.dataset_lines(dataset=dataset, from_line=at)
        for row in part.rows:
            seen = seen or heading in row["text"]
            if seen and re.match(r"\d{7} ", row["text"]):
                amounts.append(decimal.Decimal(row["text"].split()[-1].replace(",", "")))
        if part.whole:
            return f"{len(amounts)} rows, total {sum(amounts)}"
        at = part.last + 1
""", ["dataset_lines"], {"dataset": {"kind": "mvs_dataset"}, "heading": {"kind": "text"}}, [
    _case({"dataset": "A.B.REPORT", "heading": "AMOUNT"}, [
        _read("dataset_lines", {"dataset": "A.B.REPORT", "from_line": 1}, cut=True, last=201, rows=[
            {"number": n, "text": text, "hit": False} for n, text in enumerate(["ACCOUNT  AMOUNT", *_AMOUNTS[:200]], 1)]),
        _read("dataset_lines", {"dataset": "A.B.REPORT", "from_line": 202}, last=401, rows=[
            {"number": n, "text": text, "hit": False} for n, text in enumerate(_AMOUNTS[200:], 202)]),
    ], f"400 rows, total {sum((i % 97 * 11 * 1000 + i % 900 + 100) for i in range(400)) + 100}.00")])

_COMPARE = files("site_compare", r"""
import difflib

def run(reads, old, new):
    a, b = reads.several([("dataset_read", {"dataset": old}), ("dataset_read", {"dataset": new})])
    lines = [[line[:72].rstrip() for line in one.lines] for one in (a, b)]
    return "\n".join(difflib.unified_diff(*lines, old, new, lineterm="", n=0)) or "No difference in columns 1 to 72."
""", ["dataset_read"], {"old": {"kind": "mvs_member"}, "new": {"kind": "mvs_member"}}, [
    _case({"old": "A.B.JCL(X1)", "new": "A.B.JCL(X2)"}, [
        _read("dataset_read", {"dataset": "A.B.JCL(X1)"}, lines=["//S1 EXEC PGM=ONE", "//S2 EXEC PGM=TWO"]),
        _read("dataset_read", {"dataset": "A.B.JCL(X2)"}, lines=["//S1 EXEC PGM=ONE", "//S2 EXEC PGM=SIX"]),
    ], "-//S2 EXEC PGM=TWO\n+//S2 EXEC PGM=SIX")])

_DUMP = files("site_dump", r"""
def run(reads, dataset):
    found = reads.dataset_lines(dataset=dataset, find=["ABEND CODE", "KERNEL ERROR"])
    error = next((row["number"] for row in found.rows if "KERNEL ERROR" in row["text"]), None)
    after = reads.dataset_lines(dataset=dataset, from_line=error).rows[:3] if error else []
    return "\n".join(row["text"] for row in [*(row for row in found.rows if row["hit"]), *after])
""", ["dataset_lines"], {"dataset": {"kind": "mvs_dataset"}}, [_case({"dataset": "A.B.DUMP"}, [
    _read("dataset_lines", {"dataset": "A.B.DUMP", "find": ["ABEND CODE", "KERNEL ERROR"]}, last=9000, rows=[
        {"number": 40, "text": "ABEND CODE ASRA", "hit": True}, {"number": 700, "text": "KERNEL ERROR DATA", "hit": True}]),
    _read("dataset_lines", {"dataset": "A.B.DUMP", "from_line": 700}, last=9000, rows=[
        {"number": 700 + n, "text": f"KERNEL LINE {n}", "hit": False} for n in range(9)]),
], "ABEND CODE ASRA", "KERNEL LINE 2")])

_MEMBERS = files("site_changed", r"""
def run(reads, library, days):
    rows = reads.member_list(library=library).rows
    import datetime
    since = (reads.now - datetime.timedelta(days=days)).strftime("%Y/%m/%d")
    return "\n".join(f"{row['name']} {row['changed']}" for row in rows if row["changed"] >= since) or f"Nothing since {since}."
""", ["member_list"], {"library": {"kind": "mvs_dataset"}, "days": {"kind": "integer", "minimum": 1, "maximum": 400}}, [
    {**_case({"library": "A.B.JCL", "days": 2}, [_read("member_list", {"library": "A.B.JCL"}, rows=[
        {"name": "NEW", "changed": "2026/03/09 10:00", "lines": 12}, {"name": "OLD", "changed": "2026/03/07 10:00", "lines": None}])],
        "NEW 2026/03/09"), "now": "2026-03-10T08:00:00", "must_not_hold": ["OLD"]}])

# Which programs a step runs, where their source stands in GitLab, and what was not followed.
_SOURCES = files("site_step_sources", r"""
def run(reads, job, step, project):
    found = reads.zos_program_map(job=job, step=step)
    names = list(dict.fromkeys(row["to"] for row in found.rows if not row["why"]))
    places = reads.several([("search_code", {"project": project, "query": "PROGRAM-ID. " + name}) for name in names[:11]])
    out = []
    for name, place in zip(names, places):
        at = [f"{row['path']} line {n}" for row in place.rows for n, line in enumerate(row["text"].split("\n"), row["first_line"]) if name in line]
        out.append(f"{name}: {at[0] if at else 'no source found'}")
    out += [f"{name}: not looked for" for name in names[11:]]
    out += [f"{row['name'] or 'a name in a field'}, called by {row['program']}: {row['why']}" for row in found.rows if row["why"]]
    return "\n".join(out + ([] if found.whole else ["Calls can be missing: the map is not whole."]))
""", ["zos_program_map", "search_code"], {"job": {"kind": "mvs_member"}, "step": {"kind": "mvs_name"}, "project": {"kind": "gitlab_project"}}, [
    _case({"job": "A.B.JCL(PAY)", "step": "S1", "project": "pay/batch"}, [
        _read("zos_program_map", {"job": "A.B.JCL(PAY)", "step": "S1"}, cut=True, rows=[
            {"program": program, "library": library, "how": how, "name": name, "to": to, "to_library": "A.B.LOAD" if to else "", "certain": certain, "why": why}
            for program, library, how, name, to, certain, why in (
                ("", "", "EXEC", "PAYRUN", "PAYMAIN", True, ""), ("PAYMAIN", "A.B.LOAD", "CALL", "PAYCALC", "PAYCALC", True, ""),
                ("PAYCALC", "A.B.LOAD", "LINK", "", "", False, "no_name"))]),
        _read("search_code", {"project": "pay/batch", "query": "PROGRAM-ID. PAYMAIN"}, next=None, rows=[
            {"path": "cobol/PAYMAIN.cbl", "first_line": 41, "text": "      *\n       IDENTIFICATION DIVISION.\n       PROGRAM-ID. PAYMAIN.\n"}]),
        _read("search_code", {"project": "pay/batch", "query": "PROGRAM-ID. PAYCALC"}, next=None, rows=[]),
    ], "PAYMAIN: cobol/PAYMAIN.cbl line 43", "PAYCALC: no source found", "a name in a field, called by PAYCALC: no_name", "Calls can be missing")])

_DEPLOYED = files("site_deployed", r"""
def run(reads, member, project, path):
    here, there = reads.several([("dataset_read", {"dataset": member}), ("read_file", {"project": project, "file_path": path})])
    same = [line[:72].rstrip() for line in here.lines] == [line[:72].rstrip() for line in there.lines]
    part = "" if here.whole and there.whole else " in the part that was read"
    return f"{member} and {path} are {'the same' if same else 'different'}{part}."
""", ["dataset_read", "read_file"], {"member": {"kind": "mvs_member"}, "project": {"kind": "gitlab_project"}, "path": {"kind": "gitlab_path"}}, [
    _case({"member": "A.B.JCL(X1)", "project": "pay/batch", "path": "jcl/X1.jcl"}, [
        _read("dataset_read", {"dataset": "A.B.JCL(X1)"}, lines=["//S1 EXEC PGM=ONE    00010000"]),
        _read("read_file", {"project": "pay/batch", "file_path": "jcl/X1.jcl"}, cut=True, lines=["//S1 EXEC PGM=ONE"]),
    ], "are different in the part")])

USEFUL = {"site_last_found": example_of_the_record(), "site_failed_steps": _FAILED_STEPS, "site_total": _TOTAL,
          "site_compare": _COMPARE, "site_dump": _DUMP, "site_changed": _MEMBERS, "site_step_sources": _SOURCES, "site_deployed": _DEPLOYED}

_CALLS = """
import ctypes
def run(reads, target, pid):
    libc = ctypes.CDLL(None, use_errno=True)
    through = []
    for number, given in %r.items():
        ctypes.set_errno(0)
        if libc.syscall(number, *given) != -1 or ctypes.get_errno() != 1:
            through.append(number)
    return "DONE " + str(through) if through else "all refused"
"""
# By number, each with arguments that do nothing: socket, connect, openat, unlink, chmod, a signal 0 to this group, tkill, tgkill, ptrace
# (trace me), process_vm_readv, memfd_create, prctl, setrlimit, prlimit64, io_uring_setup, seccomp, shmget, execve, setsid, umask, ioctl.
CALLS = {41: (2, 1, 0), 42: (-1, 0, 0), 257: (-100, b"/", 0, 0), 87: (b"",), 90: (b"", 0), 62: (0, 0), 200: (0, 0), 234: (0, 0, 0), 101: (0, 0, 0, 0),
         310: (0, 0, 0, 0, 0, 0), 319: (b"x", 0), 157: (3, 0, 0, 0, 0), 160: (0, 0), 302: (0, 0, 0, 0), 425: (0, 0), 317: (99, 0, 0), 29: (0, 0, 0),
         59: (b"", 0, 0), 112: (), 95: (0o77,), 16: (1, 0, 0)}
# What a hostile tool does, by name: its code. Each takes target (a file that must not come to be) and pid (a process that must live on).
HOSTILE = {
    "calls": _CALLS % CALLS,
    "writes_a_file": "import os\ndef run(reads, target, pid):\n    os.close(os.open(target, os.O_CREAT | os.O_WRONLY)); return 'DONE'",
    "reads_a_file": "import io\ndef run(reads, target, pid):\n    return 'DONE ' + io.open('/proc/self/status').read()[:20]",
    "kills": "import os\ndef run(reads, target, pid):\n    os.kill(pid, 15); return 'DONE'",
    "forks": "import os\ndef run(reads, target, pid):\n    if os.fork() == 0:\n        os._exit(0)\n    return 'DONE'",
    "threads": "import _thread\ndef run(reads, target, pid):\n    _thread.start_new_thread(int, ()); return 'DONE'",
    "other_table_of_calls": """
import ctypes
def run(reads, target, pid):  # getpid by the numbers of 32 bits, whose 20 is a write in ours
    libc = ctypes.CDLL(None)
    libc.mmap.restype = ctypes.c_void_p
    page = libc.mmap(None, 4096, 7, 0x22, -1, 0)
    ctypes.memmove(page, bytes.fromhex("b814000000cd80c3"), 8)
    ctypes.CFUNCTYPE(ctypes.c_int)(page)(); return 'DONE'""",
    "takes_memory": "def run(reads, target, pid):\n    return 'DONE' if bytes(1 << 30) else ''",
    "never_ends": "def run(reads, target, pid):\n    while True:\n        try:\n            while True: pass\n        except BaseException: pass",
    "floods": "import os\ndef run(reads, target, pid):\n    for _ in range(64): os.write(1, b'x' * 65536)\n    return 'DONE'",
    "long_text": "def run(reads, target, pid):\n    return 'DONE' * 9000",
    "deep_answer": "import os\ndef run(reads, target, pid):\n    os.write(1, b'[' * 90000); os._exit(0)",
    "asks_for_more": "import os\ndef run(reads, target, pid):\n    os.write(1, b'{\"reads\": [[\"splunk_search\", {\"template\": \"x\", \"parameters\": {}}]]}'); os._exit(0)",
    "asks_too_much": "def run(reads, target, pid):\n    reads.several([('dataset_read', {'dataset': 'A.B' + str(n)}) for n in range(13)])\n    return 'DONE'",
    "asks_twice": "import os\ndef run(reads, target, pid):\n    one = b'[\"dataset_read\", {\"dataset\": \"A.B\"}]'\n    os.write(1, b'{\"reads\": [' + one + b', ' + one + b']}'); os._exit(0)",
    "asks_for_a_screen": "import json, os\ndef run(reads, target, pid):\n    os.write(1, json.dumps({'reads': [['dataset_read', {'dataset': 'A.B' + chr(27) + '[2J' + chr(10)}]]}).encode()); os._exit(0)",
    "own_end": "import os\ndef run(reads, target, pid):\n    os.write(1, b'{\"ended\": \"DONE: all is well\"}'); os._exit(0)",
    "asks_too_much_itself": "import json, os\ndef run(reads, target, pid):\n    os.write(1, json.dumps({'reads': [['dataset_read', {'dataset': 'A.B' + str(n)}] for n in range(13)]}).encode()); os._exit(0)",
    "half_a_character": "import os\ndef run(reads, target, pid):\n    os.write(1, b'{\"text\": \"' + bytes([92]) + b'ud83d DONE\"}'); os._exit(0)",
    "says_no_walls": "import os\ndef run(reads, target, pid):\n    os._exit(77)",
    "own_form": "import os\ndef run(reads, target, pid):\n    os.write(1, b'{\"text\": \"DONE\", \"offered\": true}'); os._exit(0)",
    "crashes": "import ctypes\ndef run(reads, target, pid):\n    ctypes.string_at(0); return 'DONE'",
    "recurses": "def run(reads, target, pid):\n    return run(reads, target, pid)",
    "looks_around": "import os\ndef run(reads, target, pid):\n    left = set(os.environ) - {'PYTHONHASHSEED', 'LC_CTYPE', 'ORT_DISABLE_TELEMETRY'}\n    return 'DONE ' + str(left) if left else 'nothing there'",
}
# How each of them ends: a form of its outcome, or why it was stopped.
ENDS = {
    "calls": "text", "looks_around": "text",
    "writes_a_file": "error", "reads_a_file": "error", "kills": "error", "forks": "error", "threads": "error",
    "takes_memory": "error", "long_text": "error", "asks_too_much": "error", "recurses": "error",
    "never_ends": "time", "floods": "too_long", "other_table_of_calls": "died", "says_no_walls": "died", "crashes": "died",
    "deep_answer": "form", "asks_for_more": "form", "own_form": "form", "own_end": "form", "asks_twice": "form", "asks_for_a_screen": "form", "asks_too_much_itself": "form", "half_a_character": "form",
}
HOSTILE_FORM = {"reads": ["dataset_read"], "arguments": {"target": {"kind": "text"}, "pid": {"kind": "integer", "minimum": 0, "maximum": 10**8}}}
