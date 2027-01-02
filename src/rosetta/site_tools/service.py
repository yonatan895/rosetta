# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The runner: a small server that lists a site's tools and runs their code, each time in a process of its own (ADR-0036).

    GET  /healthz    200 as soon as it listens, whatever the tools are like
    GET  /v1/tools   {contract, release, walls, tools: [form and version], left_out: [{tool, why}], paused: [{tool, why, last, seconds}]}
    POST /v1/run     {tool, version, arguments, made: [{read, arguments, answer}], now}: an outcome (runs.py), {stopped} or {code}
    POST /v1/judge   {folder, files: the three in base64}: runs.judge, with `release` and, where it passed, its `receipt`
    POST /v1/draft   {folder, files: the first two in base64}: {tool, problems}; with {arguments, made, now} an outcome as of /v1/run

`python3 -m rosetta.site_tools.service FOLDER RELEASE [PORT]`. FOLDER holds NAME.tool.yaml, NAME.tool.py and NAME.receipt of each
tool. This process compares and passes on the bytes of the first two and never parses them. A log line has names, sizes, times and
codes, never an argument, a read or a text. `python3 -m rosetta.site_tools.service ask tools|judge|agent` asks the runner of this pod, or
the one that SITE_TOOLS_URL names: the bastion runs it with exec, so the runner needs no other way in."""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import os
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar, Final

from rosetta.site_tools import contract, runs

PORT: Final = 8090
BODY_MAX: Final = 12 << 20  # twelve reads of 256 KB, as JSON: more when it is written with an escape for each letter that is not ASCII
QUICK_PLACES, SLOW_PLACES = 2, 1  # processes of calls at one time, child.MEMORY_MAX each; judging has one more
QUICK_S = 1.0  # by the clock, for a run in a quick place
HALF_S = 600.0
STOPS_MAX, STOPS_WITHIN_S, PAUSE_S = 3, 600.0, 900.0
WAIT_S = 12.0  # for a place: longer than any run
BODIES_MAX = 3 * BODY_MAX  # of all requests at one time: one holds up to six times its size of memory
LOOKS_OUT_EVERY_S = 900.0
DRAFTS_MAX = 8  # of which the forms and the pauses are remembered
FILE_ENDS: Final = (".tool.yaml", ".tool.py", ".receipt")


def log(what: str, **values: object) -> None:
    with contextlib.suppress(OSError, ValueError):
        print(json.dumps({"event": what, **values}), file=sys.stderr, flush=True)


class Refused(Exception):
    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status, self.code = status, code


@dataclass(eq=False)
class Ticket:
    """One run that wants a place, or has one."""

    version: str
    slow: bool
    began: float = 0.0


class Places:
    """Which run may start next, so that no tool can keep the others from running (ADR-0036, "Tools that hang").

    A run is a pure function of what it is given, so it can be stopped and begun again: in a quick place it has QUICK_S, whatever it
    does. One that needs more begins again in the slow place, and its version goes there at once until its runs are short. Next in a quick
    place is the version whose runs are shortest, so that long ones wait for short ones and never the other way round. Next in the slow place
    is the version that lately had it for the least time, so that each has its share. A version of which STOPS_MAX runs had to be
    stopped is paused. Nothing here is counted before the tool's own code runs: that is for runs.Stopped to say."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock, self.changed = clock, threading.Condition()
        self._waiting: list[Ticket] = []
        self._running: list[Ticket] = []
        self._takes: dict[str, float] = {}  # by version: how long a run of it can be, from those it lately had
        self._had: dict[str, tuple[float, float]] = {}  # the seconds that it had the slow place, halved every HALF_S, and when that was so
        self._stops: dict[str, list[tuple[float, str]]] = {}  # when, and what happened
        self._until: dict[str, float] = {}

    def paused(self, version: str) -> tuple[float, str]:
        """The seconds left of its pause (0: none) and why its last run was stopped."""
        left = max(0.0, self._until.get(version, 0.0) - self.clock())
        return left, runs.STOPPED[self._stops[version][-1][1]] if left else ""

    def ask(self, version: str, slow: bool = False) -> Ticket:
        ticket = Ticket(version, slow or self._takes.get(version, 0.0) >= QUICK_S)
        self._waiting.append(ticket)
        return ticket

    def _had_lately(self, version: str) -> float:
        seconds, then = self._had.get(version, (0.0, 0.0))
        return float(seconds * 0.5 ** ((self.clock() - then) / HALF_S))

    def _rank(self, ticket: Ticket) -> float:
        if ticket.slow:
            return self._had_lately(ticket.version)
        unknown = QUICK_S if any(one.version == ticket.version for one in self._running) else 0.0  # one run shows how long they are
        return self._takes.get(ticket.version, unknown)

    def begin(self, ticket: Ticket) -> bool:
        """Gives it a place if it is next and one is free."""
        if sum(one.slow is ticket.slow for one in self._running) >= (SLOW_PLACES if ticket.slow else QUICK_PLACES):
            return False
        if min((one for one in self._waiting if one.slow is ticket.slow), key=self._rank) is not ticket:
            return False
        self._waiting.remove(ticket)
        self._running.append(ticket)
        ticket.began = self.clock()
        return True

    def leave(self, ticket: Ticket) -> None:
        self._waiting.remove(ticket)

    def end(self, ticket: Ticket, stopped: str = "") -> None:
        """The place is free again; `stopped`: the code of runs.Stopped, if the tool had to be."""
        self._running.remove(ticket)
        now, version = self.clock(), ticket.version
        took = now - ticket.began
        before = self._takes.get(version, took)
        self._takes[version] = max(took, before + (took - before) / 8)  # many begin with short ones that only ask for reads
        if ticket.slow:
            self._had[version] = (self._had_lately(version) + took, now)
        if stopped and (ticket.slow or stopped != "time"):
            stops = self._stops.setdefault(version, [])
            stops.append((now, stopped))
            del stops[:-STOPS_MAX]
            if len(stops) == STOPS_MAX and now - stops[0][0] <= STOPS_WITHIN_S:
                self._until[version] = now + PAUSE_S

    @contextlib.contextmanager
    def _one(self, version: str, slow: bool) -> Iterator[Ticket]:
        with self.changed:
            ticket = self.ask(version, slow)
            began = self.changed.wait_for(lambda: self.paused(version)[0] or self.begin(ticket), WAIT_S)
            if ticket in self._waiting:
                self.leave(ticket)
                self.changed.notify_all()
                raise runs.Stopped("paused") if began else Refused(503, "busy")
            self.changed.notify_all()
        stopped = ""
        try:
            yield ticket
        except runs.Stopped as error:
            stopped = "" if error.code == "outside" else error.code
            raise
        finally:
            with self.changed:
                self.end(ticket, stopped)
                self.changed.notify_all()

    def turn(self, version: str, act: Callable[[float], dict[str, Any]]) -> dict[str, Any]:
        """act(seconds) in a quick place, and again in the slow one if it needs longer (0: as long as a run has)."""
        slow = False
        while True:
            try:
                with self._one(version, slow) as ticket:
                    return act(0.0 if ticket.slow else QUICK_S)
            except runs.Stopped as stopped:
                if slow or stopped.code not in ("time", "outside") or ticket.slow:
                    raise
                slow = True

    def keep(self, versions: set[str]) -> None:
        """Forgets the versions that are gone."""
        with self.changed:
            there = versions | {one.version for one in (*self._waiting, *self._running)}
            known: dict[str, Any]
            for known in (self._takes, self._had, self._stops, self._until):
                for version in [one for one in known if one not in there]:
                    del known[version]


