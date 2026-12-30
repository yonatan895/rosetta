# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The runner: a small server that lists a site's tools and runs their code, each time in a process of its own (ADR-0036).

    GET  /healthz    200 as soon as it listens, whatever the tools are like
    GET  /v1/tools   {contract, release, walls, tools: [form and version], left_out: [{tool, why}], paused: [{tool, why, last, seconds}]}
    POST /v1/run     {tool, version, arguments, made: [{read, arguments, answer}], now}: an outcome (runs.py), {stopped} or {code}
    POST /v1/judge   {folder, files: the three in base64}: runs.judge

`python3 -m rosetta.site_tools.service FOLDER RELEASE [PORT]`. FOLDER holds NAME.tool.yaml, NAME.tool.py and NAME.receipt of each
tool. This process compares and passes on the bytes of the first two and never parses them. A log line has names, sizes, times and
codes, never an argument, a read or a text."""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar, Final

from rosetta.site_tools import contract, runs

PORT: Final = 8090
BODY_MAX: Final = 12 << 20  # twelve reads of 256 KB, as JSON
PLACES: Final = 3  # processes of calls at one time, 256 MiB each; judging has one more
LONG_S: Final = 3.0  # a run that holds its place longer counts as one that was stopped
STOPS_MAX, STOPS_WITHIN_S, PAUSE_S = 3, 600.0, 900.0
WAIT_S = 5.0  # for a place
FILE_ENDS: Final = (".tool.yaml", ".tool.py", ".receipt")


def log(what: str, **values: object) -> None:
    with contextlib.suppress(OSError, ValueError):
        print(json.dumps({"event": what, **values}), file=sys.stderr, flush=True)


class Refused(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status, self.code = status, code


class Places:
    """Who may start a process, so that tools that hang delay the others for a time that is known (ADR-0036).

    A version has at most PLACES - 1. From its first run that was stopped or took long, it shares one place with all others like it,
    as long as it is there: a run that ends well takes nothing back, for each call begins with one that only asks for reads. After
    STOPS_MAX such runs it is paused. So before that each version brings two runs of 10 s at most that can take the others' places."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock, self._free = clock, threading.Condition()
        self._busy: list[str] = []
        self._stops: dict[str, list[tuple[float, str]]] = {}  # by version: when, and what happened
        self._until: dict[str, float] = {}

    def paused(self, version: str) -> tuple[float, str]:
        """The seconds left of its pause (0: none) and what its last such run did."""
        left = max(0.0, self._until.get(version, 0.0) - self._clock())
        return left, self._stops[version][-1][1] if left else ""

    def _is_free(self, version: str) -> bool:
        if len(self._busy) >= PLACES:
            return False
        if version in self._stops:
            return not any(one in self._stops for one in self._busy)
        return self._busy.count(version) < PLACES - 1

    @contextlib.contextmanager
    def one(self, version: str) -> Iterator[None]:
        with self._free:
            if not self._free.wait_for(lambda: self.paused(version)[0] or self._is_free(version), WAIT_S):
                raise Refused(503, "busy")
            if self.paused(version)[0]:
                raise runs.Stopped("paused")
            self._busy.append(version)
        began, why = self._clock(), ""
        try:
            yield
        except runs.Stopped as stopped:
            why = str(stopped)
            raise
        finally:
            with self._free:
                now = self._clock()
                if now - began > LONG_S:
                    why = why or f"it took over {LONG_S:g} seconds"
                if why:
                    stops = self._stops.setdefault(version, [])
                    stops.append((now, why))
                    del stops[:-STOPS_MAX]
                    if len(stops) == STOPS_MAX and now - stops[0][0] <= STOPS_WITHIN_S:
                        self._until[version] = now + PAUSE_S
                self._busy.remove(version)
                self._free.notify_all()

    def keep(self, versions: set[str]) -> None:
        """Forgets the versions that are gone."""
        with self._free:
            for known in (self._stops, self._until):
                for version in [one for one in known if one not in versions and one not in self._busy]:
                    del known[version]


