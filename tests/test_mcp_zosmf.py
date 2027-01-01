"""The z/OSMF connection of the z/OS bridge (rosetta.mcp.zosmf_backend): one set of cases that it and the FTP
connection both answer, each difference named, and what only it has. The server is a stand-in written from
IBM's books (tests/fake_zosmf.py); no real z/OSMF was ever asked."""

from __future__ import annotations

import ftplib
import http.client
import io
import itertools
import json
import re
import ssl
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final, Self

import pytest
from fastapi.testclient import TestClient

from rosetta.agent import zowe_mcp
from rosetta.mcp import __main__ as mcp_main
from rosetta.mcp import bridge, server
from rosetta.mcp.backend import UpstreamError, ZosBackend
from rosetta.mcp.bridge import FTPConfig, LogonBreaker
from rosetta.mcp.zosmf_backend import ZosmfService, ZosmfSession
from rosetta.site_tools import contract
from rosetta.zos_names import matches_dataset_pattern, same_batch_job
from tests.fake_zosmf import (
    CLASS_FILE,
    HEBREW,
    KEYS_DIR,
    PASSWORD,
    SECRET_FILE,
    UNIX_DIR,
    USER,
    DataSet,
    Job,
    UnixFile,
    Zosmf,
    from_ebcdic,
    unix,
    unix_follow,
    world,
)
from tests.test_mcp_ftp_bridge import FakeFTP, _FakeDataConn, certs  # noqa: F401  (fixture)

LOGON = "/zosmf/services/authenticate"
TOOLS = ("dataset_read", "member_list", "dataset_list", "dataset_lines", "job_status", "jes_spool_read", "uss_read", "uss_list")
type Answer = dict[str, Any]


def _server_side(files: dict[str, Path], name: str = "good") -> ssl.SSLContext:
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(files[f"{name}_crt"], files[f"{name}_key"])
    return tls


def _config(**given: Any) -> FTPConfig:
    return FTPConfig(**{"host": "localhost", "user": USER, "password": PASSWORD, "max_bytes": 4096, "enabled_tools": TOOLS, "program_reader": True, "java_reader": True, "program_map": True,
                        "security_product_decides": ("datasets", "jobs"), **given})


@pytest.fixture
def up(certs) -> Iterator[Callable[..., tuple[Zosmf, ZosmfService]]]:  # noqa: F811
    """Start a stand-in and a service that is set up for it."""
    started = []

    def start(style: str = "book", *, cert: str = "good", breaker: LogonBreaker | None = None, config: dict[str, Any] | None = None,
              **behaviour: Any) -> tuple[Zosmf, ZosmfService]:
        z = Zosmf(style, **behaviour)
        port = z.start(_server_side(certs, cert))
        started.append(z)
        cfg = _config(**{"backend": "zosmf", "port": port, "ca_file": str(certs["ca_crt"]), **(config or {})})
        return z, ZosmfService(cfg, breaker or LogonBreaker(backend="zosmf"))

    yield start
    for z in started:
        z.stop()


def _call(config: FTPConfig, connect: Callable[[FTPConfig], Any], name: str, breaker: LogonBreaker | None = None, **arguments: Any) -> Answer:
    """One tool call as the agent makes it."""
    reply = server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": name, "arguments": arguments, "_meta": {server.CALLER_META: "a" * 64}}}, config, connect, breaker=breaker)
    assert reply is not None
    return reply["result"]


def _ask(service: ZosmfService, name: str = "dataset_read", **arguments: Any) -> Answer:
    return _call(service.config, service.open, name, **(arguments or {"dataset": "PROD.NEXT"}))


def _words(answer: Answer) -> str:
    """The text without the frame's own mark, which is new for each call."""
    return re.sub(r"[0-9a-f]{12,}", "MARK", answer["content"][0]["text"])


# --- both connections ---------------------------------------------------------------------------


class _Ftp(FakeFTP):
    """The FTP double, filled from the same data; layouts are those the bridge's parsers are tested with."""

    def __init__(self) -> None:
        super().__init__()
        self.sets, self.jobs = world()

    def _named(self, wire: str) -> tuple[DataSet | None, str | None]:
        name, _, member = wire.strip("'").partition("(")
        return self.sets.get(name), member.rstrip(")") or None

    @staticmethod
    def _row(ds: DataSet) -> str:
        if ds.place == "migrated":
            return f"MIGRAT                                                {ds.name}"
        if ds.place == "tape":
            return f"{ds.volume} Tape                                             {ds.name}"
        if ds.place == "vsam":
            return f"{ds.volume} 3390   VSAM                                       {ds.name}"
        return f"{ds.volume} {ds.unit}   2026/12/20  1   15  {ds.recfm} {ds.lrecl} {ds.blksize}  {ds.dsorg}  {ds.name}"

    def _members(self, wire: str) -> list[str]:
        ds, pattern = self._named(wire)
        if ds is None or not ds.readable:
            raise ftplib.error_perm("550 LIST cmd failed : data set not found")
        names = sorted(m for m in ds.members if m.startswith((pattern or "").rstrip("*")))
        if not names:
            raise ftplib.error_perm("550 No members found.")
        if ds.recfm == "U":
            return [" Name      Size     TTR   Alias-of AC --------- Attributes --------- Amode Rmode",
                    *(f"{m:<8} 000008   000012 {ds.members[m].alias_of:<8} 00 FO           RN RU            31    ANY" for m in names)]
        rows = []
        for m in names:
            changed, size = ds.members[m].changed, len(ds.members[m].records)
            rows.append(f"{m:<8}  01.03 2020/01/01 {changed[0]} {changed[1]} {size:5d} {size:5d}     0 USER1" if changed else m)
        return [" Name     VV.MM   Created       Changed      Size  Init   Mod   Id", *rows]

    def _listing(self, wire: str) -> list[str]:
        if "(" in wire:
            return self._members(wire)
        name = wire.strip("'")
        fits = (lambda n: matches_dataset_pattern(name, n)) if "*" in name or "%" in name else name.__eq__
        if not (found := [ds for n, ds in sorted(self.sets.items()) if fits(n)]):
            raise ftplib.error_perm("550 No data sets found.")
        return ["Volume Unit    Referred Ext Used Recfm Lrecl BlkSz Dsorg Dsname", *map(self._row, found)]

    def _unix_list(self, asked: str) -> list[str]:
        """BOOK: "total" and a row for each entry of a directory, one row with the path for anything else. That a link has
        its target behind an arrow, and that a slash behind it is followed, is a GUESS."""
        files, path = unix(), unix_follow(asked[:-1]) if asked.endswith("/") else asked
        if path not in files or (files[path].mode.startswith("d") and not files[path].readable):
            raise ftplib.error_perm("550 LIST cmd failed")

        def row(name: str, entry: UnixFile) -> str:
            return f"{entry.mode}   1 {USER}   SYS1     {len(entry.data):>8} Nov 20 18:15 {name}" + (f" -> {entry.target}" if entry.target else "")

        if not files[path].mode.startswith("d"):
            return [row(asked, files[path])]
        return ["total 80", *(row(name.rpartition("/")[2], entry) for name, entry in files.items() if name.rpartition("/")[0] == path)]

    def _job_list(self, wanted: str) -> list[str]:
        jobs = [j for j in self.jobs if not wanted or same_batch_job(j.number, wanted)]
        if not jobs:
            raise ftplib.error_perm("550 No jobs found")
        rows = ["JOBNAME  JOBID    OWNER    STATUS CLASS",
                *(f"{j.name:<8} {j.number} {j.owner:<8} {j.status:<6} A        {j.listed}".rstrip() for j in jobs)]
        if wanted and jobs[0].files:
            rows += ["--------", "         ID  STEPNAME PROCSTEP C DDNAME   BYTE-COUNT",
                     *(f"         {f.id:03d} {step:<8} {within:<8} A {f.ddname:<8} {sum(map(len, f.records))}"
                       for f in jobs[0].files for step, _, within in [f.step.partition(" ")]),
                     f"{len(jobs[0].files)} spool files"]
        return rows

    def transfercmd(self, cmd: str, rest=None) -> _FakeDataConn:
        self.commands.append(cmd)
        verb, _, arg = cmd.partition(" ")
        strip = False
        if verb == "LIST":
            listed = self._unix_list(arg) if arg.startswith("/") else self._listing(arg)
            return _FakeDataConn("".join(line + "\r\n" for line in listed).encode())
        if arg.startswith("'"):
            ds, member = self._named(arg)
            if ds is None or not ds.readable or (member not in ds.members if member else ds.dsorg == "PO"):
                raise ftplib.error_perm("550 Data set not found")
            records, strip = ds.members[member].records if member else ds.records, ds.recfm.startswith("F")
        elif arg.startswith("/"):
            found = unix().get(unix_follow(arg))
            if found is None or not found.readable:
                raise ftplib.error_perm("550 Command RETR fails")
            records = [found.data]
        else:
            number, _, spool = arg.partition(".")
            files = [f for j in self.jobs if j.number == number and j.readable for f in j.files if f.id == int(spool)]
            if not files:
                raise ftplib.error_perm("550 spool file not found")
            records = files[0].records
        if [c for c in self.commands if c.startswith("TYPE ")][-1] == "TYPE I":
            return _FakeDataConn(b"".join(records))
        lines = [from_ebcdic(r).rstrip(" ") if strip else from_ebcdic(r) for r in records]
        return _FakeDataConn("".join(line + "\r\n" for line in lines).encode("latin-1"))

    def retrlines(self, cmd: str, callback) -> str:
        self.commands.append(cmd)
        arg = cmd.partition(" ")[2]
        for line in self._listing(arg) if arg.startswith("'") else self._job_list(arg):
            callback(line)
        return "250 List completed successfully."


