"""The tasks of the coding loop: one SQLite file, one process that writes it (ADR-0028).

Every act is a row before it is done, so a process that is killed anywhere finds out what it may have begun. The rules that
must hold whatever the code does are rules of the database: an agreement, a program, a sent job and its evidence never
change, a task goes one way, and one run at a time is open. A user's calls name the user: a proposal is its owner's alone, and what was
agreed to is seen, stopped and deleted by everybody who may give orders here. Who that is the agent checks.

A user names a task by its code, the first digits of the checksum of what was shown, so a yes can start nothing else.
"""

from __future__ import annotations

import contextlib
import fcntl
import secrets
import sqlite3
import string
import threading
import time
import zlib
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from rosetta.coding_loop.agreement import CODE_CHARS, Agreement, checksum
from rosetta.coding_loop.evidence import Evidence, Ran, Unknown
from rosetta.coding_loop.limits import Limits
from rosetta.coding_loop.standing import furthest

SCHEMA_VERSION = 2
_BUSY_TIMEOUT_MS = 5000
_DAY_S = 86400.0
# After this time what is still there of a run is an operator's to look at, and only the daily cleaning looks for a job that starts late.
LOST_S = _DAY_S
LOOK_AGAIN_S = 60.0  # between two looks after a run whose task has ended
_CODE = f"substr(checksum, 1, {CODE_CHARS})"
# The tasks that a user (?1) can mean, with a code (?2) or without one, which means their own; and which of them comes first.
_MEANT = f"(owner = ?1 AND (?2 IS NULL OR {_CODE} = ?2) OR state <> 'proposed' AND {_CODE} = ?2)"
_FIRST = "owner = ?1 DESC, state = 'working' DESC, agreed DESC, rowid DESC LIMIT 1"


class StoreSchemaError(RuntimeError):
    """The file was written by a version of this store that this one does not support."""


class WorkerHeld(Exception):
    """Another process works on this store."""


class Damaged(Exception):
    """The stored agreement of a task is not the one that its checksum names."""


class Yes(StrEnum):
    """What a yes did."""

    STARTED = "started"
    ALREADY = "already"  # a second yes starts nothing
    TOO_MANY_NOW = "too_many_now"
    TOO_MANY_TODAY = "too_many_today"
    RUN_GOES_ON = "run_goes_on"  # a run of an ended task of this owner may still go on: `TaskStore.going` names it
    TOO_MANY_LEFT = "too_many_left"  # tasks with data sets that could not be deleted: `TaskStore.leftovers` names them
    UNKNOWN = "unknown"  # nothing with this code was proposed to this owner, or it is not kept any more


class Delete(StrEnum):
    """What the order to delete a task did."""

    DONE = "done"
    AT_WORK = "at_work"
    LEFT = "left"  # its runs may still have something on the system, and only its rows name that
    UNKNOWN = "unknown"


class End(StrEnum):
    PASSES = "passes"
    STOPPED = "stopped"
    NOT_KNOWN = "not_known"
    BY_USER = "by_user"


