"""Test-only mock z/OS doubles for the read-only MCP bridge.

- ``MockFTPSession`` duck-types the ``ftplib`` surface over a fixture tree built by
  ``scripts/init_mock_zos.py`` (``datasets/``, ``uss/``, ``jobs/jobs.json``,
  ``jobs/spool/``) for FTP-wire pinning tests (pinned read-only verb set,
  ``set_pasv(True)``, ``TYPE A``, 550 parity, name-form probing). No write method exists.
- ``MockDirectory`` implements ``DirectoryBackend`` directly without FTP.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self

from rosetta.mcp.backend import (
    DatasetAttributes,
    DatasetListing,
    MemberListing,
    SourceNotFound,
)
from rosetta.mcp.bridge import FTPConfig
from rosetta.mcp.directory import parse_dataset_listing
from rosetta.zos_names import matches_dataset_pattern, same_batch_job

_CHUNK = 8192


def _ftp_perm(message: str) -> Exception:
    """Lazy ``ftplib.error_perm`` constructor so importing ``MockDirectory`` never loads
    ``ftplib``."""
    import ftplib

    return ftplib.error_perm(message)


class _MockDataConn:

    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self._pos = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def recv(self, n: int) -> bytes:
        chunk = self._payload[self._pos : self._pos + min(n, _CHUNK)]
        self._pos += len(chunk)
        return chunk

    def settimeout(self, value: float | None) -> None:
        return None  # in-memory: never blocks


class MockFTPSession:
    """Fake FTP server rooted at a fixture directory."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root)
        self.commands: list[str] = []
        self._jes_mode = False
        self._filters: dict[str, str] = {}
        self.aborted = False
        self.pasv = False

    def set_pasv(self, val: bool) -> None:
        self.pasv = bool(val)

    def sendcmd(self, cmd: str) -> str:
        self.commands.append(cmd)
        verb, _, rest = cmd.partition(" ")
        verb = verb.upper()
        if verb == "TYPE":
            return "200 Type set"
        if verb == "SITE":
            return self._site(rest.strip())
        raise _ftp_perm("500 Unknown command")

    def _site(self, args: str) -> str:
        key, eq, value = args.partition("=")
        if not eq:
            key, _, value = args.partition(" ")
        key = key.strip().upper()
        value = value.strip()
        if key == "FILETYPE" and value.upper() == "JES":
            self._jes_mode = True
            return "200 SITE command was accepted"
        if key in ("JESOWNER", "JESJOBNAME", "JESSTATUS"):
            self._filters[key] = value.strip()
            return "200 SITE command was accepted"
        if key.startswith("JES"):
            raise _ftp_perm("550 JES interface not available")
        return "200 ok"

    def transfercmd(self, cmd: str, rest: Any = None) -> _MockDataConn:
        # No retrbinary: it would switch a real server to TYPE I.
        self.commands.append(cmd)
        verb, _, arg = cmd.partition(" ")
        if verb == "LIST" and arg.startswith("/"):
            return _MockDataConn("".join(f"{line}\r\n" for line in self._files(arg)).encode())
        if verb == "LIST":
            return _MockDataConn("".join(f"{line}\r\n" for line in self._dataset_names(arg.strip("'"))).encode())
        return _MockDataConn(self._read_bytes(arg.strip()))

    def voidresp(self) -> str:
        return "226 done"

    def retrlines(self, cmd: str, callback: Callable[[str], Any]) -> str:
        self.commands.append(cmd)
        if not self._jes_mode:
            for line in self._mvs_listing(cmd.partition(" ")[2].strip()):
                callback(line)
            return "226 done"
        _, _, arg = cmd.partition(" ")
        target_job_id = arg.strip().upper()
        callback("JOBNAME  JOBID    OWNER    STATUS CLASS")  # JESINTERFACELEVEL=2
        for line in self._job_lines(target_job_id or None):
            callback(line)
        return "226 done"

    def nlst(self, arg: str = "") -> list[str]:
        self.commands.append(f"NLST {arg}")
        target = self._datasets() / arg.strip().strip("'")
        if target.is_dir():
            return sorted(
                p.name for p in target.iterdir() if p.is_file() and p.name != "_meta.json"
            )
        raise _ftp_perm("550 Not a PDS")

    def quit(self) -> str:
        self.commands.append("QUIT")
        return "221 bye"

    def abort(self) -> str:
        self.aborted = True
        return "226 aborted"

    def close(self) -> None:
        return None

    def _datasets(self) -> Path:
        return self._root / "datasets"

    def _files(self, path: str) -> list[str]:
        """The rows of a z/OS UNIX directory below a line "total", or the one row of a file, which names the path asked for."""
        def row(at: Path, name: str) -> str:
            mode, size = ("drwxr-xr-x", 0) if at.is_dir() else ("-rw-r-----", at.stat().st_size)
            return f"{mode}   1 MOCKUSR  MOCKGRP  {size:>8} Nov 20 18:15 {name}"

        target = self._root / "uss" / path.lstrip("/")
        if target.is_dir():
            return ["total 8", *(row(entry, entry.name) for entry in sorted(target.iterdir()))]
        if target.is_file():
            return [row(target, path)]
        raise _ftp_perm("550 File not found")

    def _meta(self, name: str) -> dict[str, Any]:
        path = self._datasets() / name / "_meta.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

    def _dataset_names(self, pattern: str) -> list[str]:
        """The data set list: one header, then the entry row of each name the pattern fits."""
        held = self._datasets()
        names = sorted(p.name for p in held.iterdir() if matches_dataset_pattern(pattern, p.name)) if held.is_dir() else []
        entries = [self._mvs_listing(f"'{name}'") for name in names]
        if not entries:
            raise _ftp_perm("550 No data sets found.")
        return [entries[0][0], *(entry[1] for entry in entries)]

    def _mvs_listing(self, arg: str) -> list[str]:
        """DIR forms: ``'NAME'`` lists the data set's entry; ``'LIB(PFX*)'`` its member
        directory."""
        quoted = arg.startswith("'") and arg.endswith("'")
        name, _, pattern = arg.strip("'").partition("(")
        name = name.upper()
        target = self._datasets() / name
        if not quoted or not target.exists():
            raise _ftp_perm("550 No data sets found")
        meta = self._meta(name) if target.is_dir() else {}
        if not pattern:
            header = "Volume Referred      Ext      Used Recfm Lrecl BlkSz Dsorg Dsname"
            if meta.get("migrated"):
                return [header, f"Migrated                                                 {name}"]
            return [
                header,
                (
                    f"{meta.get('volume', 'MOCK01')} 2026/03/01      1         1  "
                    f"{meta.get('recfm', 'FB'):<4} {meta.get('lrecl', 80):>5} "
                    f"{meta.get('blksize', 27920):>5}  {meta.get('dsorg', 'PS'):<4} {name}"
                ),
            ]
        prefix = pattern.removesuffix(")").removesuffix("*").upper()
        members = sorted(
            p.name.removesuffix(".jcl")
            for p in target.iterdir()
            if p.is_file() and p.name != "_meta.json"
        )
        members = [m for m in members if m.startswith(prefix)]
        if not members:
            raise _ftp_perm("550 No members found")
        if meta.get("form") == "load":
            rows = [
                f"{m:<8}  000008 00010F          01 FO             RN RU            31    ANY"
                for m in members
            ]
            return [
                " Name      Size   TTR   Alias-of AC --------- Attributes --------- Amode Rmode",
                *rows,
            ]
        stats = meta.get("members", {})
        rows = []
        for m in members:
            s = stats.get(m)
            rows.append(
                m
                if s is None
                else (
                    f"{m:<8}  01.01 {s['created']} {s['changed']} "
                    f"{s['lines']:>5} {s['lines']:>5}     0 MOCKUSR"
                )
            )
        return ["Name     VV.MM    Created       Changed     Size  Init   Mod   Id", *rows]

    def _read_bytes(self, arg: str) -> bytes:
        if self._jes_mode and "." in arg and "/" not in arg:
            job_id, _, spool_id = arg.upper().partition(".")
            return self._spool_bytes(job_id, spool_id)
        if arg.startswith("/"):
            target = self._root / "uss" / arg.lstrip("/")
            if target.is_file():
                return target.read_bytes()
            raise _ftp_perm("550 File not found")
        arg = arg.strip()
        if "'" in arg and not (len(arg) > 2 and arg.count("'") == 2 and arg[0] == arg[-1] == "'"):
            # A quoted name is the whole name in one pair of quotes, a member inside them.
            raise _ftp_perm("501 Invalid data set name")
        name = arg.strip("'")
        target = self._datasets() / name
        if "(" in name and name.endswith(")"):
            head, _, tail = name.partition("(")
            name = head.strip().upper()
            member = tail.removesuffix(")").strip().upper()
            candidate = self._datasets() / name / (member + ".jcl")
            plain = self._datasets() / name / member
            for path in (candidate, plain):
                if path.is_file():
                    return path.read_bytes()
            raise _ftp_perm("550 Member not found")
        if target.is_file():
            return target.read_bytes()
        raise _ftp_perm("550 File not found")

    def _jobs(self) -> list[dict[str, Any]]:
        path = self._root / "jobs" / "jobs.json"
        if not path.is_file():
            return []
        return json.loads(path.read_text(encoding="utf-8"))

    def _job_lines(self, target_job_id: str | None = None) -> list[str]:
        lines = []
        for job in self._jobs():
            if target_job_id and not same_batch_job(job.get("job_id", "").upper(), target_job_id):
                continue
            owner = self._filters.get("JESOWNER", "*")
            name = self._filters.get("JESJOBNAME", "*")
            status = self._filters.get("JESSTATUS", "ALL").upper()
            if owner not in ("*", job.get("owner", "")):
                continue
            if name != "*" and name.rstrip("*") not in job.get("name", ""):
                continue
            if status != "ALL" and status != str(job.get("status", "")).upper():
                continue
            line = f"{job['name']}  {job['job_id']} {job['owner']}   {job['status']} A"
            if job.get("return_code"):
                line += f" RC={job['return_code']}"
            lines.append(line)
            if target_job_id:
                spool_dds = job.get("spool_dds") or {}
                if spool_dds:
                    lines.append("--------")
                    lines.append("         ID  STEPNAME PROCSTEP C DDNAME   BYTE-COUNT")
                    for sid, ddname in sorted(spool_dds.items(), key=lambda kv: int(kv[0])):
                        filename = (job.get("spool") or {}).get(sid, "")
                        size = 0
                        if filename:
                            target = self._root / "jobs" / "spool" / filename
                            if target.is_file():
                                size = target.stat().st_size
                        lines.append(
                            f"         {int(sid):03d} JES2              A {ddname:<8} {size}"
                        )
                    lines.append(f"{len(spool_dds)} spool files")
        return lines

    def _spool_bytes(self, job_id: str, spool_id: str) -> bytes:
        for job in self._jobs():
            if same_batch_job(job.get("job_id", "").upper(), job_id):
                filename = (job.get("spool") or {}).get(spool_id)
                if filename:
                    target = self._root / "jobs" / "spool" / filename
                    if target.is_file():
                        return target.read_bytes()
                raise _ftp_perm("550 Spool file not found")
        raise _ftp_perm("550 Job not found")