GONE = "not_readable: the target was not found, or the z/OS user may not read it"
NOT_CATALOGED = ("not_cataloged: the catalog shows the z/OS user no such data set: it does not exist, or the user may "
                 "not see it")
IS_LIBRARY = "is_library: the data set is a library; name one member of it"
NOT_LISTED = "not_on_spool: JES lists no such job for the z/OS user"
OFFLINE = "not_online: z/OS data set is not confirmed on disk"
# case -> the call, and words the answer has on both connections
CASES: dict[str, tuple[dict[str, Any], tuple[str, ...]]] = {
    "names, last qualifier *": ({"pattern": "PROD.TEXT.*"}, ("PROD.TEXT.FIXED  sequential, on disk", "PROD.TEXT.VARY")),
    "names, one character %": ({"pattern": "PROD.%EXT"}, ("PROD.TEXT  sequential", "PROD.NEXT")),
    "names, everything": ({"pattern": "PROD.**"}, (
        "PROD.MIGRATED  not on disk", "PROD.TAPE  not confirmed on disk", "PROD.VSAM  not confirmed on disk")),
    "names of load libraries": ({"pattern": "PROD.LOAD.**"}, ("PROD.LOAD  library, on disk", "PROD.LOAD.OBJECTS  library, on disk")),
    "names, none fits": ({"pattern": "PROD.NOPE.*"}, (NOT_CATALOGED,)),
    "members": ({"library": "PROD.LIB"}, ("$GAMMA", "ALPHA", "2026/11/02 09:14", "BETA")),
    "members by prefix": ({"library": "PROD.LIB", "prefix": "$G"}, ("$GAMMA",)),
    "members, none fits": ({"library": "PROD.LIB", "prefix": "ZZ"}, ("No member matches.",)),
    "members of an empty library": ({"library": "PROD.EMPTY.LIB"}, ("No member matches.",)),
    "members of a load library": ({"library": "PROD.LOAD"}, ("PGM1",)),
    "members of a library not there": ({"library": "PROD.NOPE"}, (NOT_CATALOGED,)),
    "members of a library not permitted": ({"library": "PROD.SECRET"}, (GONE,)),
    "read fixed records": ({"dataset": "PROD.TEXT.FIXED"}, ("FIRST LINE\n\nTHIRD [LINE] ^ HERE\nLAST",)),
    "read variable records": ({"dataset": "PROD.TEXT.VARY"}, ("SHORT\nWITH BLANKS AT END   \n\nEND",)),
    "read a member": ({"dataset": "PROD.LIB", "member": "$GAMMA"}, ("GAMMA TEXT",)),
    "read a member not there": ({"dataset": "PROD.LIB", "member": "NOPE"}, (GONE,)),
    "read a library without a member": ({"dataset": "PROD.LIB"}, (IS_LIBRARY,)),
    "read a data set not there": ({"dataset": "PROD.NOPE"}, (NOT_CATALOGED,)),
    "read a data set not permitted": ({"dataset": "PROD.SECRET"}, (GONE,)),
    "read a migrated data set": ({"dataset": "PROD.MIGRATED"}, (OFFLINE,)),
    "read a tape data set": ({"dataset": "PROD.TAPE"}, (OFFLINE,)),
    "read a VSAM cluster": ({"dataset": "PROD.VSAM"}, (OFFLINE,)),
    "read a load module": ({"dataset": "PROD.LOAD", "member": "PGM1"}, ("not_text: ",)),
    "program, the place that failed": ({"library": "PROD.LOAD", "member": "QTSTPGM", "show": "place", "offset": "12"}, (
        "Offset 12 of the program is QTSTMAIN+12.", ">>  000C AP    D001C(4),D0020(3)")),
    "program that is none": ({"library": "PROD.LOAD", "member": "PGM1"}, ("not_a_program: ",)),
    "program not there": ({"library": "PROD.LOAD", "member": "NOPE"}, (GONE,)),
    "program of a program library": ({"library": "PROD.LOAD.OBJECTS", "member": "QTSTPGM"}, ("a program object (format 2) of 106 bytes",)),
    # Two programs, the second by its alias, and two lists in one session; the second library is searched and does not have it.
    "program, the call map": ({"library": "PROD.LOAD", "member": "QTSTPGM", "libraries": ["PROD.LOAD.OBJECTS"]}, (
        "CALL QTSTSUB, left open, at QTSTMAIN+000A ? -> 2", "2. QTSTREAL in PROD.LOAD, called by 1 ?.")),
    "Java class, the line that failed": ({"path": CLASS_FILE, "line": 212}, ("Line 212 of PayRun.java", "     8 invokeinterface java.util.Map.get(")),
    "Java class not there": ({"path": "/u/pay/None.class"}, (GONE,)),
    "Java class refused": ({"path": SECRET_FILE}, (GONE,)),
    "directory": ({"path": UNIX_DIR}, (f"Entries of directory {UNIX_DIR}, by name.", "file, 13 bytes, changed ", "pipe, changed ", "  pipe.txt\n",
                                       "  now.txt -> utf8.txt\n", "directory, changed ", "  empty\n", "  Secret.class\n")),
    "directory without entries": ({"path": f"{UNIX_DIR}/empty"}, (f"No entry of directory {UNIX_DIR}/empty is shown.",)),
    "directory by a link that z/OS alone can follow": ({"path": f"{UNIX_DIR}/here"}, ("  utf8.txt\n",)),
    "directory not there": ({"path": "/u/none"}, (GONE,)),
    "UNIX file in UTF-8": ({"path": f"{UNIX_DIR}/utf8.txt"}, ("Read as UTF-8: ", "end of the file.\n1: first\n2: sch\N{LATIN SMALL LETTER O WITH DIAERESIS}n\n")),
    "UNIX file in EBCDIC": ({"path": f"{UNIX_DIR}/host.txt", "from_line": 1}, ("Read as EBCDIC, code page IBM-1047: ", "1: export A=[1]\n2: echo ^\n")),
    "UNIX file by a link": ({"path": f"{UNIX_DIR}/now.txt"}, ("1: first\n",)),
    "UNIX file that is no text": ({"path": f"{UNIX_DIR}/binary.txt"}, ("file_not_text: ",)),
    "UNIX pipe": ({"path": f"{UNIX_DIR}/pipe.txt"}, ("not_a_file: ",)),
    "UNIX file not there": ({"path": f"{UNIX_DIR}/none.txt"}, (GONE,)),
    "UNIX file refused": ({"path": SECRET_FILE, "from_line": 1}, (GONE,)),
    "read past the byte limit": ({"dataset": "PROD.BIG"}, ("RECORD 00001", "truncated")),
    "lines that hold a text": ({"dataset": "PROD.BIG", "find": ["record 02999"]}, ("2999: RECORD 02999 SOME TEXT", "end of the data set")),
    "lines from a line on": ({"dataset": "PROD.BIG", "from_line": 2990}, ("RECORD 03000", "end of the data set")),
    "job by number": ({"job_id": "JOB00123"}, ("PAYROLL JOB00123 OUTPUT RC=0000",)),
    "job by its other number form": ({"job_id": "J0000123"}, ("PAYROLL JOB00123",)),
    "job that abended": ({"job_id": "JOB00124"}, ("ABEND=0C4",)),
    "job with a user abend": ({"job_id": "JOB00125"}, ("ABEND=U0099",)),
    "job with a JCL error": ({"job_id": "JOB00126"}, ("JCL ERROR",)),
    "job canceled": ({"job_id": "JOB00127"}, ("CANCELED",)),
    "job that runs": ({"job_id": "JOB00129"}, ("PAYRUN JOB00129 ACTIVE",)),
    "job that waits": ({"job_id": "JOB00130"}, ("PAYWAIT JOB00130 INPUT",)),
    "jobs of one name": ({"job_name": "PAYROLL", "owner": USER}, ("JOB00123", "JOB00200 OUTPUT RC=0012")),
    "a started task by name": ({"job_name": "PAYSTC", "owner": USER}, ("Started tasks, TSO sessions and job groups left out: 1.",)),
    "job not there": ({"job_id": "JOB09999"}, ()),
    "jobs, none fits": ({"job_name": "NOPE", "owner": USER}, ("No matching jobs.",)),
    "log": ({"job_id": "JOB00123", "ddname": "JESMSGLG"}, ("MSG LINE 00001", "MSG LINE 00005")),
    "log longer than the window": ({"job_id": "JOB00123", "ddname": "JESYSMSG"}, ("SYS LINE 00001", "SYS LINE 00900")),
    "log by a number not there": ({"job_id": "JOB00123", "spool_id": "99"}, ("not_found: ",)),
    "log of a job not there": ({"job_id": "JOB09999", "ddname": "JESMSGLG"}, ()),
    "log not permitted": ({"job_id": "JOB00300", "ddname": "JESMSGLG"}, (GONE,)),
    "output, several files of one name": ({"job_id": "JOB00124", "ddname": "CEEDUMP"}, ("2 files CEEDUMP, so none was read", "Other files of this job: 1.",
        "spool_id 5: CEEDUMP, step RUN, procedure step GO, size 7820\nspool_id 7: CEEDUMP, step LAST, size 78\n")),
    "output, one file": ({"job_id": "JOB00124", "ddname": "CEEDUMP", "spool_id": "5"}, (
        "spool_id 5: CEEDUMP, step RUN, procedure step GO, size 7820, one of 2 files CEEDUMP of this job.",
        "CEE3DMP 2; Traceback 3.", "2:  CEE3DMP", "303:  DMP LINE 00300", "the end of the file")),
    "output of a job that runs": ({"job_id": "JOB00129", "ddname": "CEEDUMP"}, ("still running", "z/OS lists no file CEEDUMP")),
}
# Every case that reads differently, with words that only its FTP and only its z/OSMF answer has. Written by
# hand: a new difference fails, and so does one that went.
DIFFERENT: dict[str, tuple[str, str]] = {
    # A documented word of z/OSMF; the FTP list has none.
    "job canceled": ("completion as listed: CANCELED", "OUTPUT CANCELED"),
    # FTP refuses the number, z/OSMF answers with an empty list.
    "job not there": ("not_found: ", "No matching jobs."),
    "log of a job not there": (GONE, NOT_LISTED),
    # FTP lists a time without its year.
    "directory": ("changed Nov 20 18:15", "changed 2026-11-20 18:15"),
    "directory without entries": ("no name that begins with a dot", ""),  # its own answer names "." and ".."
    "directory by a link that z/OS alone can follow": ("changed Nov 20 18:15", "changed 2026-11-20 18:15"),
    # Lines end in two bytes over FTP and in one over z/OSMF: more of a text fits, and counts differ.
    "read past the byte limit": ("", "RECORD 00176"),
    "log": ("", ""),
    "log longer than the window": ("", ""),
}