class Runner:
    def __init__(self, folder: Path, release: str) -> None:
        self.folder, self.release = folder, release
        self.walls = runs.walls_hold()
        self._forms: dict[tuple[str, str], dict[str, Any]] = {}  # by name and digest: the good ones of the tools that are there now
        self._lock = threading.Lock()
        self._places, self._judging = Places(), threading.Lock()
        log("start", release=release, walls=self.walls)

    def _live(self) -> dict[str, tuple[bytes, bytes, bytes]]:
        """The files of each tool, as they are now. One that is missing reads as empty, so its tool has no receipt that fits."""
        files: dict[str, list[bytes]] = {}
        for path in sorted(self.folder.iterdir()) if self.folder.is_dir() else ():
            for place, end in enumerate(FILE_ENDS):
                name = path.name.removesuffix(end)
                if name != path.name and contract.NAME.fullmatch(name):
                    with contextlib.suppress(OSError), path.open("rb") as stream:
                        files.setdefault(name, [b"", b"", b""])[place] = stream.read(contract.LIVE_BYTES + 1)
        return {name: (one[0], one[1], one[2]) for name, one in files.items()}

    def _why_not(self, name: str, files: tuple[bytes, bytes, bytes]) -> tuple[str, dict[str, Any]]:
        """Why a tool is not offered ("": it is), and its form."""
        digest = contract.digest(files[0], files[1])
        if files[2] != contract.receipt(digest, self.release):
            return "its cases did not pass in this release", {}
        with self._lock:
            found = self._forms.get((name, digest))
        if found is None:
            try:
                with self._places.one(digest):
                    found = runs.read(files[:2], name, runs.SECONDS["run"])
            except runs.Stopped as stopped:
                return str(stopped), {}
            if found["problems"]:  # not kept: a machine too busy to read it in time is no fault of the tool
                return str(contract.Problem(*found["problems"][0])), {}
            with self._lock:
                self._forms[name, digest] = found
        return "", {**found["tool"], "version": contract.version(digest)}

    def tools(self) -> dict[str, Any]:
        offered, left_out, paused = [], [], []
        live = self._live() if self.walls else {}
        for place, (name, files) in enumerate(live.items()):
            why, form = (f"a site has at most {contract.TOOLS_MAX} tools", {}) if place >= contract.TOOLS_MAX else self._why_not(name, files)
            if why:
                left_out.append({"tool": name, "why": why})
            else:
                offered.append(form)
                left, last = self._places.paused(contract.digest(files[0], files[1]))
                if left:
                    paused.append({"tool": name, "why": runs.STOPPED["paused"], "last": last, "seconds": round(left)})
        self._places.keep({contract.digest(files[0], files[1]) for files in live.values()})
        with self._lock:
            there = {(name, contract.digest(files[0], files[1])) for name, files in live.items()}
            self._forms = {key: form for key, form in self._forms.items() if key in there}
        return {"contract": contract.CONTRACT, "release": self.release, "walls": self.walls, "why": "" if self.walls else runs.NO_WALLS_TOLD,
                "tools": offered, "left_out": left_out, "paused": paused}

    def run(self, asked: Mapping[str, Any]) -> dict[str, Any]:
        if not self.walls:
            raise Refused(503, "no_walls")
        name, wanted, given, now = (asked.get(key) for key in ("tool", "version", "arguments", "now"))
        files = self._live().get(name) if isinstance(name, str) else None
        if files is None:
            raise Refused(404, "not_offered")
        assert isinstance(name, str)
        why, form = self._why_not(name, files)
        if why:
            raise Refused(404, "not_offered")
        if form["version"] != wanted:
            raise Refused(409, "other_version")
        made: dict[str, Any] = {}
        reads = asked.get("made")
        if not isinstance(reads, list) or len(reads) > contract.READS_MAX or not isinstance(now, str) or contract.arguments_problem(form, given):
            raise Refused(400, "invalid_request")
        for one in reads:
            if (not isinstance(one, dict) or one.get("read") not in form["reads"] or contract.request_problem(one["read"], one.get("arguments"))
                    or contract.answer_problem(one["read"], one.get("answer"))):
                raise Refused(400, "invalid_request")
            made[contract.key_of(one["read"], one["arguments"])] = one["answer"]
        began = time.monotonic()
        try:
            with self._places.one(contract.digest(files[0], files[1])):
                out = runs.run(files[1], form, given or {}, made, now)
        except runs.Stopped as stopped:
            out = {"stopped": stopped.code}
        log("run", tool=name, version=wanted, outcome=next(iter(out)), code=out.get("stopped", ""), made=len(made), ms=round(1000 * (time.monotonic() - began)))
        return out

    def judge(self, asked: Mapping[str, Any]) -> dict[str, Any]:
        if not self.walls:
            raise Refused(503, "no_walls")
        folder, files = asked.get("folder"), asked.get("files")
        if not isinstance(folder, str) or not contract.NAME.fullmatch(folder) or not isinstance(files, list) or len(files) != len(contract.FILES):
            raise Refused(400, "invalid_request")
        try:
            data = [base64.b64decode(one, validate=True) for one in files]
        except (binascii.Error, TypeError, ValueError):
            raise Refused(400, "invalid_request") from None
        if not self._judging.acquire(timeout=WAIT_S):
            raise Refused(503, "busy")
        try:
            verdict = runs.judge(data, folder)
        finally:
            self._judging.release()
        log("judge", tool=folder, version=contract.version(verdict["digest"]), passed=verdict["passed"], cases=len(verdict["cases"]), problems=len(verdict["problems"]))
        return verdict


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version, protocol_version, timeout = "site-tools", "", "HTTP/1.1", 60
    runner: ClassVar[Runner]

    def log_message(self, format: str, *args: object) -> None:        return

    def _say(self, status: int, body: Mapping[str, Any]) -> None:
        out = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Connection", "close")
        with contextlib.suppress(OSError):
            self.end_headers()
            self.wfile.write(out)
        self.close_connection = True

    def _asked(self) -> dict[str, Any]:
        size = self.headers.get("Content-Length", "")
        if not size.isascii() or not size.isdigit() or int(size) > BODY_MAX:
            raise Refused(413, "too_large")
        try:
            body = json.loads(self.rfile.read(int(size)))
        except (ValueError, RecursionError):
            raise Refused(400, "invalid_request") from None
        if not isinstance(body, dict):
            raise Refused(400, "invalid_request")
        return body

    def _answer(self, get: bool) -> None:
        try:
            if get and self.path == "/healthz":
                self._say(200, {"status": "ok"})
            elif get and self.path == "/v1/tools":
                self._say(200, self.runner.tools())
            elif not get and self.path in ("/v1/run", "/v1/judge"):
                self._say(200, getattr(self.runner, self.path.rpartition("/")[2])(self._asked()))
            else:
                raise Refused(404, "not_found")
        except Refused as refused:
            self._say(refused.status, {"code": refused.code})
        except runs.NoWalls:
            self._say(503, {"code": "no_walls"})
        except Exception as error:  # noqa: BLE001 - one request; the next one is answered
            log("failed", kind=type(error).__name__)
            self._say(500, {"code": "failed"})

    def do_GET(self) -> None:
        self._answer(True)

    def do_POST(self) -> None:
        self._answer(False)


def serve(folder: Path, release: str, port: int = PORT, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    """The server, listening and not yet running."""
    handler = type("Bound", (Handler,), {"runner": Runner(folder, release)})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


if __name__ == "__main__":
    serve(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else PORT).serve_forever()
