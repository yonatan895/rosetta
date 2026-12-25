"""The tasks of the coding loop: one SQLite file, one process that writes it (ADR-0028).

Every act is a row before it is done, so a process that is killed anywhere finds out what it may have begun. The rules that
must hold whatever the code does are rules of the database: an agreement, a program, a sent job and its evidence never
change, a task goes one way, and one run at a time is open. A user's calls name the owner; only the one worker sees all tasks.
"""

from __future__ import annotations

import contextlib
import fcntl
import secrets
import sqlite3
import string
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from rosetta.coding_loop.agreement import Agreement, checksum
from rosetta.coding_loop.evidence import Evidence, Ran, Unknown
from rosetta.coding_loop.limits import Limits
from rosetta.coding_loop.standing import furthest

SCHEMA_VERSION = 1
_BUSY_TIMEOUT_MS = 5000
_DAY_S = 86400.0
# After this time a run that is not known to have ended is cleaned like any other, and what is still there is an operator's to look at.
LOST_S = _DAY_S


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
    OTHER_TESTS = "other_tests"  # the yes names another checksum than the one of this task
    TOO_MANY_NOW = "too_many_now"
    TOO_MANY_TODAY = "too_many_today"
    TOO_MANY_LEFT = "too_many_left"  # runs that still have data sets on the system: `TaskStore.leftovers` names them
    UNKNOWN = "unknown"  # this owner has no such task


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
    NO_PROGRAM = "no_program"
    NO_ANSWER = "no_answer"
    NO_CONNECTION = "no_connection"
    LOGON = "logon"
    NOT_WRITTEN = "not_written"
    NOT_SENT = "not_sent"
    NOT_STARTED = "not_started"
    OTHER_AGREEMENT = "other_agreement"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS task (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL CHECK (owner <> ''),
    chat TEXT NOT NULL,
    key TEXT NOT NULL,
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
    UNIQUE (owner, key),
    CHECK ((state = 'proposed') = (agreed IS NULL)),
    CHECK ((state = 'ended') = (result IS NOT NULL))
);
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
    runner TEXT NOT NULL,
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
    held INTEGER NOT NULL,
    quiet INTEGER NOT NULL DEFAULT 0,
    number TEXT,
    evidence TEXT,
    UNIQUE (task, version, test),
    CHECK (sent IS NOT NULL OR (number IS NULL AND evidence IS NULL))
);
CREATE TABLE IF NOT EXISTS leftover (
    name TEXT PRIMARY KEY,
    run TEXT NOT NULL REFERENCES run(id),
    since REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS task_of_owner ON task(owner, agreed);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_run ON run((1)) WHERE sent IS NOT NULL AND evidence IS NULL;
CREATE TRIGGER IF NOT EXISTS agreement_fixed
    BEFORE UPDATE OF id, owner, chat, key, agreement, checksum, created ON task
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
        OR OLD.runner <> NEW.runner
    BEGIN SELECT RAISE(ABORT, 'a version cannot change'); END;
CREATE TRIGGER IF NOT EXISTS run_fixed BEFORE UPDATE ON run
    WHEN OLD.evidence IS NOT NULL OR OLD.id <> NEW.id OR OLD.task <> NEW.task OR OLD.version <> NEW.version
        OR OLD.test <> NEW.test OR OLD.secret <> NEW.secret OR (OLD.sent IS NOT NULL AND OLD.sent IS NOT NEW.sent)
        OR (OLD.sent IS NOT NULL AND OLD.quiet <> NEW.quiet) OR (OLD.number IS NOT NULL AND OLD.number IS NOT NEW.number)
    BEGIN SELECT RAISE(ABORT, 'a run cannot change'); END;
"""


@dataclass(frozen=True, slots=True)
class Version:
    n: int
    program: str
    runner: str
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


@dataclass(frozen=True, slots=True)
class Leftover:
    """A data set of a run that was there when the runs were last cleaned up."""

    name: str
    run: str
    number: str | None
    since: float


@dataclass(frozen=True, slots=True)
class Task:
    """All that is known of one task. The owner's view and the worker's are the same."""

    id: str
    owner: str
    chat: str
    agreement: Agreement
    checksum: str
    state: str
    started: float | None
    stop: bool
    end: End | None
    why: Why | None
    calls: int
    fault: str | None  # why the last model call gave no version
    faults: int  # how many calls in a row gave none
    versions: tuple[Version, ...]
    runs: tuple[Run, ...]
    left: tuple[str, ...]  # the data sets of its runs that are still on the system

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
            latest = self._db.execute(
                "SELECT max(at) FROM (SELECT max(created, coalesce(agreed, 0), coalesce(started, 0), coalesce(ended, 0)) AS at"
                " FROM task UNION ALL SELECT max(made) FROM call UNION ALL SELECT max(sent) FROM run)").fetchone()[0]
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

    # What a user does. Every call names the owner.

    def propose(self, owner: str, chat: str, key: str, agreement: Agreement) -> Task:
        """Store what will be shown. `NotUsable` when its tests cannot tell a right program from an idle one. The same `key` again, as
        after a lost reply, gives the task that is there."""
        agreement.check()
        with self._writing() as db:
            db.execute("INSERT INTO task (id, owner, chat, key, agreement, checksum, created) VALUES (?, ?, ?, ?, ?, ?, ?)"
                       " ON CONFLICT (owner, key) DO NOTHING",
                       (secrets.token_hex(16), owner, chat, key, agreement.text, agreement.checksum, self.now()))
            row = db.execute("SELECT id FROM task WHERE owner = ? AND key = ?", (owner, key)).fetchone()
        found = self.task(owner, row["id"])
        assert found is not None
        return found

    def agree(self, owner: str, task_id: str, seen: str) -> Yes:
        """The user's yes to the agreement whose checksum is `seen`."""
        now = self.now()
        with self._writing() as db:
            row = db.execute("SELECT state, checksum FROM task WHERE id = ? AND owner = ?", (task_id, owner)).fetchone()
            if row is None:
                return Yes.UNKNOWN
            if row["checksum"] != seen:
                return Yes.OTHER_TESTS
            if row["state"] != "proposed":
                return Yes.ALREADY
            working, today = db.execute(
                "SELECT count(*) FILTER (WHERE state = 'working'), count(*) FILTER (WHERE agreed > ?) FROM task WHERE owner = ?",
                (now - _DAY_S, owner)).fetchone()
            if working >= self.limits.tasks_at_a_time:
                return Yes.TOO_MANY_NOW
            if today >= self.limits.tasks_a_day:
                return Yes.TOO_MANY_TODAY
            if db.execute("SELECT count(DISTINCT run.task) FROM leftover JOIN run ON run.id = leftover.run"
                          ).fetchone()[0] >= self.limits.tasks_left_over:
                return Yes.TOO_MANY_LEFT
            db.execute("UPDATE task SET state = 'working', agreed = ? WHERE id = ?", (now, task_id))
        return Yes.STARTED

    def stop(self, owner: str, task_id: str) -> bool:
        """The user's stop. Once this returned True, no job is sent for the task but one whose sending is stored already."""
        with self._writing() as db:
            return db.execute("UPDATE task SET stop = 1 WHERE id = ? AND owner = ? AND state = 'working'",
                              (task_id, owner)).rowcount == 1

    def task(self, owner: str, task_id: str) -> Task | None:
        return self._read("id = ? AND owner = ?", (task_id, owner))

    def latest(self, owner: str, chat: str) -> Task | None:
        return self._read("owner = ? AND chat = ? ORDER BY rowid DESC LIMIT 1", (owner, chat))

    # What needs no owner, because it shows nothing

    def purge(self) -> int:
        """Delete every task that is older than `keep_days` and not at work, with all that belongs to it. How many went. One that has
        data sets on the system stays until they are gone, because only its rows name them."""
        oldest = self.now() - self.limits.keep_days * _DAY_S
        with self._writing() as db:
            gone = db.execute("DELETE FROM task WHERE state <> 'working' AND coalesce(ended, created) < ? AND id NOT IN"
                              " (SELECT run.task FROM leftover JOIN run ON run.id = leftover.run)", (oldest,)).rowcount
        with self._lock:
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # it still holds pages from before
        return gone

    def leftovers(self) -> tuple[Leftover, ...]:
        """What runs of all users still have on the system, the oldest first."""
        with self._lock:
            rows = self._db.execute("SELECT name, run, number, since FROM leftover JOIN run ON run.id = run ORDER BY since, name")
            return tuple(Leftover(row["name"], row["run"], row["number"], row["since"]) for row in rows)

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
            left = self._db.execute("SELECT name FROM leftover JOIN run ON run.id = leftover.run WHERE run.task = ? ORDER BY name",
                                    (row["id"],)).fetchall()
        if checksum(row["agreement"]) != row["checksum"]:
            raise Damaged(row["id"])
        # A call without a fault gave a version, or was cut off with its process.
        since = max((version["call"] for version in versions), default=0)
        faults = [call["fault"] for call in calls if call["n"] > since and call["fault"]]
        return Task(
            id=row["id"], owner=row["owner"], chat=row["chat"], agreement=Agreement.from_text(row["agreement"]),
            checksum=row["checksum"], state=row["state"], started=row["started"], stop=bool(row["stop"]),
            end=End(row["result"]) if row["result"] else None, why=Why(row["why"]) if row["why"] else None,
            calls=len(calls), fault=faults[-1] if faults else None, faults=len(faults),
            versions=tuple(Version(v["n"], v["program"], v["runner"], v["finding"], v["score"]) for v in versions),
            runs=tuple(Run(r["id"], r["version"], r["test"], r["secret"], r["sent"], r["number"],
                           Evidence.from_text(r["evidence"]) if r["evidence"] else None, bool(r["quiet"])) for r in runs),
            left=tuple(one["name"] for one in left))


class Work:
    """What the one worker does. Each method is one transaction."""

    def __init__(self, store: TaskStore) -> None:
        self._store = store

    def now(self) -> float:
        return self._store.now()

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

    def add_version(self, task_id: str, call: int, program: str, runner: str) -> None:
        self._write("INSERT INTO version (task, n, call, program, runner)"
                    " SELECT ?1, count(*) + 1, ?2, ?3, ?4 FROM version WHERE task = ?1", task_id, call, program, runner)

    def judge(self, task_id: str, version: int, finding: str, score: int) -> None:
        self._write("UPDATE version SET finding = ?, score = ? WHERE task = ? AND n = ?", finding, score, task_id, version)

    def add_run(self, task_id: str, version: int, test: int, *, held: bool) -> None:
        # The third character is a letter, so that no id reads as a job's number, J and seven digits.
        letters, chars = string.ascii_uppercase, string.ascii_uppercase + string.digits
        run_id = f"J{secrets.choice(chars)}{secrets.choice(letters)}{''.join(secrets.choice(chars) for _ in range(5))}"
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
        self._write("UPDATE run SET evidence = ? WHERE id = ?", evidence.text, run_id)

    def end(self, task_id: str, end: End, why: Why | None = None) -> None:
        """A stop of the user that is stored by now counts before a reason of the loop."""
        self._write("UPDATE task SET state = 'ended', ended = ?1, result = iif(stop AND ?2 = 'stopped', 'by_user', ?2),"
                    " why = iif(stop, NULL, ?3) WHERE id = ?4", self.now(), end.value, why.value if why else None, task_id)

    def abandon(self, task_id: str) -> None:
        """End a task whose agreement cannot be read any more; nothing is known of a run that is open."""
        with self._store._writing() as db:
            db.execute("UPDATE run SET evidence = ? WHERE task = ? AND sent IS NOT NULL AND evidence IS NULL",
                       (Evidence(Ran.NOT_KNOWN, unknown=Unknown.RECORDS).text, task_id))
            db.execute("UPDATE task SET state = 'ended', ended = ?, result = ?, why = ? WHERE id = ?",
                       (self.now(), End.STOPPED.value, Why.OTHER_AGREEMENT.value, task_id))

    def left(self) -> tuple[frozenset[str], frozenset[str]]:
        """The runs whose data sets nobody needs any more, and the runs of the last day whose jobs may still run. A run whose end is
        still looked for is in neither."""
        with self._store._lock:
            rows = self._store._db.execute("SELECT id, sent, evidence FROM run WHERE sent IS NULL OR evidence IS NOT NULL").fetchall()
        recent = self.now() - LOST_S
        lost = frozenset(row["id"] for row in rows if row["sent"] is not None and row["sent"] > recent
                         and Evidence.from_text(row["evidence"]).ran is Ran.NOT_KNOWN)
        return frozenset(row["id"] for row in rows) - lost, lost

    def leave(self, names: Mapping[str, str], *, whole: bool) -> tuple[Leftover, ...]:
        """Store the data sets that are still there, each with its run. `whole`: there are no others. Those that were not known yet."""
        known = {one.name for one in self._store.leftovers()}
        with self._store._writing() as db:
            if whole:
                db.executemany("DELETE FROM leftover WHERE name = ?", [(name,) for name in known - names.keys()])
            db.executemany("INSERT OR IGNORE INTO leftover (name, run, since) VALUES (?, ?, ?)",
                           [(name, run, self.now()) for name, run in names.items()])
        return tuple(one for one in self._store.leftovers() if one.name not in known)

    def leftovers(self) -> tuple[Leftover, ...]:
        return self._store.leftovers()

    def held_input_left(self) -> bool:
        """Whether a run of a test that is held back still has data sets on the system."""
        with self._store._lock:
            return self._store._db.execute("SELECT 1 FROM leftover JOIN run ON run.id = leftover.run WHERE held LIMIT 1").fetchone() is not None

    def _write(self, sql: str, *values: Any) -> int:
        with self._store._writing() as db:
            return db.execute(sql, values).rowcount