def _tool_for(arguments: dict[str, Any]) -> str:
    if "dataset" in arguments:
        return "dataset_lines" if {"find", "from_line"} & set(arguments) else "dataset_read"
    if "libraries" in arguments:
        return "zos_program_map"
    if "library" in arguments:
        return "zos_program_text" if "member" in arguments else "member_list"
    if "pattern" in arguments:
        return "dataset_list"
    if "path" in arguments:
        if "." not in arguments["path"]:
            return "uss_list"
        return "uss_read" if ".txt" in arguments["path"] or "from_line" in arguments else "zos_java_text"
    return "jes_spool_read" if {"ddname", "spool_id"} & set(arguments) else "job_status"


@pytest.mark.parametrize("case", CASES)
def test_both_connections_answer_a_case_alike_or_differ_as_written_down(up, case: str) -> None:
    arguments, words = CASES[case]
    listed = {"spool_dds": ("CEEDUMP",)} if case.startswith("output") else {}
    ftp = _call(_config(transport_mode="plain", plain_ftp_accepted=True, **listed), lambda _config: _Ftp(), _tool_for(arguments), **arguments)
    answers = []
    for style in ("book", "seen"):
        z, service = up(style, config=listed)
        answers.append(_ask(service, _tool_for(arguments), **arguments))
        assert z.recalled == []
    for answer in (ftp, *answers):
        assert all(word in _words(answer) for word in words), _words(answer)
    assert _words(answers[0]) == _words(answers[1]), "how z/OSMF may answer never reaches the user"
    zosmf = answers[0]
    same = _words(ftp) == _words(zosmf) and ftp.get("structuredContent") == zosmf.get("structuredContent")
    assert same is (case not in DIFFERENT)
    if not same:
        only_ftp, only_zosmf = DIFFERENT[case]
        assert only_ftp in _words(ftp) and only_zosmf in _words(zosmf)
        assert not only_zosmf or only_zosmf not in _words(ftp)


