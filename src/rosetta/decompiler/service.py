# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The decompiler service: POST /v1/c with a program as octets, JSON with C out (docs/decompiler.md).

One program at a time. Each gets a Java process of its own with a folder of its own; both are gone before the next
program begins. What is kept of a program is its result, in storage only and under the digest of its bytes, so that a
result is had only by whoever has the bytes. A log line holds sizes, times, codes and the first digits of a digest.

`python3 -m rosetta.decompiler.service prepare FILE FOLDER` lays a profile out for it, before it starts."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qsl

from rosetta.decompiler import profile
from rosetta.decompiler.engine import CODES, Engine, Home, Result

ROOT: Final = Path("/opt/decompiler")
BODY_MAX: Final = 8 << 20  # the largest member that the connector reads
KEPT_BYTES, KEPT_MOST, KEPT_S = 48 << 20, 32, 3600.0
SCRATCH_MAX: Final = 768 << 20
OWN_BYTES: Final = 450 << 20  # this process with bodies and results, and what an engine takes between two looks at it
WAIT_MAX_S: Final = 60
ANSWER_CHARS: Final = 400_000  # of one function in one answer; `from` asks for those behind them
MARKS_MAX: Final = 2000  # of one function
LIST_MAX: Final = 2000
BODIES: Final = 4  # requests with a program at one time
START_S: Final = 120.0  # an engine that is not ready by then never will be
STARTS: Final = 3  # that fail one after the other: then the pod has to be started anew
HEX = re.compile(r"[0-9A-Fa-f]{1,8}")
NUMBER = re.compile(r"[0-9]{1,20}")
AMODE = {"24": 0, "31": 2, "64": 1, "any": 3}
WHY: Final = {"timeout": "it takes longer than the limit", "too_large": "it needs more storage than it may take", "damaged": "the decompiler failed on it"}
NOT_REACHED: Final = {"timeout": "not reached within the limits of time and text", "too_large": "not reached, because the storage for one program was used up",
                      "damaged": "not reached, because the decompiler failed before"}


def log(what: str, **values: object) -> None:
    with contextlib.suppress(OSError, ValueError):  # nobody reads it any more: no reason to work out no program
        print(json.dumps({"event": what, **values}), file=sys.stderr, flush=True)