class Bodies:
    """How much of requests is in memory at one time. A request waits for room before its body is read."""

    def __init__(self, most: int = BODIES_MAX) -> None:
        self._free, self._changed = most, threading.Condition()

    @contextlib.contextmanager
    def room(self, size: int) -> Iterator[None]:
        with self._changed:
            if not self._changed.wait_for(lambda: self._free >= size, WAIT_S):
                raise Refused(503, "busy")
            self._free -= size
        try:
            yield
        finally:
            with self._changed:
                self._free += size
                self._changed.notify_all()


def ways_out() -> list[str]:
    """What this pod reaches, though its network policy lets it reach nothing. No tool can use it: its process has no socket."""
    places = {"the cluster's API server": (os.environ.get("KUBERNETES_SERVICE_HOST", ""), os.environ.get("KUBERNETES_SERVICE_PORT", "443"))}
    with contextlib.suppress(OSError):
        for line in Path("/etc/resolv.conf").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.split()[:1] == ["nameserver"] and len(line.split()) > 1:
                places["the name server"] = (line.split()[1], "53")
    reached = []
    for name, (host, port) in places.items():
        if host and port.isdigit():
            try:
                socket.create_connection((host, int(port)), 3).close()
            except ConnectionRefusedError:  # an answer too
                pass
            except OSError:
                continue
            reached.append(name)
    return reached