# case -> what a tool of the site gets of it as data, on both connections (ADR-0036); "rows": the first and the last one.
AS_DATA: dict[str, dict[str, Any]] = {
    "names, everything": {"rows": [{"name": "PROD.BIG", "kind": "sequential", "on_disk": True}, {"name": "PROD.VSAM", "kind": "", "on_disk": None}], "whole": True},
    "names of load libraries": {"rows": [{"name": name, "kind": "library", "on_disk": True} for name in ("PROD.LOAD", "PROD.LOAD.OBJECTS")], "whole": True},
    "members": {"rows": [{"name": "ALPHA", "changed": "2026/11/02 09:14", "lines": 2}, {"name": "BETA", "changed": "", "lines": None}], "whole": True},
    "read fixed records": {"lines": ["FIRST LINE", "", "THIRD [LINE] ^ HERE", "LAST"], "whole": True},
    "lines that hold a text": {"rows": [{"number": 2996, "text": "RECORD 02996 SOME TEXT", "hit": False}, {"number": 3000, "text": "RECORD 03000 SOME TEXT", "hit": False}],
                               "last": 3000, "whole": True},
    "jobs of one name": {"rows": [{"job_name": "PAYROLL", "job_id": "JOB00123", "status": "OUTPUT", "completion": "RC=0000"},
                                  {"job_name": "PAYROLL", "job_id": "JOB00200", "status": "OUTPUT", "completion": "RC=0012"}], "whole": True},
    "job that abended": {"rows": [{"job_name": "PAYFAIL", "job_id": "JOB00124", "status": "OUTPUT", "completion": "ABEND=0C4"}] * 2, "whole": True},
    "job that runs": {"rows": [{"job_name": "PAYRUN", "job_id": "JOB00129", "status": "ACTIVE", "completion": ""}] * 2, "whole": True},
    "log": {"lines": ["  J E S 2  J O B  L O G  --  S Y S T E M  T E S T", *(f" MSG LINE {n:05d} OF THE LOG" for n in range(1, 6))], "gap": None, "whole": True},
    "UNIX file in EBCDIC": {"rows": [{"number": 1, "text": "export A=[1]"}, {"number": 2, "text": "echo ^"}], "last": 2, "code_page": "IBM-1047", "whole": True},
    "program, the call map": {"rows": [{"program": "QTSTPGM", "library": "PROD.LOAD", "how": "CALL", "name": "QTSTSUB", "to": "QTSTREAL", "to_library": "PROD.LOAD",
                                        "certain": False, "why": ""}] * 2, "whole": True},
}


@pytest.mark.parametrize("case", CASES)
def test_a_tool_of_the_site_gets_the_same_data_on_both_connections_and_only_when_asked(up, case: str, monkeypatch) -> None:
    arguments, _ = CASES[case]
    tool, config = _tool_for(arguments), _config(transport_mode="plain", plain_ftp_accepted=True, spool_dds=("CEEDUMP",) if case.startswith("output") else ())
    service = up(config={"spool_dds": config.spool_dds})[1]
    asks = {"ftp": lambda: _call(config, lambda _config: _Ftp(), tool, **arguments), "zosmf": lambda: _ask(service, tool, **arguments)}
    plain = {name: ask() for name, ask in asks.items()}
    monkeypatch.setattr(server, "_meta", lambda _params: {server.CALLER_META: "a" * 64, server.ROWS_META: True})
    asked = {name: ask() for name, ask in asks.items()}
    found = {name: answer.get("structuredContent", {}).pop("data", None) for name, answer in asked.items()}
    for name, answer in asked.items():
        assert "data" not in plain[name].get("structuredContent", {}) and _words(answer) == _words(plain[name])
        assert (answer.get("structuredContent") or {}) == (plain[name].get("structuredContent") or {}), "nothing else differs"
        data, read = found[name], contract.READS.get(tool)
        if data is not None and read is not None and "why" not in data and not (read.never_empty and not data["rows"]):
            assert contract.answer_problem(tool, {"ok": True, "why": "", **data}) == ""
    if tool == "uss_list" and found["ftp"]:  # over FTP a name that begins with a dot is not shown
        assert (found["ftp"].pop("whole"), found["zosmf"].pop("whole")) == (False, True)
    if case not in ("job not there", "job canceled", "read past the byte limit", "log longer than the window"):
        assert found["ftp"] == found["zosmf"]
    if case in ("read past the byte limit", "log longer than the window"):
        for its in found.values():  # a part says so, and `gap` is the one place where lines are missing
            numbers = [int(number[0]) for line in its["lines"] if (number := re.search(r"\d{5}", line))]
            left_out = [at for at, (one, two) in enumerate(itertools.pairwise(numbers), 1) if two != one + 1]
            assert its["whole"] is False and len(numbers) == len(its["lines"]) and left_out == ([its["gap"]] if "gap" in its else [])
    if case == "directory":  # a pipe has no size
        assert [row["size"] for row in found["ftp"]["rows"] if row["name"] in ("pipe.txt", "utf8.txt")] == [None, 13]
    if expected := AS_DATA.get(case):
        got = found["ftp"]
        assert got is not None and {**got, **({"rows": [got["rows"][0], got["rows"][-1]]} if "rows" in got else {})} == expected


@pytest.mark.parametrize("over", ["ftp", "zosmf"])
@pytest.mark.parametrize(("tool", "names"), [("uss_read", "k"), ("zos_java_text", "k"), ("uss_list", "up"), ("uss_list", "sys")],
                         ids=["files", "java", "links", "links-with-a-symbol"])
def test_each_refused_path_counts_in_a_directory_that_is_read_and_behind_a_link(up, over: str, tool: str, names: str) -> None:
    """The directory is listed before each: that forgives nothing, since each file and each target has its own permission."""
    ftps: list[_Ftp] = []
    z, service = up()
    config = service.config if over == "zosmf" else _config(transport_mode="plain", plain_ftp_accepted=True)

    def over_ftp(_config: FTPConfig) -> _Ftp:
        ftps.append(_Ftp())
        return ftps[-1]

    def said(name: str, path: str) -> str:
        return _words(_call(config, service.open if over == "zosmf" else over_ftp, name, path=path)).partition(":")[0]

    answers = []
    for n in range(6):
        assert "names_held" not in said("uss_list", KEYS_DIR)
        answers.append(said(tool, f"{KEYS_DIR}/{names}{n}"))
    assert answers == ["not_readable"] * 4 + ["names_held"] * 2
    before = len(z.requests), len(ftps)
    assert said(tool, f"{KEYS_DIR}/{names}0") == "not_readable"  # remembered: nothing is sent
    assert len(z.requests) == before[0] and not [cmd for ftp in ftps[before[1]:] for cmd in ftp.commands if cmd.startswith(("LIST", "RETR"))]


# --- the logon ----------------------------------------------------------------------------------


