"""One small z/OS as data, and a z/OSMF stand-in that answers from it over TLS.

No real z/OSMF was ever asked. Each reply names its ground:
  BOOK   IBM's z/OSMF Programming Guide says so
  SEEN   the MIT-licensed project mvslovers/mvsmf wrote down a reply of a real z/OSMF in its documents; where
         that contradicts the book, `style` chooses
  GUESS  written down nowhere that we could read: the site check looks at it first
`style="book"` answers as the book says, `style="seen"` as was written down. A client must live with both.
The records are EBCDIC bytes, as on disk, and original test data."""

from __future__ import annotations

import base64
import codecs
import http.server
import io
import json
import re
import ssl
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field

from tests.java_classes import failing_class
from tests.load_modules import failing_program, load_module
from tests.program_objects import program_object

USER, PASSWORD = "READER", "s3cret-Pw"
CSRF = "X-CSRF-ZOSMF-HEADER"
LOGON = "/zosmf/services/authenticate"
NEVER = 10**9
CLASS_FILE, SECRET_FILE = "/u/pay/Pay$Run.class", "/u/pay/Secret.class"  # of z/OS UNIX, the second one is not for the reader
UNIX_DIR, KEYS_DIR = "/u/pay", "/u/pay/keys"
HEBREW = "\N{HEBREW LETTER SHIN}\N{HEBREW LETTER LAMED}\N{HEBREW LETTER VAV}\N{HEBREW LETTER FINAL MEM} 123"

# IBM-1047 from Python's cp037: the six characters that differ, and the two line controls as z/OS UNIX has them.
_SWAPS = {0xBA: chr(0xDD), 0xBB: chr(0xA8), 0xAD: "[", 0xBD: "]", 0x5F: "^", 0xB0: chr(0xAC), 0x15: chr(10), 0x25: chr(0x85)}
_TO_TEXT = "".join(_SWAPS.get(i, bytes([i]).decode("cp037")) for i in range(256))
_FROM_TEXT = codecs.charmap_build(_TO_TEXT)


def from_ebcdic(raw: bytes, page: str = "IBM-1047") -> str:
    if page == "IBM-1047":
        return codecs.charmap_decode(raw, "strict", _TO_TEXT)[0]
    # GUESS: SUB for what the page lacks.
    return codecs.decode(raw, page.replace("IBM-", "cp"), "replace").replace("\N{REPLACEMENT CHARACTER}", chr(0x1A))


def ebcdic(text: str, page: str = "IBM-1047") -> bytes:
    return codecs.charmap_encode(text, "strict", _FROM_TEXT)[0] if page == "IBM-1047" else text.encode(page.replace("IBM-", "cp"))


@dataclass
class UnixFile:
    """An entry of z/OS UNIX with its bytes as they are stored; a link has where it leads instead."""

    mode: str = "-rw-r-----"
    data: bytes = b""
    target: str = ""
    readable: bool = True  # by the bridge's user


def unix() -> dict[str, UnixFile]:
    return {
        UNIX_DIR: UnixFile("drwxr-x---"),
        f"{UNIX_DIR}/empty": UnixFile("drwxr-x---"),
        f"{UNIX_DIR}/utf8.txt": UnixFile(data="first\nsch\N{LATIN SMALL LETTER O WITH DIAERESIS}n\n".encode()),
        f"{UNIX_DIR}/host.txt": UnixFile(data=ebcdic("export A=[1]\necho ^\n")),
        f"{UNIX_DIR}/binary.txt": UnixFile(data=bytes(range(256))),
        f"{UNIX_DIR}/pipe.txt": UnixFile("prw-rw----"),
        f"{UNIX_DIR}/now.txt": UnixFile("lrwxrwxrwx", target="utf8.txt"),
        f"{UNIX_DIR}/here": UnixFile("lrwxrwxrwx", target="$SYSNAME/pay"),
        CLASS_FILE: UnixFile(data=failing_class()),
        SECRET_FILE: UnixFile("-rw-------", b"NOT FOR YOU", readable=False),
        # A directory that may be listed, with files that may not be read, and links to a directory that may not be listed.
        KEYS_DIR: UnixFile("drwxr-x---"),
        **{f"{KEYS_DIR}/k{n}": UnixFile("-rw-------", b"NOT FOR YOU", readable=False) for n in range(6)},
        **{f"{KEYS_DIR}/up{n}": UnixFile("lrwxrwxrwx", target="../../other") for n in range(6)},
        **{f"{KEYS_DIR}/sys{n}": UnixFile("lrwxrwxrwx", target="$SYSNAME/other") for n in range(6)},
        "/u/other": UnixFile("drwx------", readable=False),
    }


