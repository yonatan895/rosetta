"""The log of the goals: one table that is only added to, and the only state (ADR-0029).

What a task is, what the model is sent, what may run and what a user is shown are all computed from its rows. Every row is written
before anything acts on it, so a worker that was killed goes on from its rows.

Rows of another form have a file of their own, and no code turns one form into another: it could turn a decision of a user around. So each
release finds its own tasks as it left them, also on the way back.
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterable
from contextlib import closing, suppress
from pathlib import Path
from typing import Any, NamedTuple

SCHEMA = 2  # of the rows and what stands in them; the first form lies at the path of the store itself
COPY = "copy "  # begins the kind of a row that holds the text of a copy (goals/copies.py), one kind for each
TURN = ("question", "goes_on")  # a word of its user, with which the task works again: for the model, or only to go on where it was


class LogHeld(RuntimeError):
    """Another worker has the log, or it was written by another version."""


class Row(NamedTuple):
    kind: str
    body: Any
    at: float


class Log:
    """Rows of a task are never changed; a task is only dropped as a whole."""

    def __init__(self, path: str, clock: Callable[[], float] = time.time) -> None:
        """The lock at `path` is that of every form, so one worker at a time has the claim, whatever its release."""
        self.clock, self._first = clock, path
        self._lock = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self._lock)
            raise LogHeld("another worker has the log of the goals") from None
        self._db = sqlite3.connect(f"{path}.{SCHEMA}", isolation_level=None)
        for line in ("PRAGMA journal_mode=WAL", "PRAGMA synchronous=FULL", "PRAGMA secure_delete=ON",
                     ("CREATE TABLE IF NOT EXISTS row (task TEXT, n INTEGER, at REAL NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, "
                      "PRIMARY KEY (task, n)) WITHOUT ROWID")):
            self._db.execute(line)
        found = self._db.execute("PRAGMA user_version").fetchone()[0]
        if found not in (0, SCHEMA):
            self.close()
            raise LogHeld("the log of the goals was written by another version")
        self._db.execute(f"PRAGMA user_version = {SCHEMA}")

    def close(self) -> None:
        self._db.close()
        os.close(self._lock)

    def drop_first_form(self, keep_s: float) -> bool:
        """Remove the store of the first form once its newest row is older than this; whether it did. It is only read, and with what a worker that was
        killed left beside it. `sqlite3.Error` where it cannot be read."""
        store, waits = Path(self._first).absolute(), Path(f"{self._first}-wal")
        if not store.exists():
            return False
        with closing(sqlite3.connect(f"{store.as_uri()}?mode=ro{'' if waits.exists() else '&immutable=1'}", uri=True)) as found:  # else it makes files there
            newest_ = found.execute("SELECT max(at) FROM row").fetchone()[0]
        if newest_ is not None and self.clock() - newest_ <= keep_s:
            return False
        for file in (waits, Path(f"{self._first}-shm"), store):  # the store last: without its newest rows it is only older
            with suppress(FileNotFoundError):
                file.unlink()
        return True

    def add(self, task: str, *rows: tuple[str, Any]) -> None:
        """All of the rows, or none."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            for kind, body in rows:
                self._db.execute("INSERT INTO row SELECT ?, coalesce(max(n), -1) + 1, ?, ?, ? FROM row WHERE task = ?",
                                 (task, self.clock(), kind, json.dumps(body, ensure_ascii=False), task))
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def rows(self, task: str, *kinds: str) -> list[Row]:
        """The rows of a task in their order, all of them or those of these kinds. The text of a copy comes only when it is asked for by its
        kind: every round of a task reads all the others."""
        only = f"IN ({','.join('?' * len(kinds))})" if kinds else f"NOT LIKE '{COPY}%'"
        return [Row(kind, json.loads(body), at) for kind, body, at in
                self._db.execute(f"SELECT kind, body, at FROM row WHERE task = ? AND kind {only} ORDER BY n", (task, *kinds))]

    def all(self, *kinds: str) -> list[tuple[str, Row]]:
        """The rows of these kinds of every task, in the order in which they were written in each."""
        return [(task, Row(kind, json.loads(body), at)) for task, kind, body, at in self._db.execute(
            f"SELECT task, kind, body, at FROM row WHERE kind IN ({','.join('?' * len(kinds))}) ORDER BY task, n", kinds)]

    def drop(self, tasks: Iterable[str]) -> None:
        self._db.executemany("DELETE FROM row WHERE task = ?", [(task,) for task in tasks])
        self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # else the text stays in the second file of the store


def of(rows: Iterable[Row], *kinds: str) -> list[Any]:
    """The bodies of the rows of these kinds."""
    return [row.body for row in rows if row.kind in kinds]


def newest(rows: Iterable[Row], kind: str) -> Any | None:
    return next(iter(reversed(of(rows, kind))), None)


def since(rows: list[Row], *kinds: str) -> list[Row]:
    """From the newest row of these kinds on; all rows when there is none."""
    return rows[max((at for at, row in enumerate(rows) if row.kind in kinds), default=0):]