def test_one_logon_serves_every_call_and_the_password_goes_to_one_place(up) -> None:
    z, service = up(faults={"logon_slow"}, slow_s=0.1)
    with ThreadPoolExecutor(6) as pool:
        assert all(entry.location == "online" for entry in pool.map(lambda _: service.open().describe_dataset("PROD.NEXT"), range(12)))
    assert z.logons == 1 and isinstance(service.open(), ZosBackend)
    assert [path for _, path, headers in z.requests if "Authorization" in headers] == [LOGON]
    assert {method for method, path, _ in z.requests if path != LOGON} == {"GET"}
    z.tokens.clear()  # it lived its time
    z.faults.clear()
    assert not _ask(service)["isError"] and z.logons == 2


@pytest.mark.parametrize("status", [401, 200, 302, 403, 429, 500])
def test_a_logon_without_a_token_is_sent_once_and_never_again(up, tmp_path, capsys, status: int) -> None:
    """Whatever the server says, its security product may have counted the password. The count is the FTP connection's."""
    state = tmp_path / "count"
    z, service = up(logon=(status, 8, 28), breaker=LogonBreaker(state_file=state, backend="zosmf"))
    assert _words(_ask(service)) == "logon_failed: z/OS logon failed"
    assert _words(_ask(service)) == "logon_failed: z/OS logon paused by failure breaker"
    assert z.logons == 1 and [path for _, path, _ in z.requests] == [LOGON]
    said = capsys.readouterr().err
    assert f"mcp bridge: the z/OSMF logon got no token: status={status} returnCode=8 reasonCode=28\n" in said
    assert "mcp bridge: the z/OS logon was refused, so no further logon is sent" in said and "FTP" not in said
    assert USER not in said and PASSWORD not in said
    # The same user over FTP, in a new container: no command goes out.
    ftp = _Ftp()
    over_ftp = LogonBreaker(state_file=state)
    answer = _call(_config(transport_mode="plain", plain_ftp_accepted=True), lambda _config: ftp, "dataset_read", over_ftp, dataset="PROD.NEXT")
    assert _words(answer) == "logon_failed: FTP logon paused by failure breaker" and ftp.commands == []


def test_a_password_that_changed_while_a_token_lived_is_refused_once(up) -> None:
    z, service = up()
    assert not _ask(service)["isError"]
    z.tokens.clear()
    z.password = "another"
    for _ in range(3):
        assert _words(_ask(service)).startswith("logon_failed: ")
    assert z.logons == 2


@pytest.mark.parametrize(("behaviour", "logons", "code"), [
    ({"logon": (503, 0, 0)}, 3, "upstream_error"),  # nobody judged the password
    ({"faults": {"logon_silent"}}, 2, "logon_failed"),  # two in a row without an answer stop it, as over FTP
    ({"faults": {"token_refused"}}, 3, "upstream_error"),  # a token just made is not asked for again in the same call
], ids=["not-available", "no-answer", "token-refused"])
def test_a_logon_that_is_no_refusal_counts_as_over_ftp(up, behaviour: dict[str, Any], logons: int, code: str) -> None:
    z, service = up(**behaviour)
    answers = [_words(_ask(service)) for _ in range(3)]
    assert z.logons == logons and answers[-1].startswith(f"{code}: ")


@pytest.mark.parametrize(("cert", "ca", "host"), [("ss", "ca_crt", "localhost"), ("wrong", "ca_crt", "localhost"), ("good", None, "localhost")],
                         ids=["another-authority", "another-name", "no-authority-given"])
def test_a_server_that_is_not_the_one_named_never_sees_the_password(up, certs, cert: str, ca: str | None, host: str) -> None:  # noqa: F811
    z, service = up(cert=cert, config={"ca_file": str(certs[ca]) if ca else None, "host": host})
    assert _words(_ask(service)) == "tls_error: z/OS server verification failed"
    assert (z.logons, z.requests) == (0, [])
    assert service.why_stopped() is None  # no password went out, so nothing is counted


# --- one answer ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("fault", "line"), [
    ("no_space", "data set entry status=500 category=2 rc=16 reason=00000475 txid=tx0000000000000001"),
    ("moved", "data set entry status=302"),
    ("bare_404", "data set entry status=404"),
    ("not_json", "data set entry status=200 field=body bytes=26"),
    ("huge", "data set entry status=200 field=size bytes=69633"),
    ("no_name", "data set entry field=dsname rows=1"),
])
def test_an_answer_that_is_not_understood_is_no_absence_and_is_said_by_numbers(up, capsys, fault: str, line: str) -> None:
    z, service = up(faults={fault})
    assert _words(_ask(service)) == "upstream_error: z/OS request failed"
    said = capsys.readouterr().err
    assert f"mcp bridge: no usable answer from z/OSMF: {line}\n" in said
    assert not any(word in said for word in ("PROD", "READER", PASSWORD, "token1", "FTP"))
    assert len(z.requests) == 2, "nothing is followed and nothing asked twice"


_ROWS: Final[dict[str, list[dict[str, Any]] | dict[str, Any] | str]] = {
    "entry": [{"dsname": "A.LIB", "migr": "NO", "vol": "WRK001", "dev": "3390", "recfm": "FB", "lrecl": "80", "blksz": "800", "dsorg": "PO"}],
    "members": [{"member": "MEMB"}],
    "jobs": [{"jobname": "PAY", "jobid": "JOB00123", "owner": USER, "status": "OUTPUT", "retcode": "CC 0000"}],
    "files": [{"id": 2, "ddname": "JESMSGLG", "byte-count": 9}],
    "info": {"zosmf_version": "29", "zos_version": "04"},
    "text": "THE TEXT\n",
}
_JOB = {"job_id": "JOB00123"}
_READ = {"dataset": "A.LIB", "member": "MEMB"}
# operation -> its call, the request that is answered otherwise, words that show its content, words of a part
# (none: one row is enough, so a part serves as well), words that say "not there"
_OPERATIONS: Final[dict[str, tuple[dict[str, Any], str, str, str, str]]] = {
    "entry of a read": (_READ, "entry", "THE TEXT", "", GONE),
    "entry of a member list": ({"library": "A.LIB"}, "entry", "MEMB", "", GONE),
    "names": ({"pattern": "A.*"}, "entry", "A.LIB  library", "names may be missing", GONE),
    "members": ({"library": "A.LIB"}, "members", "MEMB", "stopped reading the directory", "No member matches."),
    "read": (_READ, "text", "THE TEXT", "truncated", GONE),
    "lines": ({"dataset": "A.LIB(MEMB)", "find": ["NOWHERE"]}, "text", "the end of the data set", "", GONE),
    "job by number": (_JOB, "jobs", "PAY JOB00123", "jobs may be missing", "No matching jobs."),
    "jobs by name": ({"job_name": "PAY", "owner": USER}, "jobs", "PAY JOB00123", "jobs may be missing", "No matching jobs."),
    "job of a log": ({**_JOB, "ddname": "JESMSGLG"}, "jobs", "THE TEXT", "", GONE),
    "files of a log": ({**_JOB, "spool_id": "2"}, "files", "THE TEXT", "", "requested z/OS target is not permitted"),
    "log": ({**_JOB, "ddname": "JESMSGLG"}, "text", "THE TEXT", "the end was not read", GONE),
    "release": ({}, "info", "29", "", "-"),
}
_KINDS = ("application/json; charset=UTF-8", "text/plain; charset=UTF-8", "Plain/Text", "text/html", "application/octet-stream", None)