def unix_follow(path: str) -> str:
    """Where a path leads in the end; what $SYSNAME stands for, z/OS alone knows."""
    entry = unix().get(path)
    if entry is not None and entry.target.endswith("/other"):
        return "/u/other"
    return path if entry is None or not entry.target else UNIX_DIR if "$" in entry.target else f"{UNIX_DIR}/{entry.target}"


@dataclass
class Member:
    records: list[bytes] = field(default_factory=list)
    changed: tuple[str, str] | None = None  # date and time, or no statistics
    alias_of: str = ""  # of a load library


@dataclass
class DataSet:
    name: str
    dsorg: str = "PS"
    recfm: str = "FB"
    lrecl: int = 80
    blksize: int = 27920
    volume: str = "WRK001"
    unit: str = "3390"
    place: str = "disk"  # disk, migrated, tape, vsam
    readable: bool = True
    records: list[bytes] = field(default_factory=list)
    members: dict[str, Member] = field(default_factory=dict)


@dataclass
class SpoolFile:
    id: int
    ddname: str
    records: list[bytes]
    step: str = "JES2"  # and behind it the step of its procedure, where it has one


@dataclass
class Job:
    name: str
    number: str
    owner: str
    status: str
    ended: str | None  # as z/OSMF writes it
    listed: str = ""  # the same end as the FTP list writes it
    files: list[SpoolFile] = field(default_factory=list)
    readable: bool = True
    jcl: list[str] = field(default_factory=list)  # as the internal reader got it
    steps: list[tuple[str, str]] = field(default_factory=list)  # each step's name and how it ended, as z/OSMF writes it
    looks: int | None = None  # after its deletion was asked for: how often it is still there


def fixed(lines: list[str], page: str = "IBM-1047") -> list[bytes]:
    return [ebcdic(line.ljust(80), page) for line in lines]


def variable(lines: list[str]) -> list[bytes]:
    return [ebcdic(line) for line in lines]


def log(kind: str, lines: int) -> list[bytes]:
    return variable([f" {kind} LINE {n:05d} OF THE LOG" for n in range(1, lines + 1)])