class MockDirectory:
    """The bridge's directory interface over fixed answers, with no FTP: proves a second
    backend needs nothing above the interface changed. Records each call."""

    def __init__(
        self,
        listings: dict[str, MemberListing] | None = None,
        datasets: dict[str, DatasetAttributes] | None = None,
    ) -> None:
        self._listings = dict(listings or {})
        self._datasets = dict(datasets or {})
        self.calls: list[tuple[str, ...] | tuple[str, str, str | None]] = []

    def list_members(self, library: str, prefix: str | None, *, until: float | None = None) -> MemberListing:
        self.calls.append(("list_members", library, prefix))
        if library not in self._listings:
            raise SourceNotFound("no such library")
        return self._listings[library]

    def describe_dataset(self, name: str) -> DatasetAttributes:
        self.calls.append(("describe_dataset", name))
        if name not in self._datasets:
            raise SourceNotFound("no such data set")
        return self._datasets[name]

    def list_datasets(self, pattern: str) -> DatasetListing:
        self.calls.append(("list_datasets", pattern))
        return parse_dataset_listing([])


def mock_session_factory(root: str | Path) -> Callable[[FTPConfig], MockFTPSession]:
    """Connect factory for --mock: ignores credentials, roots sessions at the fixture dir."""
    root_path = Path(root)

    def _open(_config: FTPConfig) -> MockFTPSession:
        if not root_path.is_dir():
            raise _ftp_perm(f"550 mock root not found: {root_path}")
        return MockFTPSession(root_path)

    return _open