def _wire(status: int, kind: str | None, body: bytes, length: int | None = None) -> bytes:
    headers = f"HTTP/1.1 {status} X\r\n" + (f"Content-Type: {kind}\r\n" if kind else "")
    return f"{headers}Content-Length: {len(body) if length is None else length}\r\n\r\n".encode() + body


def _asked_for(path: str) -> str:
    if "/restfiles/" in path:
        return "entry" if "dslevel" in path else "members" if path.partition("?")[0].endswith("/member") else "text"
    return "info" if path.endswith("/info") else "text" if "/records" in path else "files" if path.endswith("/files") else "jobs"


def _right(asked: str, rows: Any = None, **says: Any) -> bytes:
    """The answer in its documented shape: with these rows, or with all of them."""
    rows = _ROWS[asked] if rows is None else rows
    if asked == "text":
        return str(rows).encode()
    return json.dumps({"items": rows, "returnedRows": len(rows), "JSONversion": 1, **says} if asked in ("entry", "members") else rows).encode()


class _Wire(http.client.HTTPConnection):
    """A connection of the client whose server is a function: the real parsing of HTTP, without a network."""

    over, tls_version = False, "TLSv1.3"

    def __init__(self, serve: Callable[[str, str], bytes]) -> None:
        super().__init__("localhost")
        self._serve, self._sent = serve, b""

    def connect(self) -> None:
        self.sock: Any = self

    def sendall(self, data: bytes) -> None:
        self._sent += data

    def makefile(self, _mode: str) -> io.BytesIO:
        head = self._sent.decode()
        return io.BytesIO(self._serve(head.split(" ")[1], head))

    def close(self) -> None: ...

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None: ...


@pytest.fixture
def wired(monkeypatch, certs) -> Callable[..., Callable[..., Answer]]:  # noqa: F811
    """Ask through a service whose server gives the answers in `other`; the rest is answered well."""
    service = ZosmfService(_config(backend="zosmf", ca_file=str(certs["ca_crt"])), LogonBreaker(backend="zosmf"))
    monkeypatch.setattr(service, "token", lambda _spent=None: ("LtpaToken2=x", True))

    def ask(arguments: dict[str, Any], other: dict[str, bytes], requests: list[str] | None = None) -> Answer:
        service.config = _config(backend="zosmf")  # it remembers refused names
        def serve(path: str, head: str) -> bytes:
            if requests is not None:
                requests.append(head)
            asked = _asked_for(path)
            return other.get(asked) or _wire(200, _KINDS[1 if asked == "text" else 0], _right(asked))

        monkeypatch.setattr(service, "connection", lambda _limit: _Wire(serve))
        if arguments:
            return _ask(service, _tool_for(arguments), **arguments)
        try:
            return {"content": [{"text": str(service.open().release())}]}
        except UpstreamError:
            return {"content": [{"text": "upstream_error: z/OS request failed"}]}

    return ask