def world() -> tuple[dict[str, DataSet], list[Job]]:
    sets = [
        DataSet("PROD.TEXT.FIXED", records=fixed(["FIRST LINE", "", "THIRD [LINE] ^ HERE", "LAST"])),
        DataSet("PROD.TEXT.VARY", recfm="VB", lrecl=255, records=variable(["SHORT", "WITH BLANKS AT END   ", "", "END"])),
        DataSet("PROD.TEXT", records=fixed(["PARENT OF OTHER NAMES"])),
        DataSet("PROD.NEXT", records=fixed(["NEXT"])),
        DataSet("PROD.BIG", records=fixed([f"RECORD {n:05d} SOME TEXT" for n in range(1, 3001)])),
        DataSet("PROD.HEBREW", records=fixed([HEBREW], page="IBM-424")),
        DataSet("PROD.LIB", dsorg="PO", members={
            "ALPHA": Member(fixed(["//ALPHA JOB (1),CLASS=A", "//S1 EXEC PGM=IEFBR14"]), ("2026/11/02", "09:14")),
            "BETA": Member(fixed(["BETA TEXT"])),
            "$GAMMA": Member(fixed(["GAMMA TEXT"]), ("2025/01/31", "23:59")),
        }),
        DataSet("PROD.EMPTY.LIB", dsorg="PO"),
        DataSet("PROD.LOAD", dsorg="PO", recfm="U", lrecl=0, members={"PGM1": Member([bytes([0, 1])]), "QTSTPGM": Member([failing_program()]),
                                                                          "QTSTREAL": Member([load_module({"QTSTSUB": bytes.fromhex("90ECD00C 07FE 0000")})]),
                                                                          "QTSTSUB": Member([b"IT IS READ BY ITS OWN NAME"], alias_of="QTSTREAL")}),
        DataSet("PROD.LOAD.OBJECTS", dsorg="PO-E", recfm="U", lrecl=0, members={"QTSTPGM": Member([program_object(2, failing_program())])}),
        DataSet("PROD.MIGRATED", place="migrated", records=fixed(["RECALL ME NOT"])),
        DataSet("PROD.TAPE", place="tape", volume="T00001", unit="3490", records=fixed(["ON TAPE"])),
        DataSet("PROD.VSAM", dsorg="VS", place="vsam"),
        DataSet("PROD.SECRET", readable=False, records=fixed(["NOT FOR YOU"])),
    ]
    message_log = variable(["  J E S 2  J O B  L O G  --  S Y S T E M  T E S T"]) + log("MSG", 5)
    jobs = [
        Job("PAYROLL", "JOB00123", USER, "OUTPUT", "CC 0000", "RC=0000", [
            SpoolFile(2, "JESMSGLG", message_log), SpoolFile(3, "JESJCL", log("JCL", 3)), SpoolFile(4, "JESYSMSG", log("SYS", 900))]),
        Job("PAYFAIL", "JOB00124", USER, "OUTPUT", "ABEND S0C4", "ABEND=0C4", [
            SpoolFile(3, "JESYSMSG", log("SYS", 3)), SpoolFile(5, "CEEDUMP", variable(["1", " CEE3DMP", " Traceback:"]) + log("DMP", 300), "RUN GO"),
            SpoolFile(6, "SYSPRINT", log("PRT", 3), "RUN GO"), SpoolFile(7, "CEEDUMP", log("DMP", 3), "LAST")]),
        Job("PAYUSER", "JOB00125", USER, "OUTPUT", "ABENDU0099", "ABEND=U0099"),
        Job("PAYJCL", "JOB00126", USER, "OUTPUT", "JCL ERROR", "(JCL error)"),
        Job("PAYSTOP", "JOB00127", USER, "OUTPUT", "CANCELED", "CANCELED"),
        Job("PAYRUN", "JOB00129", USER, "ACTIVE", None, "STEP=STEP1    PROC=         CPUT=   0.1 ELAPT=   3.0"),
        Job("PAYWAIT", "JOB00130", USER, "INPUT", None),
        Job("PAYROLL", "JOB00200", USER, "OUTPUT", "CC 0012", "RC=0012"),
        Job("PAYSTC", "STC00010", USER, "ACTIVE", None),
        Job("SECRET", "JOB00300", "OTHER", "OUTPUT", "CC 0000", "RC=0000", [SpoolFile(2, "JESMSGLG", log("MSG", 2))], readable=False),
    ]
    return {ds.name: ds for ds in sets}, jobs