class Why(StrEnum):
    """Why a task was stopped."""

    ROUNDS = "rounds"
    JOBS = "jobs"
    MODEL_CALLS = "model_calls"
    TIME = "time"
    SAME_FINDING = "same_finding"
    SAME_PROGRAM = "same_program"
    NO_PROGRESS = "no_progress"
    NO_PROGRAM = "no_program"  # also where answers were cut, which their faults tell: an earlier release reads no value that it does not know
    NO_ANSWER = "no_answer"
    NO_CONNECTION = "no_connection"
    LOGON = "logon"
    NOT_WRITTEN = "not_written"
    NOT_SENT = "not_sent"
    ELSEWHERE = "elsewhere"
    NOT_STARTED = "not_started"
    OTHER_AGREEMENT = "other_agreement"
    FAULT = "fault"  # of this service: an error that no other reason covers


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL CHECK (owner <> ''),
    agreement TEXT NOT NULL,
    checksum TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'proposed' CHECK (state IN ('proposed', 'working', 'ended')),
    created REAL NOT NULL,
    agreed REAL,
    started REAL,
    stop INTEGER NOT NULL DEFAULT 0,
    ended REAL,
    result TEXT,
    why TEXT,
    CHECK ((state = 'proposed') = (agreed IS NULL)),
    CHECK ((state = 'ended') = (result IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS yes (owner TEXT NOT NULL, given REAL NOT NULL);
CREATE TABLE IF NOT EXISTS call (
    task TEXT NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    n INTEGER NOT NULL,
    made REAL NOT NULL,
    fault TEXT,
    PRIMARY KEY (task, n)
);
CREATE TABLE IF NOT EXISTS version (
    task TEXT NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    n INTEGER NOT NULL,
    call INTEGER NOT NULL,
    program TEXT NOT NULL,
    start TEXT NOT NULL,
    finding TEXT,
    score INTEGER,
    PRIMARY KEY (task, n),
    CHECK ((finding IS NULL) = (score IS NULL))
);
CREATE TABLE IF NOT EXISTS run (
    id TEXT PRIMARY KEY,
    task TEXT NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    test INTEGER NOT NULL,
    secret TEXT NOT NULL,
    sent REAL,
    held TEXT,
    quiet INTEGER NOT NULL DEFAULT 0,
    number TEXT,
    evidence TEXT,
    over REAL,
    there INTEGER NOT NULL DEFAULT 1,
    looked REAL,
    UNIQUE (task, version, test),
    CHECK (sent IS NOT NULL OR (number IS NULL AND evidence IS NULL))
);
CREATE TABLE IF NOT EXISTS leftover (
    name TEXT PRIMARY KEY,
    run TEXT NOT NULL REFERENCES run(id),
    since REAL NOT NULL,
    tried INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS task_of_owner ON task(owner, agreed);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_run ON run((1)) WHERE sent IS NOT NULL AND evidence IS NULL;
CREATE TRIGGER IF NOT EXISTS agreement_fixed
    BEFORE UPDATE OF id, owner, agreement, checksum, created ON task
    BEGIN SELECT RAISE(ABORT, 'an agreement cannot change'); END;
CREATE TRIGGER IF NOT EXISTS task_one_way BEFORE UPDATE ON task
    WHEN OLD.state = 'ended' OR (OLD.state <> NEW.state
        AND NOT (OLD.state = 'proposed' AND NEW.state = 'working') AND NOT (OLD.state = 'working' AND NEW.state = 'ended'))
    BEGIN SELECT RAISE(ABORT, 'a task goes one way and an ended one cannot change'); END;
CREATE TRIGGER IF NOT EXISTS working_task_stays BEFORE DELETE ON task WHEN OLD.state = 'working'
    BEGIN SELECT RAISE(ABORT, 'a task at work cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS call_fixed BEFORE UPDATE ON call
    WHEN OLD.fault IS NOT NULL OR OLD.task <> NEW.task OR OLD.n <> NEW.n OR OLD.made <> NEW.made
    BEGIN SELECT RAISE(ABORT, 'a model call cannot change'); END;
CREATE TRIGGER IF NOT EXISTS program_fixed BEFORE UPDATE ON version
    WHEN OLD.finding IS NOT NULL OR OLD.task <> NEW.task OR OLD.n <> NEW.n OR OLD.program <> NEW.program
        OR OLD.start <> NEW.start
    BEGIN SELECT RAISE(ABORT, 'a version cannot change'); END;
CREATE TRIGGER IF NOT EXISTS run_fixed BEFORE UPDATE OF id, task, version, test, secret, sent, held, quiet, number, evidence ON run
    WHEN OLD.evidence IS NOT NULL OR OLD.id <> NEW.id OR OLD.task <> NEW.task OR OLD.version <> NEW.version
        OR OLD.test <> NEW.test OR OLD.secret <> NEW.secret OR OLD.held IS NOT NEW.held OR (OLD.sent IS NOT NULL AND OLD.sent IS NOT NEW.sent)
        OR (OLD.sent IS NOT NULL AND OLD.quiet <> NEW.quiet) OR (OLD.number IS NOT NULL AND OLD.number IS NOT NEW.number)
    BEGIN SELECT RAISE(ABORT, 'a run cannot change'); END;
"""
# What a step listed of a version, for its users to read. A store that is older than this table gets it when it is opened.
_LISTING = """
CREATE TABLE IF NOT EXISTS listing (
    task TEXT NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    text BLOB NOT NULL,
    PRIMARY KEY (task, version)
)"""


@dataclass(frozen=True, slots=True)
class Version:
    n: int
    program: str
    start: str  # how it is started, for its language to read
    finding: str | None  # None: not judged yet; empty: passes
    score: int | None


@dataclass(frozen=True, slots=True)
class Run:
    id: str
    version: int
    test: int  # its place in the agreement
    secret: str  # stands only in the job's last steps
    sent: float | None
    number: str | None  # the job's number, where the submit was confirmed
    evidence: Evidence | None
    quiet: bool  # the finding quotes nothing that the program wrote
    over: bool = False  # its job is known to have ended, or was never sent


@dataclass(frozen=True, slots=True)
class Leftover:
    """A data set of a run that was there when the run was last cleaned up. `tried`: the run had ended, and it could not be deleted."""

    name: str
    task: str
    run: str
    number: str | None
    since: float
    tried: bool


@dataclass(frozen=True, slots=True)
class Listed:
    """One line of a list."""

    code: str
    mine: bool  # of the user who asks
    created: float
    state: str
    started: float | None
    end: End | None
    language: str
    request: str


@dataclass(frozen=True, slots=True)
class Task:
    """All that is known of one task."""

    id: str
    owner: str
    agreement: Agreement
    checksum: str
    state: str
    created: float
    started: float | None
    ended: float | None
    stop: bool
    end: End | None
    why: Why | None
    calls: int
    faults: tuple[str, ...]  # why the model calls since the newest version gave none
    versions: tuple[Version, ...]
    runs: tuple[Run, ...]
    left: tuple[Leftover, ...]

    @property
    def best(self) -> int | None:
        """The version that got furthest, by the stored evidence."""
        found = furthest(self)
        return found[0].n if found else None

    @property
    def jobs(self) -> int:
        return sum(run.sent is not None for run in self.runs)

    @property
    def open_run(self) -> Run | None:
        return next((run for run in self.runs if run.sent is not None and run.evidence is None), None)

    def version(self, n: int) -> Version:
        return self.versions[n - 1]


class _Clock:
    """Seconds that never go back, over a restart too: the wall clock counts at the start only, and not when a stored time is
    later. While the process lives, a clock that is set right or wrong is not noticed."""

    def __init__(self, stored: float, wall: Callable[[], float], monotonic: Callable[[], float]) -> None:
        self._monotonic = monotonic
        self._offset = max(stored, wall()) - monotonic()

    def __call__(self) -> float:
        return self._monotonic() + self._offset


class TaskStore:
    def __init__(self, path: Path, limits: Limits, *, wall: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self.limits = limits
        self._path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=_BUSY_TIMEOUT_MS / 1000)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        # A row that says "sent" must be on the disk before the job goes out, also when the power fails.
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA secure_delete=ON")
        with self._lock:
            known = self._db.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone()
            if known is None:
                self._db.executescript(f"BEGIN IMMEDIATE;{_SCHEMA}INSERT OR IGNORE INTO meta VALUES ('schema', '{SCHEMA_VERSION}');"
                                       "COMMIT;")
            row = self._db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if row is None or row[0] != str(SCHEMA_VERSION):
                self._db.close()
                raise StoreSchemaError("the store of coding tasks has a schema that this version does not support")
            self._db.execute(_LISTING)
            latest = self._db.execute(
                "SELECT max(at) FROM (SELECT max(created, coalesce(agreed, 0), coalesce(started, 0), coalesce(ended, 0)) AS at"
                " FROM task UNION ALL SELECT max(made) FROM call UNION ALL SELECT max(sent) FROM run"
                " UNION ALL SELECT max(given) FROM yes)").fetchone()[0]
        self.now = _Clock(latest or 0.0, wall, monotonic)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextlib.contextmanager
    def _writing(self) -> Iterator[sqlite3.Connection]:
        """One transaction: all of it is stored, or nothing."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):  # a full disk has ended the transaction already
                    self._db.execute("ROLLBACK")
                raise

    # What a user does. Every call names the user.

    def propose(self, owner: str, agreement: Agreement) -> None:
        """Store what will be shown. `NotUsable` when its tests cannot tell a right program from an idle one. It takes the place of the
        same proposal that still waits, so that a request which is sent twice does nothing twice; of the others the newest ones wait."""
        agreement.check()
        with self._writing() as db:
            db.execute("DELETE FROM task WHERE owner = ? AND checksum = ? AND state = 'proposed'", (owner, agreement.checksum))
            db.execute("INSERT INTO task (id, owner, agreement, checksum, created) VALUES (?, ?, ?, ?, ?)",
                       (secrets.token_hex(16), owner, agreement.text, agreement.checksum, self.now()))
            db.execute("DELETE FROM task WHERE owner = ?1 AND state = 'proposed' AND id NOT IN (SELECT id FROM task WHERE owner = ?1"
                       " AND state = 'proposed' ORDER BY rowid DESC LIMIT ?2)", (owner, self.limits.proposals))

    def agree(self, owner: str, code: str) -> Yes:
        """The user's yes to the agreement with this code, the newest one where the same was proposed again."""
        now = self.now()
        with self._writing() as db:
            row = db.execute(f"SELECT id, state FROM task WHERE owner = ? AND {_CODE} = ? ORDER BY rowid DESC LIMIT 1",
                             (owner, code)).fetchone()
            if row is None:
                return Yes.UNKNOWN
            if row["state"] != "proposed":
                return Yes.ALREADY
            working, today = db.execute(
                "SELECT (SELECT count(*) FROM task WHERE owner = ?1 AND state = 'working'),"
                " (SELECT count(*) FROM yes WHERE owner = ?1 AND given > ?2)", (owner, now - _DAY_S)).fetchone()
            if working >= self.limits.tasks_at_a_time:
                return Yes.TOO_MANY_NOW
            if working + len({run["task"] for run in self._going(owner)}) >= self.limits.tasks_at_a_time:
                return Yes.RUN_GOES_ON
            if today >= self.limits.tasks_a_day:
                return Yes.TOO_MANY_TODAY
            if len({one.task for one in self.leftovers() if one.tried}) >= self.limits.tasks_left_over:
                return Yes.TOO_MANY_LEFT
            db.execute("UPDATE task SET state = 'working', agreed = ? WHERE id = ?", (now, row["id"]))
            db.execute("INSERT INTO yes VALUES (?, ?)", (owner, now))  # its own row, so that a deleted task still counts
        return Yes.STARTED

    def stop(self, owner: str, code: str | None = None) -> str | None:
        """Stop the task at work that the user means, and tell its code. Once that was returned, no job is sent for it but one whose sending
        is stored already. None when no such task is at work."""
        with self._writing() as db:
            row = db.execute(f"SELECT id, {_CODE} AS code FROM task WHERE state = 'working' AND {_MEANT} ORDER BY {_FIRST}",
                             (owner, code)).fetchone()
            if row is not None:
                db.execute("UPDATE task SET stop = 1 WHERE id = ?", (row["id"],))
        return row["code"] if row else None

    def find(self, owner: str, code: str | None = None) -> Task | None:
        """The task that the user means: with this code, their own before another's; without one the one at work, else the one that was
        agreed to last, else the newest proposal. Raises `Damaged`."""
        return self._read(f"{_MEANT} ORDER BY {_FIRST}", (owner, code))

    def waits(self, owner: str, code: str) -> Task | None:
        """The user's proposal with this code, also beside a task with the same one. Raises `Damaged`."""
        return self._read(f"{_MEANT} AND state = 'proposed' ORDER BY {_FIRST}", (owner, code))

    def newest(self, owner: str, most: int, *, mine: bool) -> tuple[Listed, ...]:
        """This user's tasks and proposals, and unless `mine` also what others agreed to, the newest first."""
        with self._lock:
            rows = self._db.execute("SELECT owner, agreement, checksum, state, created, started, result FROM task"
                                    " WHERE owner = ?1 OR (NOT ?2 AND state <> 'proposed')"
                                    " ORDER BY coalesce(agreed, created) DESC, rowid DESC LIMIT ?3", (owner, mine, most)).fetchall()
        return tuple(Listed(row["checksum"][:CODE_CHARS], row["owner"] == owner, row["created"], row["state"], row["started"],
                            End(row["result"]) if row["result"] else None, agreed.language, agreed.request)
                     for row in rows for agreed in [Agreement.from_text(row["agreement"])])

    def delete(self, owner: str, code: str) -> Delete:
        """Delete the task that the user means, with all that belongs to it."""
        with self._writing() as db:
            row = db.execute(f"SELECT id, state FROM task WHERE {_MEANT} ORDER BY {_FIRST}", (owner, code)).fetchone()
            if row is None:
                return Delete.UNKNOWN
            if row["state"] == "working":
                return Delete.AT_WORK
            if db.execute("SELECT 1 FROM run WHERE task = ? AND (there OR (sent > ? AND over IS NULL))",
                          (row["id"], self.now() - LOST_S)).fetchone():
                return Delete.LEFT
            db.execute("DELETE FROM task WHERE id = ?", (row["id"],))
        self._forget()
        return Delete.DONE

    def before(self, task_id: str) -> int:
        """How many tasks at work, of whomever, have their turn before this one."""
        with self._lock:
            return int(self._db.execute("SELECT count(*) FROM task AS one, task AS other WHERE one.id = ? AND other.state = 'working'"
                                        " AND (other.agreed, other.rowid) < (one.agreed, one.rowid)", (task_id,)).fetchone()[0])

    def listing(self, task_id: str, version: int) -> tuple[str, ...] | None:
        """The lines of the listing of a version; None where none is kept."""
        with self._lock:
            row = self._db.execute("SELECT text FROM listing WHERE task = ? AND version = ?", (task_id, version)).fetchone()
        return tuple(zlib.decompress(row["text"]).decode().split("\n")) if row else None

    # What needs no owner, because it shows nothing

    def proven(self, language: str, own: str) -> bool:
        """Whether programs may be written in a language: it is one of ours, or `own`, the checksum of the site's description, is that with which
        it has passed its self-test."""
        if not own:
            return True
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key = ?", (f"proven:{language}",)).fetchone()
        return row is not None and row["value"] == own

    def prove(self, language: str, own: str) -> None:
        with self._writing() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"proven:{language}", own))

    def purge(self) -> int:
        """Delete every task that is older than `keep_days` and not at work, with all that belongs to it. How many went. One that has
        data sets on the system stays until they are gone, because only its rows name them."""
        oldest = self.now() - self.limits.keep_days * _DAY_S
        with self._writing() as db:
            gone = db.execute("DELETE FROM task WHERE state <> 'working' AND coalesce(ended, created) < ? AND id NOT IN"
                              " (SELECT task FROM run WHERE there)", (oldest,)).rowcount
            db.execute("DELETE FROM yes WHERE given < ?", (self.now() - _DAY_S,))
        self._forget()
        return gone

    def _forget(self) -> None:
        """The log of the database still holds pages from before a delete."""
        with self._lock:
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def leftovers(self, task_id: str | None = None) -> tuple[Leftover, ...]:
        """What the runs of all users, or of one task, still have on the system, the oldest first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT name, task, run, number, since, tried FROM leftover JOIN run ON run.id = run WHERE ?1 IS NULL OR task = ?1"
                " ORDER BY since, name", (task_id,)).fetchall()
        return tuple(Leftover(row["name"], row["task"], row["run"], row["number"], row["since"], bool(row["tried"])) for row in rows)

    def going(self, owner: str) -> tuple[Run, ...]:
        """The runs of this owner's ended tasks that may still go on. Each such task keeps its place."""
        return tuple(map(_run, self._going(owner)))

    def _going(self, owner: str) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute("SELECT run.* FROM run JOIN task ON task.id = run.task WHERE owner = ? AND state = 'ended'"
                                    " AND sent IS NOT NULL AND over IS NULL AND there ORDER BY sent", (owner,)).fetchall()

    @contextlib.contextmanager
    def work(self) -> Iterator[Work]:
        """The worker's side, for one process at a time: `WorkerHeld` for a second one."""
        with open(f"{self._path}.worker", "w", encoding="ascii") as held:
            try:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise WorkerHeld("another process works on this store") from exc
            yield Work(self)

    def _read(self, where: str, values: tuple[Any, ...]) -> Task | None:
        with self._lock:
            row = self._db.execute(f"SELECT * FROM task WHERE {where}", values).fetchone()
            if row is None:
                return None
            calls = self._db.execute("SELECT n, fault FROM call WHERE task = ? ORDER BY n", (row["id"],)).fetchall()
            versions = self._db.execute("SELECT * FROM version WHERE task = ? ORDER BY n", (row["id"],)).fetchall()
            runs = self._db.execute("SELECT * FROM run WHERE task = ? ORDER BY version, rowid", (row["id"],)).fetchall()
            left = self.leftovers(row["id"])
        if checksum(row["agreement"]) != row["checksum"]:
            raise Damaged(row["id"])
        # A call without a fault gave a version, or was cut off with its process.
        since = max((version["call"] for version in versions), default=0)
        faults = tuple(call["fault"] for call in calls if call["n"] > since and call["fault"])
        return Task(
            id=row["id"], owner=row["owner"], agreement=Agreement.from_text(row["agreement"]),
            checksum=row["checksum"], state=row["state"], created=row["created"], started=row["started"], ended=row["ended"],
            stop=bool(row["stop"]), end=End(row["result"]) if row["result"] else None, why=Why(row["why"]) if row["why"] else None,
            calls=len(calls), faults=faults,
            versions=tuple(Version(v["n"], v["program"], v["start"], v["finding"], v["score"]) for v in versions),
            runs=tuple(map(_run, runs)), left=left)


def _run(row: sqlite3.Row) -> Run:
    return Run(row["id"], row["version"], row["test"], row["secret"], row["sent"], row["number"],
               Evidence.from_text(row["evidence"]) if row["evidence"] else None, bool(row["quiet"]),
               row["over"] is not None or row["sent"] is None)


class Work:
    """What the one worker does. Each method is one transaction."""

    def __init__(self, store: TaskStore) -> None:
        self._store = store

    def now(self) -> float:
        return self._store.now()

    def proven(self, language: str, own: str) -> bool:
        return self._store.proven(language, own)

    def next(self) -> str | None:
        """The task at work that was agreed to first."""
        with self._store._lock:
            row = self._store._db.execute("SELECT id FROM task WHERE state = 'working' ORDER BY agreed, rowid LIMIT 1").fetchone()
        return row["id"] if row else None

    def task(self, task_id: str) -> Task:
        """Raises `Damaged`."""
        found = self._store._read("id = ?", (task_id,))
        assert found is not None
        return found

    def stopped(self, task_id: str) -> bool:
        with self._store._lock:
            row = self._store._db.execute("SELECT stop FROM task WHERE id = ?", (task_id,)).fetchone()
        return bool(row["stop"])

    def start(self, task_id: str) -> None:
        self._write("UPDATE task SET started = ? WHERE id = ? AND started IS NULL", self.now(), task_id)

    def begin_call(self, task_id: str) -> int:
        """Counted before it is made, so that a kill makes no call free."""
        with self._store._writing() as db:
            n = int(db.execute("SELECT count(*) + 1 FROM call WHERE task = ?", (task_id,)).fetchone()[0])
            db.execute("INSERT INTO call (task, n, made) VALUES (?, ?, ?)", (task_id, n, self.now()))
        return n

    def call_failed(self, task_id: str, call: int, fault: str) -> None:
        self._write("UPDATE call SET fault = ? WHERE task = ? AND n = ?", fault, task_id, call)

    def add_version(self, task_id: str, call: int, program: str, start: str) -> None:
        self._write("INSERT INTO version (task, n, call, program, start)"
                    " SELECT ?1, count(*) + 1, ?2, ?3, ?4 FROM version WHERE task = ?1", task_id, call, program, start)

    def judge(self, task_id: str, version: int, finding: str, score: int) -> None:
        self._write("UPDATE version SET finding = ?, score = ? WHERE task = ? AND n = ?", finding, score, task_id, version)

    def add_run(self, task_id: str, version: int, test: int, *, held: str | None) -> None:
        """`held` names the content of the input of a test that is held back, where it has a line."""
        # In the form of the ids of the other jobs, so that no name or number of a job reads as one. None of those has this letter.
        chars = string.digits + string.ascii_uppercase
        run_id = f"J{secrets.choice(string.digits)}{secrets.choice(chars)}R{''.join(secrets.choice(chars) for _ in range(4))}"
        self._write("INSERT INTO run (id, task, version, test, held, secret) VALUES (?, ?, ?, ?, ?, ?)",
                    run_id, task_id, version, test, held, secrets.token_hex(8).upper())

    def send(self, task_id: str, run_id: str, *, quiet: bool) -> bool:
        """Store that the job is being sent. Only after True may it be; False when the user's stop was first."""
        return self._write(
            "UPDATE run SET sent = ?, quiet = ? WHERE id = ? AND sent IS NULL"
            " AND EXISTS (SELECT 1 FROM task WHERE id = ? AND state = 'working' AND stop = 0)", self.now(), quiet, run_id, task_id) == 1

    def number(self, run_id: str, number: str) -> None:
        self._write("UPDATE run SET number = ? WHERE id = ?", number, run_id)

    def evidence(self, run_id: str, evidence: Evidence) -> None:
        self._write("UPDATE run SET evidence = ?, over = ? WHERE id = ?", evidence.text,
                    None if evidence.ran is Ran.NOT_KNOWN else self.now(), run_id)

    def kept(self, task_id: str, version: int) -> bool:
        return self._store.listing(task_id, version) is not None

    def keep(self, task_id: str, version: int, listing: Sequence[str]) -> None:
        self._write("INSERT INTO listing VALUES (?, ?, ?)", task_id, version, zlib.compress("\n".join(listing).encode()))

    def over(self, run_id: str) -> None:
        """The end of the run's job was seen after its evidence was stored."""
        self._write("UPDATE run SET over = ? WHERE id = ? AND over IS NULL", self.now(), run_id)

    def end(self, task_id: str, end: End, why: Why | None = None) -> None:
        """A stop of the user that is stored by now counts before a reason of the loop."""
        self._write("UPDATE task SET state = 'ended', ended = ?1, result = iif(stop AND ?2 = 'stopped', 'by_user', ?2),"
                    " why = iif(stop, NULL, ?3) WHERE id = ?4", self.now(), end.value, why.value if why else None, task_id)

    def abandon(self, task_id: str, why: Why) -> None:
        """End a task that cannot be worked on any more. Of a run that is open nothing is known then."""
        with self._store._writing() as db:
            is_open = db.execute("UPDATE run SET evidence = ? WHERE task = ? AND sent IS NOT NULL AND evidence IS NULL",
                                 (Evidence(Ran.NOT_KNOWN, unknown=Unknown.NO_END).text, task_id)).rowcount
            db.execute("UPDATE task SET state = 'ended', ended = ?, result = ?, why = ? WHERE id = ?",
                       (self.now(), (End.NOT_KNOWN if is_open else End.STOPPED).value, why.value, task_id))

    def own_runs_left(self, task_id: str) -> tuple[Run, ...]:
        """The runs of a task that may have something on the system, but not the one whose end is still looked for."""
        return self._runs("task = ? AND there AND (sent IS NULL OR evidence IS NOT NULL)", task_id)

    def to_look_after(self, *, all_of_them: bool) -> tuple[Run, ...]:
        """The runs of ended tasks that may have something on the system or whose job may still start and leave something, the one that
        was not looked at for longest first. Without `all_of_them` only what is due: not again within a minute, and nothing that could not be deleted
        once its run had ended."""
        return self._runs(
            "task IN (SELECT id FROM task WHERE state = 'ended') AND (there OR (sent IS NOT NULL AND over IS NULL AND (?2 OR sent > ?1))) AND (?2 OR"
            " (coalesce(looked, 0) <= ?3 AND id NOT IN (SELECT run FROM leftover WHERE tried))) ORDER BY coalesce(looked, 0), rowid",
            self.now() - LOST_S, all_of_them, self.now() - LOOK_AGAIN_S)

    def _runs(self, where: str, *values: Any) -> tuple[Run, ...]:
        with self._store._lock:
            return tuple(map(_run, self._store._db.execute(f"SELECT * FROM run WHERE {where}", values).fetchall()))

    def looked(self, run_id: str) -> None:
        """Stored before the look, so that one that fails has its turn after the others."""
        self._write("UPDATE run SET looked = ? WHERE id = ?", self.now(), run_id)

    def leave(self, run_id: str, names: Sequence[str], *, whole: bool, tried: bool) -> tuple[Leftover, ...]:
        """Store which data sets of a run are still there; `whole`: there are no others. `tried`: the run had ended, and they could not
        be deleted. Those that were not known yet."""
        with self._store._writing() as db:
            known = {row["name"] for row in db.execute("SELECT name FROM leftover WHERE run = ?", (run_id,))}
            if whole:
                db.executemany("DELETE FROM leftover WHERE name = ?", [(name,) for name in known.difference(names)])
            db.executemany("INSERT INTO leftover (name, run, since, tried) VALUES (?, ?, ?, ?)"
                           " ON CONFLICT (name) DO UPDATE SET tried = excluded.tried", [(name, run_id, self.now(), tried) for name in names])
            db.execute("UPDATE run SET there = ?, looked = ? WHERE id = ?", (not whole or bool(names), self.now(), run_id))
        return tuple(one for one in self._store.leftovers() if one.run == run_id and one.name not in known)

    def leftovers(self) -> tuple[Leftover, ...]:
        return self._store.leftovers()

    def held_input_left(self, task: Task, run_id: str) -> bool:
        """Whether another run than this one may still have on the system what is held back in this task: an input with these lines, of its
        own or of another task, or an argument of its own, which the program can have written down."""
        tests = task.agreement.tests
        held = {test.content for test in tests if not test.shown} - {None}
        with self._store._lock:
            rows = self._store._db.execute("SELECT task, test, held FROM run WHERE there AND id <> ? AND (held IS NOT NULL OR task = ?)",
                                           (run_id, task.id)).fetchall()
        return any(row["held"] in held or (row["task"] == task.id and not tests[row["test"]].shown and tests[row["test"]].argument != "")
                   for row in rows)

    def _write(self, sql: str, *values: Any) -> int:
        with self._store._writing() as db:
            return db.execute(sql, values).rowcount