@pytest.mark.parametrize("operation", _OPERATIONS)
def test_an_answer_is_taken_only_when_it_proves_itself(wired, capsys, operation: str) -> None:
    """Every status, kind and content for every operation. What may come of each is written here from the rule:
    whole, a part that says so, "not there", or no usable answer with a line for the operator."""
    arguments, asked, shown, part, absent = _OPERATIONS[operation]
    text, items = asked == "text", asked in ("entry", "members")
    right = _right(asked)
    report = json.dumps({"category": 6, "rc": 4, "reason": 10} if "job_id" in arguments or "job_name" in arguments else
                        {"category": 6, "rc": 8, "reason": 0x20C}).encode()
    bodies = {"right": right, "empty": b"", "html": b"<html>Please log in</html>", "report": report, "half": right[: len(right) // 2],
              "other shape": b'{"other": [1]}'}
    if not text and asked != "info":
        bodies |= {"no rows": _right(asked, []), "rows without a name": _right(asked, [{"other": 1}, "A.LIB"])}
    if items:
        bodies |= {"more": _right(asked, moreRows=True), "count": _right(asked, returnedRows=9), "total": _right(asked, totalRows=9),
                   "no rows but more": _right(asked, [], moreRows=True), "no rows but a count": _right(asked, [], returnedRows=3)}
    seen: dict[str, int] = {}
    for status, kind, (name, body) in itertools.product((200, 202, 204, 206, 302, 404, 500), _KINDS, bodies.items()):
        kind_fits = kind in (_KINDS[1:3] if text else _KINDS[:1])
        if status >= 400:
            expected = "absent" if name == "report" and kind == _KINDS[0] and asked != "info" else "failed"
        elif status == 204 and items:
            expected = "absent"  # documented: nothing fits
        elif status in (204, 302) or not kind_fits or name == "half":
            expected = "failed"
        elif text:  # it is sent as the text, so it is the text
            expected = "whole" if status == 200 else "part" if part else "failed"
        elif name in ("right", "more", "count", "total"):
            expected = "whole" if not part or (status, name) == (200, "right") else "part"
        else:
            expected = "absent" if (status, name) == (200, "no rows") else "failed"

        words = _words(wired(arguments, {asked: _wire(status, kind, body, len(right) if name == "half" else None)}))
        said = capsys.readouterr().err
        where = f"{status} {kind} {name}: {words}"
        assert ("<html" in words) == (text and expected in ("whole", "part") and name == "html" and operation != "lines"), where
        if expected == "failed":
            assert words == "upstream_error: z/OS request failed", where
            assert "mcp bridge: no usable answer from z/OSMF: " in said or name == "half", where
        elif expected == "absent" and asked == "entry":  # a search that shows nothing says more than an error
            assert words == (NOT_CATALOGED if status < 400 else GONE), where
        elif expected == "absent":
            assert (absent in words or words in (GONE, NOT_LISTED) or words.startswith("not_found: ")) and shown not in words, where
        else:
            assert not words.startswith("upstream_error") and absent not in words, where
            assert (bool(part) and part in words) == (expected == "part"), where
            assert shown in words or (text and name != "right"), where
        seen[expected] = seen.get(expected, 0) + 1
    assert seen["whole"] and seen["failed"] > 100


@pytest.mark.parametrize(("arguments", "asked", "answer"), [
    (_READ, "entry", _right("entry", [{"dsname": "A.LIB.X"}, {"dsname": "A.LIB.Y"}], moreRows=True)),
    ({**_JOB, "spool_id": "3"}, "files", _right("files")),
    ({**_JOB, "ddname": "JESYSMSG"}, "files", _right("files")),
    ({"job_name": "PAY", "owner": USER}, "jobs", _right("jobs", [{"jobname": "OTHER", "jobid": "JOB00009", "owner": USER}])),
], ids=["data-set", "file-by-number", "file-by-name", "job"])
def test_a_part_that_lacks_a_name_does_not_say_that_the_name_is_missing(wired, arguments: dict[str, Any], asked: str, answer: bytes) -> None:
    whole = {"entry": "upstream_error", "files": "not_found: ", "jobs": ""}[asked]
    for status, words in ((206, "upstream_error: z/OS request failed"), (200, whole)):
        found = _words(wired(arguments, {asked: _wire(status, _KINDS[0], answer)}))
        assert found.startswith(words) and (words or "No matching jobs." in found)


@pytest.mark.parametrize(("row", "says", "line"), [
    ({"dsname": "A.LIB.Y"}, {"moreRows": True}, "names may be missing"), ({"other": 1}, {}, "could not be read as a matching data set name: 1."),
], ids=["cut", "a-row-without-a-name"])
def test_a_list_without_a_fitting_name_is_no_absence_when_a_part_is_missing(wired, row: Answer, says: Answer, line: str) -> None:
    rows = _right("entry", [{"dsname": "A.LIB.X"}, row], **says)
    words = _words(wired({"pattern": "A.L*"}, {"entry": _wire(200, _KINDS[0], rows)}))
    assert "No matching data set name is shown." in words and line in words


def test_a_data_set_that_only_begins_other_names_is_not_there(up) -> None:
    """The first look is cut after two names; the second one is whole, and only that one proves it."""
    for style in ("book", "seen"):
        z, service = up(style)
        z.sets |= {name: DataSet(name) for name in ("PROD.GROUP.A", "PROD.GROUP.B", "PROD.GROUP.C")}
        assert _words(_ask(service, dataset="PROD.GROUP")) == NOT_CATALOGED
        assert not any("/ds/" in path for _, path, _ in z.requests)


def test_every_request_that_names_a_data_set_forbids_a_recall(wired) -> None:
    requests: list[str] = []
    for arguments, *_ in _OPERATIONS.values():
        wired(arguments, {}, requests)
    naming = [head for head in requests if "/restfiles/ds/" in head]
    assert {_asked_for(head.split(" ")[1]) for head in naming} == {"members", "text"}
    assert all("X-IBM-Migrated-Recall: error\r\n" in head for head in naming)


@pytest.mark.parametrize("fault", ["strange_dev", "no_migr"])
def test_a_data_set_is_read_only_when_its_entry_says_that_it_is_on_disk(up, fault: str) -> None:
    z, service = up(faults={fault})
    assert _words(_ask(service)).startswith(OFFLINE)
    assert not any("/ds/" in path for _, path, _ in z.requests)


def test_a_job_whose_row_cannot_be_read_is_no_absence(up, wired) -> None:
    beside = wired(_JOB, {"jobs": _wire(200, _KINDS[0], _right("jobs", [*_ROWS["jobs"], {"jobid": "JOB00124"}]))})
    assert "PAY JOB00123" in _words(beside) and beside["structuredContent"]["unread_lines"] == 1
    _, service = up(faults={"no_name"})
    assert _words(_ask(service, "job_status", job_id="JOB00123")).startswith("upstream_error: ")
    assert _words(_ask(service, "jes_spool_read", job_id="JOB00123", ddname="JESMSGLG")).startswith("upstream_error: ")


def test_nothing_is_recalled_where_no_entry_is_looked_at_first(up) -> None:
    z, service = up(config={"security_product_decides": (), "dataset_allowlist": ("PROD.MIGRATED",), "enabled_tools": ("dataset_read",)})
    assert _words(_ask(service, dataset="PROD.MIGRATED")).startswith("upstream_error: ")
    assert z.recalled == [] and [path for _, path, _ in z.requests][1:] == ["/zosmf/restfiles/ds/PROD.MIGRATED"]


@pytest.mark.parametrize(("fault", "read", "lines", "spool"), [
    ("cut", "upstream_error: ", "upstream_error: ", "upstream_error: "),
    ("no_end", "truncated", "upstream_error: ", "the end was not read"),
    ("trickle", "timeout: z/OS operation timed out", "time was over", "the end was not read"),
])
def test_a_text_whose_end_is_not_proven_is_never_shown_as_whole(up, fault: str, read: str, lines: str, spool: str) -> None:
    _, service = up(faults={fault}, config={"timeout_s": 0.6, "spool_stream_max_s": 0.6, "spool_dds": ("CEEDUMP",)})
    started = time.monotonic()
    with ThreadPoolExecutor(4) as pool:
        said = [pool.submit(_ask, service, name, **arguments) for name, arguments in (
            ("dataset_read", {"dataset": "PROD.TEXT.FIXED"}),
            ("dataset_lines", {"dataset": "PROD.TEXT.FIXED", "find": ["NOWHERE"]}),
            ("jes_spool_read", {"job_id": "JOB00124", "ddname": "CEEDUMP", "spool_id": "5"}),
            ("jes_spool_read", {"job_id": "JOB00123", "ddname": "JESMSGLG"}))]
    assert [due in _words(one.result()) for due, one in zip((read, lines, lines, spool), said, strict=True)] == [True] * 4
    assert time.monotonic() - started < 4  # a text that comes byte by byte takes five seconds


def test_a_call_ends_with_its_own_time_but_the_answer_to_a_logon_is_waited_for(up) -> None:
    z, service = up(faults={"logon_slow"}, password="another", slow_s=0.4, config={"call_timeout_s": 0.4, "spool_stream_max_s": 0.2})
    assert _words(_ask(service)) == "timeout: z/OS operation timed out"
    assert service.why_stopped() is not None and z.logons == 1  # the refusal came after the call's time, and it counts
    z, service = up(config={"call_timeout_s": 0.1, "spool_stream_max_s": 0.05})
    service.open()
    z.faults.add("slow")
    assert _words(_ask(service)) == "timeout: z/OS operation timed out"
    z, service = up(faults={"tso_timeout"})
    assert _words(_ask(service)) == "timeout: z/OS operation timed out"
    z.faults = {"drop_once"}  # a busy server: asked once more
    assert not _ask(service)["isError"] and z.logons == 1


def test_a_list_that_may_be_cut_says_so(up) -> None:
    for style in ("book", "seen"):
        _, service = up(style, config={"listing_max_lines": 3})
        assert _ask(service, "dataset_list", pattern="PROD.**")["structuredContent"]["truncation"] == "line_cap"
        assert "stopped reading the directory after 3 lines" in _words(_ask(service, "member_list", library="PROD.LIB"))
    z, service = up()
    z.jobs = [Job("PAYROLL", f"JOB{n:05d}", USER, "OUTPUT", "CC 0000") for n in range(1, 1200)]
    assert _ask(service, "job_status", job_name="PAYROLL", owner=USER)["structuredContent"]["server_limit"] is True


def test_the_code_page_is_named_in_each_request_and_decides_what_can_be_looked_for(up) -> None:
    z, service = up(config={"code_page": "IBM-424"})
    assert HEBREW in _words(_ask(service, dataset="PROD.HEBREW"))
    assert "MSG LINE 00005" in _words(_ask(service, "jes_spool_read", job_id="JOB00123", ddname="JESMSGLG"))
    assert z.requests[-1][1].endswith("/files/2/records?mode=text&fileEncoding=IBM-424")
    # A character the page lacks cannot be read, so a text is not said to be missing.
    z.sets["PROD.NEXT"].records = [bytes([0x70]) + b"\xd5\xc5\xe7\xe3"]
    assert "could not be read" in _words(_ask(service, "dataset_lines", dataset="PROD.NEXT", find=["OTHER"]))
    _, plain = up()
    assert _words(_ask(plain, "dataset_lines", dataset="PROD.HEBREW", find=[HEBREW])).startswith("not_in_code_page: ")
    assert [_config(backend="zosmf", code_page=page, enabled_tools=("dataset_lines",)).text_page for page in ("", "IBM-037", "IBM-924")] == ["latin-1", "cp037", "ascii"]
    with pytest.raises(ValueError, match="must be written as IBM-1047 is"):
        _config(backend="zosmf", code_page="IBM-1047\r\nX: y")


# --- the bridge around it -----------------------------------------------------------------------


def test_the_process_serves_four_calls_at_once_and_speaks_of_z_os(up, monkeypatch, capsys, tmp_path) -> None:
    z, service = up()
    for name, value in {"MCP_ZOS_BACKEND": "zosmf", "MCP_ZOSMF_HOST": "localhost", "MCP_ZOSMF_PORT": str(service.config.port),
                        "MCP_ZOSMF_CA_FILE": str(service.config.ca_file), "MCP_FTP_USER": USER, "MCP_FTP_PASSWORD": PASSWORD,
                        "MCP_BRIDGE_AUTH_TOKEN": "tok", "MCP_DATASET_ALLOWLIST": "PROD.NEXT", "MCP_FTP_HOST": "ftp.invalid"}.items():
        monkeypatch.setenv(name, value)
    apps = []
    monkeypatch.setattr(mcp_main, "serve_http", lambda app, *_: apps.append(app))
    assert mcp_main.main(["--transport", "http"]) == 0
    z.faults.add("held")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "dataset_read", "arguments": {"dataset": "PROD.NEXT"}}}
    said, until = "", time.monotonic() + 10
    with TestClient(apps[0]) as client, ThreadPoolExecutor(6) as pool:
        replies = [pool.submit(client.post, "/mcp", json=body, headers={"Authorization": "Bearer tok"}) for _ in range(6)]
        while (z.open < 4 or "waiting=" not in said) and time.monotonic() < until:
            time.sleep(0.01)
            said += capsys.readouterr().err
        z.go.set()
    assert all("NEXT" in reply.result().json()["result"]["content"][0]["text"] for reply in replies)
    assert z.most_open == 4 and z.logons == 1
    said += capsys.readouterr().err
    assert "mcp bridge: z/OS session wait limit=4 open=4 waiting=1\n" in said and "ftp" not in said.lower()

    (tmp_path / "ca.pem").write_text("no certificate", encoding="utf-8")
    for name, value, line in (("MCP_ZOSMF_CA_FILE", str(tmp_path / "ca.pem"), "MCP_ZOSMF_CA_FILE cannot be read as PEM certificates"),
                              ("MCP_ZOSMF_HOST", "", "MCP_ZOSMF_HOST, MCP_FTP_USER, and MCP_FTP_PASSWORD must all be set"),
                              # HTTP would carry it, so z/OS would refuse the user.
                              ("MCP_FTP_PASSWORD", f"{PASSWORD}\n", "(MCP_FTP_PASSWORD holds a line end, CR or LF: ")):
        monkeypatch.setenv(name, value)
        assert mcp_main.main(["--transport", "http"]) == 2 and line in capsys.readouterr().err