class Zosmf:
    """The server. `faults` names what goes wrong; the lists hold what reached it."""

    def __init__(self, style: str = "book", *, password: str = PASSWORD, logon: tuple[int, int, int] | None = None,
                 faults: set[str] | None = None, slow_s: float = 0.3) -> None:
        self.style, self.password, self.faults, self.slow_s = style, password, set(faults or ()), slow_s
        self.logon = logon  # (status, returnCode, reasonCode) of every logon, whatever its password
        self.sets, self.jobs = world()
        self.logons = 0
        self.recalled: list[str] = []
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.tokens: set[str] = set()
        self.open = self.most_open = 0
        # What changes the system: the job library asks for it, a reader never does.
        self.submitted: list[list[str]] = []  # the lines of every job that the internal reader got
        self.run: Callable[[Zosmf, Job], None] = lambda _z, _job: None  # what a job does, all at once
        self.volume = "WORK01"  # where a new data set lands, whatever volume was asked for
        self.purge_looks = 0  # how often a job is still seen after its deletion was asked for
        self.unseen = 0  # how many lists of jobs pass before a job that was submitted is there and runs
        self.waiting: list[Job] = []
        self.breaks = (0, "")  # (number of a request, before | half | after): its answer does not come, comes by half, does not come though the work is done
        self.instead: dict[str, tuple[bool, int, object]] = {}  # by method and service: whether the work is done, and what is answered instead
        self.go = threading.Event()  # what the fault "held" waits for
        self.lock = threading.Lock()

    def start(self, tls: ssl.SSLContext) -> int:
        outer = self

        class Handler(_Handler):
            z = outer

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def finish_request(self, request, client_address) -> None:
                request.settimeout(10)
                super().finish_request(tls.wrap_socket(request, server_side=True), client_address)

            def handle_error(self, *_: object) -> None:
                """A client that hangs up is a case, not a trace."""

        self._server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()
        return self._server.server_port

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _level(pattern: str) -> str:
    """BOOK: % is one character, * any of one qualifier, ** any qualifiers."""
    regex = ""
    for index, part in enumerate(pattern.split(".")):
        if part == "**":
            regex += r"(?:\.[^.]+)*" if index else r"[^.]+(?:\.[^.]+)*"
        else:
            regex += (r"\." if index else "") + "".join({"*": "[^.]*", "%": "[^.]"}.get(c, re.escape(c)) for c in part)
    return regex


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True  # else each answer waits 40 ms between its head and its body
    z: Zosmf

    def log_message(self, *_: object) -> None: ...

    # ---- replies
    def _send(self, status: int, body: bytes = b"", kind: str = "application/json; charset=UTF-8", *, chunked: bool = False, **more: str) -> None:
        faults = self.z.faults if kind.startswith("text/plain") else set()
        self.send_response(status)
        if body or status != 204:
            self.send_header("Content-Type", kind)
        for name, value in more.items():
            self.send_header(name.replace("_", "-"), value)
        if "no_end" in faults:
            self.send_header("Connection", "close")  # neither length nor chunks: the end proves nothing
        elif chunked:
            self.send_header("Transfer-Encoding", "chunked")
            parts = [body[at : at + 500] for at in range(0, len(body), 500)]
            body = b"".join(f"{len(part):x}\r\n".encode() + part + b"\r\n" for part in parts) + b"0\r\n\r\n"
        elif status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if "trickle" in faults:
            for at in range(100):
                self.wfile.write(body[at : at + 1])
                time.sleep(0.05)
        self.wfile.write(body[: len(body) // 2] if "cut" in faults else body)
        if faults & {"cut", "no_end"}:
            self.close_connection = True

    def _json(self, status: int, document: object, **more: str) -> None:
        self._send(status, json.dumps(document).encode(), X_IBM_Txid="tx0000000000000001", **more)

    def _fault(self, status: int, category: int, rc: int, reason: int, message: str, *details: str) -> None:
        self._json(status, {"category": category, "rc": rc, "reason": reason, "message": message, **({"details": details} if details else {})})

    def _list(self, rows: list[dict[str, object]]) -> None:
        value = self.headers.get("X-IBM-Max-Items", "1000")  # BOOK: 1000 unless said, 0 for all
        limit = int(value) if value.isdigit() else 1000
        more = bool(limit) and len(rows) > limit
        rows = rows[:limit] if limit else rows
        if self.z.style == "book" and not rows:
            return self._send(204)  # BOOK. SEEN: 200 with an empty list
        # BOOK: 206 for a cut list. SEEN: 200, and the key is there only when it is true.
        return self._json(206 if self.z.style == "book" and more else 200,
                          {"items": rows, "returnedRows": len(rows), **({"moreRows": True} if more else {}), "JSONversion": 1})

    # ---- who asks
    def _admitted(self) -> bool:
        if CSRF not in self.headers:  # BOOK; the status is a GUESS
            self._json(403, {"errorID": "IZUG846W", "errorMsg": "IZUG846W: An HTTP request was received from a remote site."})
            return False
        cookies = dict(part.strip().partition("=")[::2] for part in self.headers.get("Cookie", "").split(";"))
        if cookies.get("LtpaToken2") in self.z.tokens or self._password():  # BOOK: any request may carry the password
            return True
        self._send(401, WWW_Authenticate='Basic realm="defaultRealm"')  # SEEN: no body, on every service
        return False

    def _password(self) -> bool:
        given = self.headers.get("Authorization", "")
        if not given.startswith("Basic "):
            return False
        with self.z.lock:
            self.z.logons += 1
        return base64.b64decode(given[6:]).decode() == f"{USER}:{self.z.password}"

    def _quietly(self, work: Callable[[], None]) -> bytes:
        """Do the work of a request and give back the answer that it would have sent."""
        there, self.wfile = self.wfile, io.BytesIO()
        try:
            work()
            return self.wfile.getvalue()
        finally:
            self.wfile = there

    def _play(self, work: Callable[[], None]) -> None:
        z = self.z
        z.requests.append((self.command, self.path, dict(self.headers.items())))
        self.body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        number, where = z.breaks
        if number != len(z.requests):
            return work()
        self.close_connection = True
        if where != "before":
            answer = self._quietly(work)
            self.wfile.write(answer[: len(answer) // 2 if where == "half" else 0])
        return None

    def do_POST(self) -> None:
        self._play(self._log_on if self.path == LOGON else self._answer)

    def _log_on(self) -> None:
        z = self.z
        good = self._password()
        if "logon_silent" in z.faults:
            self.close_connection = True
            return None
        if "logon_slow" in z.faults:
            time.sleep(z.slow_s)
        if z.logon or not good:
            status, code, reason = z.logon or (401, 8, 1)  # BOOK: 8/1 password or permission, 8/12 expired, 8/28 revoked
            return self._json(status, {"returnCode": code, "reasonCode": reason, "message": "Login failed for READER."},
                              Location="https://elsewhere.example/")
        token = f"token{z.logons}+/="
        if "token_refused" not in z.faults:
            z.tokens.add(token)
        return self._json(200, {"returnCode": 0, "reasonCode": 0, "message": "Success."}, Set_Cookie=f"LtpaToken2={token}; Path=/; Secure; HttpOnly")

    def do_GET(self) -> None:
        z = self.z
        with z.lock:
            z.open += 1
            z.most_open = max(z.most_open, z.open)
        try:
            self._play(self._answer)
        finally:
            with z.lock:
                z.open -= 1

    do_PUT = do_DELETE = do_GET

    def _answer(self) -> None:
        z = self.z
        if "drop_once" in z.faults:  # BOOK: a busy server refuses or resets, "try the request again"
            z.faults.discard("drop_once")
            self.close_connection = True
            return None
        if "slow" in z.faults:
            time.sleep(z.slow_s)
        if "held" in z.faults:
            z.go.wait(10)
        if "moved" in z.faults:
            return self._send(302, Location=f"https://localhost:{self.server.server_port}/zosmf/elsewhere")
        if "bare_404" in z.faults:  # SEEN: what the web server under z/OSMF says of a service that is not there
            return self._send(404, b"SRVE0190E: File not found", "text/html")
        if "huge" in z.faults:
            return self._send(200, b'{"items": [' + b" " * 2_000_000 + b"]}")
        if "not_json" in z.faults:
            return self._send(200, b'{"items":[{"dsname":"A.B"}')
        if not self._admitted():
            return None
        path, _, query = self.path.partition("?")
        asked = {k: v[0] for k, v in urllib.parse.parse_qs(query, keep_blank_values=True).items()}
        parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/")]
        if given := z.instead.get(f"{self.command} {parts[1]}"):
            done, status, said = given
            if done:
                self._quietly(lambda: self._service(parts, asked))
            return self._send(status, said.encode(), "text/html") if isinstance(said, str) else self._json(status, said) if said else self._send(status)
        return self._service(parts, asked)

    def _service(self, parts: list[str], asked: dict[str, str]) -> None:
        z = self.z
        if parts[:3] == ["zosmf", "restfiles", "ds"]:
            if "no_space" in z.faults:  # BOOK: no address space can be started for this user
                return self._fault(500, 2, 16, 1141, "ServletDispatcher failed for READER.")
            if "tso_timeout" in z.faults:
                return self._fault(500, 2, 4, 1, "Timeout")
            return self._datasets(parts[3:], asked)
        if parts[:3] == ["zosmf", "restfiles", "fs"]:
            return self._unix_file("/" + "/".join(parts[3:])) if parts[3:] else self._unix_list(asked["path"])
        if parts[:3] == ["zosmf", "restjobs", "jobs"]:
            return self._jobs(parts[3:], asked)
        if parts == ["zosmf", "info"]:
            return self._json(200, {"zos_version": "00.00.00", "zosmf_version": "0", "zosmf_hostname": "localhost", "plugins": []})
        return self._send(404, b"SRVE0190E: File not found", "text/html")

    def _unix_list(self, path: str) -> None:
        """BOOK: links are followed unless a header says no; a directory has rows of names, "." and ".." among them, a file one row with its path."""
        at, files = unix_follow(path), unix()
        if at not in files or (files[at].mode.startswith("d") and not files[at].readable):
            return self._unix_file(path)

        def row(name: str, entry: UnixFile) -> dict[str, object]:
            return {"name": name, "mode": entry.mode, "size": len(entry.data), "uid": 0, "user": USER, "gid": 1, "group": "SYS1", "mtime": "2026-11-20T18:15:09",
                    **({"target": entry.target} if entry.target else {})}

        if not files[at].mode.startswith("d"):
            return self._list([row(path, files[at])])
        return self._list([row(".", files[at]), row("..", files[at]),
                           *(row(name.rpartition("/")[2], entry) for name, entry in files.items() if name.rpartition("/")[0] == at)])

    def _unix_file(self, path: str) -> None:
        found = unix().get(unix_follow(path))
        if found is not None and found.readable and self.headers.get("X-IBM-Data-Type") == "binary":
            return self._send(200, found.data, "application/octet-stream")  # BOOK; the kind of the content is a GUESS
        if found is not None and not found.readable:
            return self._fault(500, 6, 8, 111 << 16 | 0x5B4, "fopen() error", "EDC5111I Permission denied.")  # BOOK: errno and errno2; the status is a GUESS
        if self.z.style == "book":
            return self._fault(404, 1, 4, 8, "File not found.")
        return self._fault(500, 6, 8, 129 << 16 | 0x5C, "fopen() error")  # GUESS: the same form as for a refused one

    # ---- data sets
    def _attributes(self, ds: DataSet) -> dict[str, object]:
        """BOOK: with X-IBM-Attributes: base, every value a text."""
        if ds.place == "vsam":
            return {"dsname": ds.name, "catnm": "CATALOG.MASTER", "dsorg": "VS", "migr": "NO", "mvol": "N", "vol": "*VSAM*"}
        if ds.place == "migrated":
            return {"dsname": ds.name, "migr": "YES", "vol": "MIGRAT"}  # GUESS beyond migr
        row: dict[str, object] = {
            "dsname": ds.name, "blksz": str(ds.blksize), "catnm": "CATALOG.MASTER", "cdate": "2026/01/05", "dev": ds.unit, "dsorg": ds.dsorg,
            "extx": "1", "lrecl": str(ds.lrecl), "migr": "NO", "mvol": "N", "recfm": ds.recfm, "spacu": "TRACKS", "vol": ds.volume}
        if ds.place == "tape":
            row.update(blksz="?", recfm="?", lrecl="?", dsorg="?")  # GUESS
        if "strange_dev" in self.z.faults:
            row["dev"] = "SYSDA"
        if "no_migr" in self.z.faults:
            del row["migr"]
        if "no_name" in self.z.faults:
            del row["dsname"]
        return row

    def _datasets(self, parts: list[str], asked: dict[str, str]) -> None:
        z = self.z
        if not parts:
            level, first = asked.get("dslevel", "").upper(), asked.get("start", "").upper()
            names = [n for n in sorted(z.sets) if n >= first and any(re.fullmatch(_level(p), n) for p in (level, level + ".**"))]
            base = self.headers.get("X-IBM-Attributes") == "base"
            return self._list([self._attributes(z.sets[n]) if base else {"dsname": n} for n in names])  # SEEN: also names the user may not open
        name, _, member = parts[0].partition("(")
        ds, member = z.sets.get(name.upper()), member.rstrip(")")
        if self.command == "POST":
            return self._create(name)
        if ds is None:
            return self._fault(404, 6, 8, 0x1708020A, "Data set not found.", "IKJ56228I DATA SET NOT IN CATALOG")  # SEEN
        if not ds.readable:  # SEEN, not in the book
            return self._fault(500, 4, 8, 0, "LMOPEN error", "Authorization failed - You may not use this protected data set. Open 913 abend.")
        if ds.place == "migrated":
            if self.headers.get("X-IBM-Migrated-Recall") == "error":
                return self._fault(500, 6, 8, 0x20A, "Dynamic allocation failed.")  # GUESS
            z.recalled.append(ds.name)  # BOOK: it waits for the recall
        if self.command == "DELETE":
            del z.sets[ds.name]
            return self._send(204)  # BOOK
        if parts[1:] == ["member"]:
            pattern = re.escape(asked.get("pattern", "*").upper()).replace(r"\*", ".*")
            return self._list([self._member(ds, m) for m in sorted(ds.members) if re.fullmatch(pattern, m)])
        if member and member not in ds.members:
            return self._fault(404, 6, 8, 0x20C, "Member not found.")  # BOOK; the status is a GUESS
        if not member and ds.dsorg == "PO":
            return self._fault(500, 6, 8, 0x201, "fopen() failed")  # GUESS
        options = self.headers.get("X-IBM-Data-Type", "text").split(";")[1:]
        if self.headers.get("X-IBM-Data-Type") == "binary":
            return self._send(200, b"".join(ds.members[member].records if member else ds.records), "application/octet-stream")  # BOOK
        page = next((o.partition("=")[2] for o in options if o.startswith("fileEncoding=")), "IBM-1047")
        if self.command == "PUT":
            return self._store(ds, page)
        return self._content(ds.members[member].records if member else ds.records, page, fixed=ds.recfm.startswith("F"), chunked=False)

    def _create(self, name: str) -> None:
        """BOOK: 201 with no content. SEEN: one answer for a name that is not permitted and for no space; that a name that is taken gets it too is a GUESS."""
        if name in self.z.sets:
            return self._fault(500, 8, 900, 7, "Dynamic allocation Error")
        asked = json.loads(self.body)
        self.z.sets[name] = DataSet(name, asked["dsorg"], asked["recfm"], asked["lrecl"], asked["blksize"], self.z.volume, asked["unit"])
        return self._send(201)

    def _store(self, ds: DataSet, page: str) -> None:
        """BOOK: each line, ended by a line feed, is a record; of a text with a line that is too long a part is stored."""
        lines = self.body.decode(self._charset()).split("\n")
        lines = lines[:-1] if not lines[-1] else lines
        fitting = [line for line in lines if len(line) <= ds.lrecl]
        ds.records = [ebcdic(line.ljust(ds.lrecl), page) for line in fitting]
        return self._send(204) if fitting == lines else self._fault(400, 6, 8, 0, "Not all data was written.")  # the numbers are a GUESS

    @staticmethod
    def _member(ds: DataSet, name: str) -> dict[str, object]:
        if ds.recfm == "U":
            alias = ds.members[name].alias_of
            return {"member": name, **({"alias-of": alias} if alias else {}), "ac": "00", "amode": "31", "attr": "RN RU", "rmode": "ANY", "size": "00000008", "ttr": "000012"}
        changed, lines = ds.members[name].changed, len(ds.members[name].records)
        return {"member": name, **({"vers": 1, "mod": 3, "c4date": "2020/01/01", "m4date": changed[0], "mtime": changed[1], "msec": "43",
                                    "cnorc": lines, "inorc": lines, "mnorc": 0, "user": "USER1"} if changed else {})}

    def _charset(self) -> str:
        found = re.search(r"charset=([\w-]+)", self.headers.get("Content-Type", ""))
        return found[1] if found else "ISO8859-1"

    def _content(self, records: list[bytes], page: str, *, fixed: bool, chunked: bool) -> None:
        """BOOK: in the character set of the request's Content-Type, a newline between records, and no blanks at
        the end of fixed ones. One newline after the last is a GUESS."""
        if page not in ("IBM-1047", "IBM-037", "IBM-424"):
            return self._fault(500, 16, 121, -1037303780, "iconv_open() failed.")  # SEEN
        charset = self._charset()
        lines = [from_ebcdic(r, page).rstrip(" ") if fixed else from_ebcdic(r, page) for r in records]
        return self._send(200, "".join(line + "\n" for line in lines).encode(charset, "replace"), f"text/plain; charset={charset}", chunked=chunked)

    # ---- jobs
    def _jobs(self, parts: list[str], asked: dict[str, str]) -> None:
        def fits(pattern: str, value: str) -> bool:
            return re.fullmatch(re.escape(pattern.upper()).replace(r"\*", ".*").replace(r"\?", "."), value) is not None

        if self.command == "PUT":
            return self._submit()
        if not parts:
            self.z.unseen -= 1
            self._run()
            rows = [self._job(j) for j in self.z.jobs
                    if fits(asked.get("owner", USER), j.owner) and fits(asked.get("prefix", "*"), j.name)
                    and ("jobid" not in asked or asked["jobid"].upper() == j.number)]
            if "no_name" in self.z.faults:
                rows = [{**row, "jobname": None} for row in rows]
            return self._json(200, rows[: min(1000, int(asked.get("max-jobs", "1000")))])  # BOOK: nothing says that there are more
        job = next((j for j in self.z.jobs if parts[:2] == [j.name, j.number]), None)
        if job is not None and job.looks is not None:
            job.looks -= 1
            if job.looks < 0:
                self.z.jobs.remove(job)
                job = None
        if job is None:
            return self._fault(400, 6, 4, 10, "No job found for reference")  # BOOK; the status is SEEN
        if self.command == "DELETE":
            job.looks = self.z.purge_looks
            return self._send(202)  # BOOK: without a header that asks for version 2.0 it is done later, and nothing is said of its end
        if len(parts) == 2:
            row = self._job(job)
            if job.looks is not None:  # which status a job has while it is being deleted is not in the book: this one would mislead
                row["status"] = "ACTIVE"
            if asked.get("step-data") == "Y":  # BOOK, with blanks behind the name
                row["step-data"] = [{"active": False, "smfid": "SYS1", "step-number": n, "step-name": name.ljust(8), "proc-step-name": "",
                                     "program-name": "PGM", "completion": how} for n, (name, how) in enumerate(job.steps, 1)]
            return self._json(200, {**row, "retcode": job.ended or "null"})  # BOOK: the word, in an example
        if len(parts) == 3:
            return self._json(200, [{"id": f.id, "ddname": f.ddname, "stepname": f.step.partition(" ")[0], "procstep": f.step.partition(" ")[2] or None,
                                     "byte-count": sum(map(len, f.records)), "record-count": len(f.records)} for f in job.files])
        if parts[3] == "JCL":
            return self._content(variable(job.jcl), asked.get("fileEncoding", "IBM-1047"), fixed=True, chunked=True)
        file = next((f for f in job.files if str(f.id) == parts[3]), None)
        if file is None:
            return self._fault(400, 6, 4, 12, "Job does not contain spool file id")  # SEEN
        if not job.readable:
            return self._fault(500, 6, 12, 1, "Not authorized to access spool file")  # SEEN
        # BOOK: the code page is a query parameter here, and the answer states no length.
        return self._content(file.records, asked.get("fileEncoding", "IBM-1047"), fixed=True, chunked=True)

    @staticmethod
    def _job(job: Job) -> dict[str, object]:
        return {"jobid": job.number, "jobname": job.name, "owner": job.owner, "status": job.status, "type": job.number[:3], "class": "A",
                "retcode": job.ended, "phase": 20, "job-correlator": None, "url": "https://x", "files-url": "https://x"}

    def _submit(self) -> None:
        """BOOK: 201 with the job as it waits, its end not known. SEEN: 200."""
        z = self.z
        lines = self.body.decode("ascii").split("\n")
        first = re.match(r"//(\S{1,8}) +JOB ", lines[0])
        if first is None:
            return self._fault(400, 6, 4, 13, "Job input was not recognized by system as a job")  # BOOK; the status is a GUESS
        z.submitted.append(lines)
        job = Job(first[1], f"JOB{4710 + len(z.submitted):05}", USER, "INPUT", None, jcl=lines)
        z.waiting.append(job)
        self._run()
        return self._json(201 if z.style == "book" else 200, {**self._job(job), "status": "INPUT", "retcode": None})

    def _run(self) -> None:
        z = self.z
        while z.waiting and z.unseen <= 0:
            z.jobs.append(z.waiting[0])
            z.run(z, z.waiting.pop(0))