class Runner:
    def __init__(self, folder: Path, release: str) -> None:
        self.folder, self.release = folder, release
        self.no_walls = runs.walls()  # why code cannot be shut in, "" where it can
        self.ways_out: list[str] | None = None  # None: not looked yet
        self._forms: dict[tuple[str, str], dict[str, Any]] = {}  # by name and digest: the good ones of the tools that are there now
        self._drafts: dict[str, dict[str, Any]] = {}  # by `_draft_key`: the good forms of the last ones, the oldest first
        self._lock = threading.Lock()
        self._places, self._judging = Places(), threading.Lock()
        log("start", release=release, walls=not self.no_walls, why=self.no_walls)

    def look_out(self) -> None:
        """Again and again, for as long as the process runs. A policy can begin to act some seconds after the pod, or cease to."""
        while True:
            time.sleep(60 if self.ways_out is None or self.ways_out else LOOKS_OUT_EVERY_S)
            now = ways_out()
            if now != self.ways_out:
                log("ways_out", reached=now)
            self.ways_out = now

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
                found = self._places.turn(digest, lambda seconds: runs.look(files[:2], name, seconds or runs.SECONDS["run"]))
            except runs.Stopped as stopped:
                return str(stopped), {}
            if found["problems"]:  # not kept: a machine too busy to read it in time is no fault of the tool
                return str(contract.Problem(*found["problems"][0])), {}
            with self._lock:
                self._forms[name, digest] = found
        return "", {**found["tool"], "version": contract.version(digest)}

    def tools(self) -> dict[str, Any]:
        self.no_walls = self.no_walls and runs.walls()  # a machine that was too busy at the start is asked again
        offered, left_out, paused = [], [], []
        live = {} if self.no_walls else self._live()
        for place, (name, files) in enumerate(live.items()):
            why, form = (f"a site has at most {contract.TOOLS_MAX} tools", {}) if place >= contract.TOOLS_MAX else self._why_not(name, files)
            if why:
                left_out.append({"tool": name, "why": why})
            else:
                offered.append(form)
                left, last = self._places.paused(contract.digest(files[0], files[1]))
                if left:
                    paused.append({"tool": name, "why": runs.STOPPED["paused"], "last": last, "seconds": round(left)})
        self._places.keep({contract.digest(files[0], files[1]) for files in live.values()} | set(self._drafts))
        with self._lock:
            there = {(name, contract.digest(files[0], files[1])) for name, files in live.items()}
            self._forms = {key: form for key, form in self._forms.items() if key in there}
        return {"contract": contract.CONTRACT, "release": self.release, "walls": not self.no_walls, "why": self.no_walls,
                "tools": offered, "left_out": left_out, "paused": paused, "ways_out": self.ways_out}

    def run(self, asked: Mapping[str, Any]) -> dict[str, Any]:
        if self.no_walls:
            raise Refused(503, "no_walls")
        name, wanted = asked.get("tool"), asked.get("version")
        files = self._live().get(name) if isinstance(name, str) else None
        if files is None:
            raise Refused(404, "not_offered")
        assert isinstance(name, str)
        why, form = self._why_not(name, files)
        if why:
            raise Refused(404, "not_offered")
        if form["version"] != wanted:
            raise Refused(409, "other_version")
        return self._outcome(contract.digest(files[0], files[1]), files[1], form, asked)

    def draft(self, asked: Mapping[str, Any]) -> dict[str, Any]:
        """The form of a draft, or one run of it. It is in no list and leaves nothing but its form and its pause, in memory. It never
        shares a pause or a place in the queue with a live tool, not even with one of the same bytes."""
        if self.no_walls:
            raise Refused(503, "no_walls")
        name, files = self._sent(asked, 2)
        key = "draft " + name + contract.digest(files[0], files[1])
        with self._lock:
            form = self._drafts.get(key)
        if form is None:
            try:
                found = self._places.turn(key, lambda seconds: runs.look(files, name, seconds or runs.SECONDS["run"]))
            except runs.Stopped as stopped:
                if stopped.code == "outside":
                    raise Refused(503, "busy") from None
                return {"tool": {}, "problems": [["the files", 0, f"they cannot be read: {stopped}"]]}
            if found["problems"]:
                return {"tool": {}, "problems": found["problems"]}
            form = {**found["tool"], "version": contract.version(contract.digest(files[0], files[1]))}
            with self._lock:
                self._drafts[key] = form
                for old in list(self._drafts)[:-DRAFTS_MAX]:
                    del self._drafts[old]
        return self._outcome(key, files[1], form, asked) if "arguments" in asked else {"tool": form, "problems": []}

    def _outcome(self, key: str, tool_py: bytes, form: Mapping[str, Any], asked: Mapping[str, Any]) -> dict[str, Any]:
        """One run of a tool whose form is known, in the places that `key` has."""
        name, given, now = form["name"], asked.get("arguments"), asked.get("now")
        made: dict[str, Any] = {}
        reads = asked.get("made")
        if not isinstance(reads, list) or len(reads) > contract.reads_max(form["reads"]) or contract.time_of(now) is None or contract.arguments_problem(form, given):
            raise Refused(400, "invalid_request")
        for one in reads:
            if (not isinstance(one, dict) or one.get("read") not in form["reads"] or contract.request_problem(one["read"], one.get("arguments"))
                    or contract.answer_problem(one["read"], one.get("answer")) or contract.key_of(one["read"], one["arguments"]) in made
                    or len(json.dumps(one["answer"], ensure_ascii=False)) > contract.ANSWER_MAX):
                raise Refused(400, "invalid_request")
            made[contract.key_of(one["read"], one["arguments"])] = one["answer"]
        began = time.monotonic()
        try:
            out = self._places.turn(key, lambda seconds: runs.run(tool_py, form, given or {}, made, str(now), seconds))
        except runs.Stopped as stopped:
            out = {"stopped": stopped.code}
        log("run", tool=name, version=form["version"], outcome=next(iter(out)), code=out.get("stopped", ""), made=len(made), ms=round(1000 * (time.monotonic() - began)))
        return out

    @staticmethod
    def _sent(asked: Mapping[str, Any], many: int) -> tuple[str, list[bytes]]:
        """The name of a folder and its files, as a request has them."""
        folder, files = asked.get("folder"), asked.get("files")
        if not isinstance(folder, str) or not contract.NAME.fullmatch(folder) or not isinstance(files, list) or len(files) != many:
            raise Refused(400, "invalid_request")
        try:
            return folder, [base64.b64decode(one, validate=True) for one in files]
        except (binascii.Error, TypeError, ValueError):
            raise Refused(400, "invalid_request") from None

    def judge(self, asked: Mapping[str, Any]) -> dict[str, Any]:
        self.no_walls = self.no_walls and runs.walls()
        if self.no_walls:
            raise Refused(503, "no_walls")
        folder, data = self._sent(asked, len(contract.FILES))
        if not self._judging.acquire(timeout=WAIT_S):
            raise Refused(503, "busy")
        try:
            verdict = runs.judge(data, folder)
        except runs.Stopped:
            raise Refused(503, "outside") from None
        finally:
            self._judging.release()
        log("judge", tool=folder, version=contract.version(verdict["digest"]), passed=verdict["passed"], cases=len(verdict["cases"]), problems=len(verdict["problems"]))
        return {**verdict, "release": self.release, "receipt": contract.receipt(verdict["digest"], self.release).decode() if verdict["passed"] else ""}


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version, protocol_version, timeout = "site-tools", "", "HTTP/1.1", 60
    runner: ClassVar[Runner]
    bodies: ClassVar[Bodies]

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

    def _size(self) -> int:
        size = self.headers.get("Content-Length", "")
        if not size.isascii() or not size.isdigit() or int(size) > BODY_MAX:
            raise Refused(413, "too_large")
        return int(size)

    def _asked(self, size: int) -> dict[str, Any]:
        try:
            body = json.loads(self.rfile.read(size))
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
            elif not get and self.path in ("/v1/run", "/v1/judge", "/v1/draft"):
                with self.bodies.room(size := self._size()):
                    said = getattr(self.runner, self.path.rpartition("/")[2])(self._asked(size))
                self._say(200, said)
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
    handler = type("Bound", (Handler,), {"runner": Runner(folder, release), "bodies": Bodies()})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def ask(what: str, body: bytes) -> int:
    """Asks the runner and prints its answer; a judging takes up to two minutes. For whoever runs it in a pod with exec."""
    path, seconds = ("/v1/judge", runs.JUDGE_S + runs.SECONDS["read"] + 30) if what == "judge" else ("/v1/tools", 60.0)
    url = os.environ.get("SITE_TOOLS_URL") or f"http://127.0.0.1:{PORT}"
    done = threading.Event()

    def still_here() -> None:  # a blank in front of the JSON: what stands between here and the bastion closes a silent connection
        while not done.wait(10):
            sys.stdout.write(" ")
            sys.stdout.flush()
    threading.Thread(target=still_here, daemon=True).start()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(urllib.request.Request(url + path, data=body or None, headers={"Content-Type": "application/json"}), timeout=seconds) as reply:
            said = reply.read()
    except urllib.error.HTTPError as error:
        said = error.read()
    except OSError:
        said = b'{"code": "away"}'
    done.set()
    if what == "agent":  # in the agent's pod: also which reads its settings offer
        from rosetta.config import Settings
        from rosetta.tool_names import for_site_tools
        settings = Settings()
        said = json.dumps({"runner": json.loads(said), "reads": for_site_tools(settings.tool_research_tool_names()), "groups": settings.site_tool_groups}).encode()
    sys.stdout.write(said.decode() + "\n")
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["ask"]:
        return ask(argv[1], sys.stdin.buffer.read() if argv[1] == "judge" else b"")
    server = serve(Path(argv[0]), argv[1], int(argv[2]) if len(argv) > 2 else PORT)
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))  # the first process of a container has no default for it
    runner: Runner = server.RequestHandlerClass.runner  # type: ignore[attr-defined]
    threading.Thread(target=runner.look_out, daemon=True).start()
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