def test_the_agent_words_a_refusal_as_the_bridge_does(up) -> None:
    said = {}
    for text in ("FTP logon failed", "FTPS server verification failed"):
        for backend in ("ftp", "zosmf"):
            code = "tls_error" if "FTPS" in text else "logon_failed"
            said[backend, code] = zowe_mcp._classify_tool_error([{"type": "text", "text": f"{code}: {bridge.for_connection(backend, text)}"}])[1]
    assert said == {("ftp", "logon_failed"): "z/OS FTP authentication failed", ("zosmf", "logon_failed"): "z/OS authentication failed",
                    ("ftp", "tls_error"): "z/OS FTPS verification failed", ("zosmf", "tls_error"): "z/OS server verification failed"}


# --- the site check -----------------------------------------------------------------------------

_NAMED = ["--dataset", "PROD.LIB(ALPHA)", "--library", "PROD.LIB", "--job-id", "JOB00123", "--migrated", "PROD.MIGRATED"]


def _site_check(monkeypatch, capsys, service: ZosmfService, state: Path, *named: str) -> tuple[int, dict[str, dict[str, Any]], str]:
    for name, value in {"MCP_ZOS_BACKEND": "zosmf", "MCP_ZOSMF_HOST": "localhost", "MCP_ZOSMF_PORT": str(service.config.port),
                        "MCP_ZOSMF_CA_FILE": str(service.config.ca_file), "MCP_FTP_USER": USER, "MCP_FTP_PASSWORD": PASSWORD,
                        "MCP_ENABLED_TOOLS": ",".join(TOOLS), "MCP_SECURITY_PRODUCT_DECIDES": "datasets,jobs",
                        "MCP_FTP_LOGON_STATE_FILE": str(state)}.items():
        monkeypatch.setenv(name, value)
    code = mcp_main.main(["--site-probe", *named])
    out = capsys.readouterr()
    return code, {line["check"]: line for line in map(json.loads, out.out.splitlines())}, out.out + out.err


@pytest.mark.parametrize("style", ["book", "seen"])
def test_the_site_check_proves_the_connection_with_one_logon_and_no_name(up, monkeypatch, capsys, tmp_path, style: str) -> None:
    z, service = up(style)
    code, found, text = _site_check(monkeypatch, capsys, service, tmp_path / "count", *_NAMED)
    assert code == 0 and [line["status"] for line in found.values()] == ["pass"] * 10, text
    assert z.logons == 1 and z.recalled == [] and {method for method, path, _ in z.requests if path != LOGON} == {"GET"}
    assert found["zosmf.recall_refused"]["reason_code"] == "0000020A" and found["zosmf.spool"]["header_shape"] == "job_log"
    assert not any(word in text for word in ("PROD", "ALPHA", "PAYROLL", USER, PASSWORD, "token1", "localhost"))


@pytest.mark.parametrize(("behaviour", "check", "status", "facts"), [
    ({"password": "another"}, "token", "fail", {"reason": "logon_failed", "logon_attempts": 1, "breaker_open": True}),
    ({"cert": "ss"}, "tls", "fail", {"reason": "tls_error"}),
    ({"faults": {"no_space"}}, "entry", "inconclusive", {"http_status": 500, "category": 2, "rc": 16, "reason_code": "00000475"}),
    ({"faults": {"cut"}}, "read", "inconclusive", {"reason": "upstream_error"}),
    ({"faults": {"no_end"}}, "spool", "inconclusive", {"end_proven": False}),
], ids=["refused", "certificate", "no-address-space", "cut", "no-end"])
def test_the_site_check_says_by_numbers_what_failed(up, monkeypatch, capsys, tmp_path, behaviour, check: str, status: str, facts) -> None:
    z, service = up(**behaviour)
    for again in (False, True):
        code, found, _ = _site_check(monkeypatch, capsys, service, tmp_path / "count", *_NAMED)
        if check == "token" and again:  # it sends no password after a refused one
            status, facts = "inconclusive", {"reason": "breaker_open", "logon_attempts": 0}
        assert found[f"zosmf.{check}"].items() >= {"status": status, **facts}.items()
        assert code == (1 if status == "fail" else 0)
    assert z.logons == {"token": 1, "tls": 0}.get(check, 2)


def test_the_site_check_fails_when_a_migrated_data_set_comes_back(up, monkeypatch, capsys, tmp_path) -> None:
    _, service = up()
    real = ZosmfSession.read_dataset

    def recalled(self: ZosmfSession, dataset: str, member: str | None, *, max_bytes: int) -> Any:
        return real(self, "PROD.NEXT" if dataset == "PROD.MIGRATED" else dataset, member, max_bytes=max_bytes)

    monkeypatch.setattr(ZosmfSession, "read_dataset", recalled)
    code, found, _ = _site_check(monkeypatch, capsys, service, tmp_path / "count", *_NAMED)
    assert code == 1 and found["zosmf.recall_refused"]["reason"] == "content_came_back"