def headed(data: bytes, entry: int, amode: str) -> bytes:
    """A load module with a directory entry before it, which says where it is entered and in which mode."""
    user = bytes(15) + entry.to_bytes(3, "big") + bytes([0, AMODE[amode], 0, 0])
    one = b"\x40" * 8 + bytes(3) + bytes([len(user) // 2]) + user
    return b"ZOSPDS21" + (1).to_bytes(2, "big") + len(one).to_bytes(2, "big") + one + data


def checked(r: Result) -> int:
    return sum(v["state"] != "not_checked" for v in r.verdicts.values())


class Place:
    """What a request asks for: a function by its name, or the one that holds a byte. Nothing: the list alone."""

    def __init__(self, section: str = "", offset: int | None = None, function: str = "") -> None:
        self.section, self.offset, self.function = section, offset, function
        self.none = offset is None and not function

    def of(self, r: Result) -> int:
        """The number of the function, -1 when there is none."""
        if self.offset is None:
            return next((i for i, f in enumerate(r.functions) if f[0] == self.function), -1)
        start = 0 if not self.section else next((s for n, s, _ in r.sections if n == self.section), None)
        return -1 if start is None else next((i for i, (_, _, body) in enumerate(r.functions) if any(a <= start + self.offset < a + n for a, n in body)), -1)


class Service:
    """`budget_s`, `most`: the time and the storage that one program may take. `alone`: no other process belongs in this container."""

    tick = 0.25

    def __init__(self, home: Home, folder: Path, budget_s: float, most: int, names: dict[str, str], alone: bool) -> None:
        self.home, self.folder, self.budget_s, self.most, self.names, self.alone = home, folder, budget_s, most, names, alone
        self.changed = threading.Condition()
        self.kept: OrderedDict[str, tuple[float, Result]] = OrderedDict()
        self.now: Result | None = None
        self.asked: set[int] = set()  # functions of `now` that somebody wants
        self.first = Place()
        self.job: bytes | None = None
        self.engine: Engine | None = None
        self.ready = False
        self.failed = 0  # starts of an engine, since the last one that went well
        self.closing = False
        self.clean()
        self.worker = threading.Thread(target=self._work, daemon=True)
        self.worker.start()

    def close(self) -> None:
        with self.changed:
            self.closing = True
            if self.engine:
                self.engine.end()
            self.changed.notify_all()
        self.worker.join(20)

    # ---- the one worker

    def clean(self) -> None:
        """Between two programs nothing runs in this container but this process, and no folder is left."""
        if self.alone:
            for p in Path("/proc").iterdir():
                if p.name.isdigit() and int(p.name) != os.getpid():
                    with contextlib.suppress(OSError):
                        os.kill(int(p.name), signal.SIGKILL)
            with contextlib.suppress(ChildProcessError):
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass
        for left in self.folder.iterdir():
            shutil.rmtree(left, ignore_errors=True)

    def _start(self) -> bool:
        began = time.monotonic()
        self.engine = Engine(self.home, self.folder, warm=True)
        late = threading.Timer(START_S, self.engine.end)
        late.start()
        ready = next(self.engine.events(), {}).get("event") == "ready"
        late.cancel()
        with self.changed:
            self.ready = ready
            self.changed.notify_all()
        log("engine", ready=ready, seconds=round(time.monotonic() - began, 1))
        return ready

    def _work(self) -> None:
        try:
            while not self.closing:
                self._next()
        except Exception as e:  # noqa: BLE001 - no program's fault: /healthz tells it, and the pod is started anew
            log("failed", kind=type(e).__name__)

    def _next(self) -> None:
        if not self._start():
            assert self.engine
            self.engine.end()
            self.failed += 1
            if self.failed == STARTS:
                raise ChildProcessError
            if not self.closing:
                time.sleep(20 * self.tick)
            return
        self.failed = 0
        with self.changed:
            while not self.changed.wait_for(lambda: self.job is not None or self.closing, 100 * self.tick):
                self._drop()
            assert self.engine
            if self.closing or self.engine.dead():  # it died while nobody asked: no program's fault
                self.engine.end()
                return
            assert self.job is not None and self.now
            r, data, engine = self.now, self.job, self.engine
            self.job = None
        self._run(engine, r, data)

    def _run(self, engine: Engine, r: Result, data: bytes) -> None:
        began, stop = time.monotonic(), threading.Event()

        def failed(e: Exception) -> None:
            log("failed", kind=type(e).__name__)
            with self.changed:
                r.early, r.code = True, r.code or "damaged"

        def watch() -> None:
            try:
                while not stop.wait(self.tick) and not engine.dead():
                    engine.bound(self.most)
                    late, full = time.monotonic() - began > self.budget_s, engine.used() > SCRATCH_MAX
                    if late or full:
                        with self.changed:
                            r.code = r.code or ("timeout" if late else "too_large")
                        engine.end()
                        return
            except Exception as e:  # noqa: BLE001 - no program goes on without its limits
                failed(e)
                engine.end()
        threading.Thread(target=watch, daemon=True).start()
        engine.send(data)
        del data
        try:
            for e in engine.events():
                with self.changed:
                    if r.heard(e):
                        break
                    if e.get("event") == "functions":
                        i = -1 if self.first.none else self.first.of(r)
                        self.asked.add(i)
                        engine.ask(i)
                    self.changed.notify_all()
            else:
                fate = engine.fate()
                with self.changed:
                    r.early, r.code = True, r.code or ("" if r.left else fate)
        except Exception as e:  # noqa: BLE001 - an engine that a program has taken over can say anything: it costs this program alone
            failed(e)
        stop.set()
        engine.end()
        if self.alone:
            self.clean()
        with self.changed:
            r.over, r.phase = True, "done"
            self.now, self.engine, self.ready = None, None, False
            self._keep(r)
            self.changed.notify_all()
        log("program", digest=r.key[:12], bytes=r.size, code=r.code or "ok", functions=len(r.functions), texts=len(r.texts), checked=checked(r), seconds=round(time.monotonic() - began, 1))

    def _keep(self, r: Result) -> None:
        self.kept.pop(r.key, None)
        self.kept[r.key] = time.monotonic(), r
        self._drop()

    def _drop(self) -> None:
        """What is over its time, and the oldest of what is too much; the newest stays however large it is. A function costs about 1 KB beside its text."""
        def much() -> bool:
            return len(self.kept) > KEPT_MOST or sum(k.bytes + 1000 * len(k.functions) for _, k in self.kept.values()) > KEPT_BYTES
        old = time.monotonic() - KEPT_S
        while self.kept and (next(iter(self.kept.values()))[0] < old or len(self.kept) > 1 and much()):
            self.kept.popitem(last=False)

    # ---- questions

    def _idle(self) -> bool:
        """The program in work has given all that anybody asked for: the rest may be left for another program."""
        r = self.now
        return r is not None and r.waiting == 0 and bool(r.functions) and all(i < 0 or i in r.verdicts or i in r.missing for i in self.asked)

    @staticmethod
    def _enough(r: Result, place: Place) -> bool:
        """What is kept of a program answers this question; else it is taken up again, this function first."""
        if not r.functions:
            return True
        if place.none:
            return not r.left
        i = place.of(r)
        return i < 0 or i in r.verdicts or i in r.missing or i in r.texts and not r.left

    def _begin(self, key: str, data: bytes, place: Place, until: float) -> Result | None:
        while self.now is not None and (self.now.key != key or self.now.left):  # one that makes room gives nothing more: it is taken up again
            if self._idle() and self.engine:
                self.now.left = True
                self.engine.end()
            left = until - time.monotonic()
            if not self.changed.wait(max(0.0, min(1.0, left))) and left <= 0:
                return None
        if self.now is None:
            self.now, self.job, self.first, self.asked = Result(key, len(data)), data, place, set()
            self.changed.notify_all()
        return self.now

    def answer(self, data: bytes, place: Place, wait: float, assumed: bool = False, begin: int = 0) -> tuple[int, dict[str, Any]]:
        key, until = hashlib.sha256(data).hexdigest(), time.monotonic() + wait
        with self.changed:
            r: Result | None = self.kept.get(key, (0.0, None))[1]
            if r is None or not self._enough(r, place):
                r = self._begin(key, data, place, until)
            del data
            if r is None:
                return self.refused("busy")
            r.waiting += 1
            try:
                while True:
                    late = time.monotonic() >= until
                    if r.functions:
                        i = -1 if place.none else place.of(r)
                        if place.none and (late or r.over or len(r.texts) == len(r.functions)):
                            return self.listed(r, None, assumed)
                        if i < 0 and not place.none:
                            return self.refused(r.lost or "not_found")
                        if i in r.missing:
                            return self.refused(r.missing[i])
                        if i in r.texts and (late or r.over or i in r.verdicts):
                            return self.listed(r, i, assumed, begin)
                        if i >= 0 and r is self.now and self.engine and i not in self.asked:
                            self.asked.add(i)
                            self.engine.ask(i)
                    if r.over:
                        return self.refused(r.code or "timeout")
                    if late:
                        return 202, {"state": "running", "phase": r.phase, "seconds": int(time.monotonic() - r.began), **self.names}
                    self.changed.wait(max(0.0, min(1.0, until - time.monotonic())))
            finally:
                r.waiting -= 1

    def refused(self, code: str) -> tuple[int, dict[str, Any]]:
        return CODES[code], {"error": code, **self.names}

    def one(self, r: Result, i: int, text: bool, begin: int = 0) -> dict[str, Any]:
        (name, at, body), marks = r.functions[i], r.marks(i)
        why = f"no text: {WHY[r.missing[i]]}" if i in r.missing else "running" if not r.over else "another program was next" if r.left else NOT_REACHED.get(r.code, NOT_REACHED["timeout"])
        v = r.verdicts.get(i) or {"state": "not_checked", "why": why, "line": -1, "inputs": 0, "lines": [0, 0]}
        out = {"name": name, "section": next((n for n, s, size in r.sections if s <= at < s + size), ""), "offset": f"{at:X}", "length": max(a + n for a, n in body) - at,
               "verdict": v["state"], "why": v["why"], "line": v["line"], "inputs": v["inputs"], "lines": v["lines"], "marks": marks[:MARKS_MAX] if text else len(marks)}
        if not text:
            return out
        whole = r.texts[i] or ""
        return {**out, "text": whole[begin:begin + ANSWER_CHARS], "from": begin, "chars": len(whole), "marks_total": len(marks), "same_name": sum(f[0] == name for f in r.functions)}

    def listed(self, r: Result, i: int | None, assumed: bool, begin: int = 0) -> tuple[int, dict[str, Any]]:
        order = sorted(range(len(r.functions)), key=lambda k: r.functions[k][1])
        return 200, {"language": "C", "compiler": r.compiled, "base": f"{r.base:X}", "mode_assumed": assumed, "gaps": r.gaps, "functions_total": len(order), "functions": [self.one(r, k, False) for k in order[:LIST_MAX]],
                     "function": None if i is None else self.one(r, i, True, begin), "truncated": len(order) > LIST_MAX or r.lost != "" or i is not None and len(r.texts[i] or "") > begin + ANSWER_CHARS,
                     "checked": checked(r), "state": "done" if r.over else "running", **self.names}


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version, protocol_version, timeout = "decompiler", "", "HTTP/1.1", 120
    service: Service
    token: bytes
    bodies = threading.BoundedSemaphore(BODIES)

    def log_message(self, format: str, *args: object) -> None:  # the request line holds names of a program
        return

    def _say(self, status: int, body: dict[str, Any]) -> None:
        out = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Connection", "close")
        with contextlib.suppress(OSError):  # whoever asked has gone
            self.end_headers()
            self.wfile.write(out)
        self.close_connection = True

    def _refuse(self, status: int, error: str) -> None:
        """Then takes what still comes and drops it: closed with a body unread, a connection breaks, and the answer is lost."""
        log("request", status=status, code=error)
        self._say(status, {"error": error})
        self.connection.settimeout(5)
        left, until = 4 * BODY_MAX, time.monotonic() + 10
        with contextlib.suppress(OSError):
            while left > 0 and time.monotonic() < until and (got := self.rfile.read1(1 << 16)):
                left -= len(got)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            alive = self.service.worker.is_alive()
            self._say(200 if alive else 503, {"status": "ok" if alive else "failed"})
        elif self.path == "/readyz":
            s = self.service
            ok = s.worker.is_alive() and (s.ready or s.now is not None)
            self._say(200 if ok else 503, {"ready": ok, **s.names})
        else:
            self._say(404, {"error": "no_such_path"})

    def do_POST(self) -> None:
        began, (path, _, query) = time.monotonic(), self.path.partition("?")
        if path != "/v1/c":
            return self._refuse(404, "no_such_path")
        if not hmac.compare_digest((self.headers.get("Authorization") or "").encode(), b"Bearer " + self.token):
            return self._refuse(401, "unauthorized")
        size = self.headers.get("Content-Length") or ""
        if not NUMBER.fullmatch(size) or self.headers.get("Transfer-Encoding"):
            return self._refuse(411, "length_required")
        if int(size) > BODY_MAX:
            return self._refuse(413, "too_large")
        try:
            q = dict(parse_qsl(query, keep_blank_values=True, max_num_fields=8))
        except ValueError:
            q = {"": ""}
        offset, wait, entry, amode, begin = (q.pop(n, "") for n in ("offset", "wait", "entry", "amode", "from"))
        place = Place(q.pop("section", ""), int(offset, 16) if HEX.fullmatch(offset) else None, q.pop("function", ""))
        if q or bool(place.function and offset or place.section and not offset) or begin and (place.none or not HEX.fullmatch(begin)) or not all(not x or HEX.fullmatch(x) and int(x, 16) < 1 << 24 for x in (offset, entry)) or amode and amode not in AMODE or wait and not (NUMBER.fullmatch(wait) and int(wait) <= WAIT_MAX_S) or max(len(place.section), len(place.function)) > 200:
            return self._refuse(400, "bad_request")
        if not self.bodies.acquire(blocking=False):
            return self._refuse(503, "busy")
        try:
            data = self.rfile.read(int(size))
            if len(data) != int(size):
                return None
            module = data[:1] == b"\x20"  # a load module does not say where it is entered nor in which mode
            if module and (entry or amode):
                data = headed(data, int(entry or "0", 16), amode or "31")
            status, body = self.service.answer(data, place, int(wait or 0), module and not amode, int(begin or "0", 16))
        finally:
            self.bodies.release()
        self._say(status, body)
        log("request", status=status, code=body.get("error", body.get("state", "ok")), bytes=int(size), seconds=round(time.monotonic() - began, 2))
        return None


class Server(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:  # the words of an error can come from a program
        log("failed", kind=type(sys.exception()).__name__)


def chosen(where: Path, engine: str) -> dict[str, Any]:
    """The one profile that the settings name, else the one of the image."""
    wanted = os.environ.get("DECOMPILER_PROFILE_DIGEST", "")
    if where != ROOT / "profile/profile.json" and not wanted:
        raise profile.Refused("digest: the settings name none, so this may be any profile")
    p = profile.read(where.read_bytes())
    profile.usable(p, engine, wanted or None)
    return p


def room(cgroup: Path = Path("/sys/fs/cgroup")) -> tuple[int, int]:
    """Bytes for the engine and CPUs, from the limits of the container; those of the chart where it has none."""
    def of(name: str) -> list[str]:
        try:
            return (cgroup / name).read_text().split()
        except OSError:
            return ["max"]
    storage, cpu = of("memory.max"), of("cpu.max")
    most = int(storage[0]) if storage[0].isdigit() else 3 << 30
    return most - OWN_BYTES, max(1, round(int(cpu[0]) / int(cpu[1]))) if cpu[0].isdigit() else 2


def prepare(given: Path, folder: Path) -> None:
    p = chosen(given, (ROOT / "ENGINE").read_text().strip())
    module = folder / "s390x"
    if Home(ROOT, module, folder / "none").lay(p["files"]):
        raise profile.Refused("files: the add-on does not take them")
    profile.built(p, module)
    (folder / "profile.json").write_bytes(given.read_bytes())


def main(argv: list[str]) -> int:
    env, engine = os.environ, (ROOT / "ENGINE").read_text().strip()
    given = env.get("DECOMPILER_PROFILE_DIR", "")
    where = Path(given) if given else ROOT / "profile"
    try:
        if argv[:1] == ["prepare"]:
            prepare(Path(argv[1]), Path(argv[2]))
            log("prepared", engine=engine[:16])
            return 0
        p = chosen(where / "profile.json", engine)
        profile.built(p, where / "s390x")
    except (profile.Refused, OSError) as no:
        log("refused", why=str(no) if isinstance(no, profile.Refused) else "the profile cannot be read")
        return 1
    token = Path(env.get("DECOMPILER_TOKEN_FILE", "/run/secrets/decompiler/token")).read_bytes().strip()
    if len(token) < 16:
        log("refused", why="the token has fewer than 16 characters")
        return 1
    folder = Path(env.get("DECOMPILER_SCRATCH", "/tmp/decompiler"))
    folder.mkdir(mode=0o700, exist_ok=True)
    settings = folder.parent / "decompiler-settings"
    settings.write_text(profile.lines(p))
    most, cpus = room()
    home = Home(ROOT, where / "s390x", settings, heap_mb=min(1000, most * 2 // 5 >> 20), threads=min(cpus, 4))
    Handler.token = token
    limit = profile.limits(p)
    Handler.service = Service(home, folder, limit["program_s"] + 2 * limit["function_s"] + 60, most, {"engine": engine[:16], "profile": f"{p['version']} {p['digest'][:16]}"}, alone=os.getpid() == 1)
    log("start", engine=engine[:16], profile=p["digest"][:16], version=p["version"])
    server = Server(("", int(env.get("DECOMPILER_PORT", "8080"))), Handler)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    server.serve_forever()
    Handler.service.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
