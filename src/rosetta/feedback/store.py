"""Feedback store (ADR-0005): SQLite in WAL mode, one process the sole writer.

The first answer record per request_id wins, so a replay cannot rewrite what was
rated; a rating attaches only to an existing answer. Question and answer text
live here and nowhere else (never in logs or traces).
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple, Self, get_args
from urllib.parse import quote

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA_VERSION = 1
_BUSY_TIMEOUT_MS = 5000  # sqlite3.connect's default; restored after the purge checkpoint

# The one owner of the feedback vocabularies: metrics labels and the rating
# request derive from these. "console" stays an endpoint value: records written
# by the retired operator console (ADR-0018) stay readable until retention drops them.
RatingValue = Literal["good", "neutral", "bad"]
Reason = Literal["wrong", "incomplete", "missing_or_wrong_citation", "should_have_declined",
                 "wrongly_declined", "too_slow", "other"]
Endpoint = Literal["answer", "answer_stream", "chat", "chat_stream", "console"]
RATINGS: tuple[str, ...] = get_args(RatingValue)
REASONS: tuple[str, ...] = get_args(Reason)
ENDPOINTS: tuple[str, ...] = get_args(Endpoint)
REQUEST_ID_PATTERN = r"[0-9a-f]{12}"  # the agent's server-minted request id
REQUEST_ID_RE = re.compile(REQUEST_ID_PATTERN)
COMMENT_MAX_CHARS = 2000

Scalar = int | float | str | bool | None

# Live and failed turns (ADR-0005): the agent marks such a record in its telemetry, under this
# key and with one of these values, so neither the schema nor the export format changes and a
# release from before the mark still opens the store. They are kept for this many days at most,
# whatever the agent's key says now, and never longer than the general window.
RECORD_CLASS_KEY = "record_class"
RecordClass = Literal["live", "failed"]
RECORD_CLASSES: tuple[str, ...] = get_args(RecordClass)
LIVE_AND_FAILED_DAYS = 90
# The mark as `record_answer` and `import_records` write it. A quote inside a telemetry value is
# escaped there, so no value can be taken for it.
_MARK_SQL = f"instr(telemetry, '\"{RECORD_CLASS_KEY}\": \"') > 0"


def is_live_or_failed(telemetry: dict[str, Any]) -> bool:
    """Whether the record is one of a live or a failed turn."""
    return isinstance(telemetry.get(RECORD_CLASS_KEY), str)


def kept_days(telemetry: dict[str, Any], retention_days: int) -> int:
    """How many days the record is kept, of a general window of `retention_days`."""
    return min(LIVE_AND_FAILED_DAYS, retention_days) if is_live_or_failed(telemetry) else retention_days


def _distinct(reasons: list[str]) -> list[str]:
    if len(set(reasons)) != len(reasons):
        raise ValueError("reasons must be distinct")
    return reasons


# Distinct reason codes; the rating request and the stored rating share it,
# so one cannot accept what the other refuses.
Reasons = Annotated[list[Reason], AfterValidator(_distinct), Field(max_length=len(REASONS))]


def _request_id(value: str) -> str:
    if not REQUEST_ID_RE.fullmatch(value):
        raise ValueError("request_id must be the agent's 12-hex request id")
    return value


# What a replay needs beside the question (ADR-0005, replay of rated answers). One part holds at most
# this much of a chat, and this many excerpts; one that would hold more says so instead.
REPLAY_MAX_CHARS = 64_000
REPLAY_MAX_EXCERPTS = 1_000
# Why a part holds nothing to replay: the turn or its chat used a live source, the question had an image
# or a caller's own telemetry text (neither is stored), nothing shows that the earlier answers of the chat
# are the agent's own and used none (`_proven`), the chat was too long, or its text could not be screened
# for passwords.
NotKept = Literal["live_source", "image", "splunk_context", "origin_unknown", "too_long", "not_screened"]


class ReplayMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: str


class ReplayExcerpt(BaseModel):
    """One supplied excerpt by its chunk id: the digest of its text and the range of it that the prompt
    held, never the text."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(max_length=64)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    # The kind of first place it held in a request for a script. An approved script ("shelf") is the text
    # of its whole file under the id of its first passage.
    placed_as: Literal["guidance", "shelf", "example"] | None = None
    # The languages that its label named, in such a request that named two; a record without them has no such field.
    placed_for: str | None = Field(
        default=None, pattern=r"^(?:JCL|REXX|HLASM|C)(?:, (?:JCL|REXX|HLASM|C))?$", exclude_if=lambda value: value is None)


class ReplayPart(BaseModel):
    """The input of one answer as its model got it. With `not_kept` set it holds nothing else."""

    model_config = ConfigDict(extra="forbid")

    not_kept: NotKept | None = None
    # The earlier messages as they stood in the prompt.
    history: list[ReplayMessage] = Field(default_factory=list)
    excerpts: list[ReplayExcerpt] = Field(default_factory=list, max_length=REPLAY_MAX_EXCERPTS)
    # What the request asked for beside the question; its answer level is in the telemetry.
    product: str | None = None
    version: str | None = None
    reasoning_effort: str | None = Field(default=None, max_length=32)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, allow_inf_nan=False)
    research_mode: bool = False
    # The answer came from a tool-research turn (over the manuals alone, or the part is not kept).
    tool_research: bool = False
    # The digest of the system prompt.
    prompt_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    def chars(self) -> int:
        return sum(len(text) for text in (
            *(m.content for m in self.history), self.product or "", self.version or ""))

    @model_validator(mode="after")
    def _bounded(self) -> Self:
        if self.chars() > REPLAY_MAX_CHARS:
            raise ValueError("the replay part is longer than its limit")
        if self.not_kept is not None and (self.history or self.excerpts):
            raise ValueError("a part that was not kept holds nothing")
        return self


class AnswerRecord(BaseModel):
    """One finalized answer as the agent produced it."""

    request_id: str
    endpoint: Endpoint
    query: str
    answer: str
    script: str | None = None
    citations: list[str] = Field(default_factory=list)
    # Citations of the excerpts actually supplied to the model, so analysis
    # can tell a retrieval miss from a reader miss.
    supplied: list[str] = Field(default_factory=list)
    # Numeric/label telemetry only, never text, so the shape stays log-safe.
    telemetry: dict[str, Scalar] = Field(default_factory=dict)
    # Epoch seconds (agent clock) the retention window counts from; None means
    # receipt time.
    finalized_at: float | None = None
    # Only with FEEDBACK_REPLAY_ENABLED; absent from what is sent, stored and exported otherwise.
    replay: ReplayPart | None = None
    # With the part alone, and only on the way to the store (`_proven`): the digest of the chat before the
    # question, "" when the question was its first message and None when the agent cannot say; and that of
    # the chat with this answer, None when a later turn may not build on it.
    chat_before: str | None = Field(default=None, exclude=True, pattern=r"^([0-9a-f]{64})?$")
    chat_after: str | None = Field(default=None, exclude=True, pattern=r"^[0-9a-f]{64}$")

    @field_validator("request_id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        return _request_id(v)

    def sent(self) -> dict[str, Any]:
        """The body of `POST /v1/answers`: without a replay part, that of before the part existed."""
        if self.replay is None:
            return self.model_dump(exclude={"replay"})
        return {**self.model_dump(), "chat_before": self.chat_before, "chat_after": self.chat_after}


class Rating(BaseModel):
    """One human rating of a recorded answer. No rater identity: attribution
    waits for proven header provenance, so an extra field is refused."""

    model_config = ConfigDict(extra="forbid")

    request_id: str
    rating: RatingValue
    reasons: Reasons = Field(default_factory=list)
    comment: str = Field(default="", max_length=COMMENT_MAX_CHARS)

    @field_validator("request_id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        return _request_id(v)


class UnknownAnswerError(LookupError):
    """A rating named a request_id with no recorded answer."""


class StoreSchemaError(RuntimeError):
    """The store file was written by an unsupported schema version."""


class ImportConflictError(Exception):
    """An import met rows that differ from the target's; nothing was written.
    `counts` is the plan (numbers only, never row content)."""

    def __init__(self, counts: dict[str, int]) -> None:
        super().__init__("import conflicts")
        self.counts = counts


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS answers (
    request_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    endpoint TEXT NOT NULL,
    query TEXT NOT NULL,
    answer TEXT NOT NULL,
    script TEXT,
    citations TEXT NOT NULL,
    supplied TEXT NOT NULL,
    telemetry TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ratings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE REFERENCES answers(request_id) ON DELETE CASCADE,
    created_at REAL NOT NULL,
    rating TEXT NOT NULL,
    reasons TEXT NOT NULL,
    comment TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS answers_created ON answers(created_at);
"""

# Made with the first replay part, so a store without one stays byte for byte what it was. The number
# above stays too: a release from before this table opens the store, ignores the table, and its purge
# removes a part with its answer through the cascade.
_REPLAY_SCHEMA = ("""
CREATE TABLE IF NOT EXISTS replays (
    request_id TEXT PRIMARY KEY REFERENCES answers(request_id) ON DELETE CASCADE,
    part TEXT NOT NULL,
    chat TEXT
)
""", "CREATE INDEX IF NOT EXISTS replays_chat ON replays(chat)")

_ANSWER_COLUMNS = ("request_id, created_at, endpoint, query, answer, script, citations, supplied,"
                   " telemetry")
_RATING_COLUMNS = "request_id, created_at, rating, reasons, comment"


def _answer_row(row: tuple[Any, ...]) -> dict[str, Any]:
    keys = ("request_id", "created_at", "endpoint", "query", "answer", "script", "citations",
            "supplied", "telemetry")
    out = dict(zip(keys, row, strict=True))
    for key in ("citations", "supplied", "telemetry"):
        out[key] = json.loads(out[key])
    return out


def _has_replays(db: sqlite3.Connection) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='replays'").fetchone() is not None


def _keep_replay(db: sqlite3.Connection, request_id: str, part: dict[str, Any], chat: str | None = None) -> None:
    for statement in _REPLAY_SCHEMA:
        db.execute(statement)
    db.execute("INSERT INTO replays (request_id, part, chat) VALUES (?, ?, ?)",
               (request_id, json.dumps(part, ensure_ascii=False, sort_keys=True), chat))


def _proven(db: sqlite3.Connection, record: AnswerRecord) -> bool:
    """Whether every earlier answer of the record's chat is the agent's own, used no live source, and
    none was dropped or changed on the way. The chat before the question must be, message for message,
    the chat of a stored answer and that answer; that one was held to the same, back to the first
    question. An answer that used a live source leaves no such digest, nor does one never recorded."""
    if not record.chat_before:
        return record.chat_before == ""
    return _has_replays(db) and db.execute(
        "SELECT 1 FROM replays WHERE chat = ? LIMIT 1", (record.chat_before,)).fetchone() is not None


def _read_answer(db: sqlite3.Connection, request_id: str, *, with_replay: bool = True) -> dict[str, Any] | None:
    """One answer, with its replay part if it has one: a key that an answer without one does not have."""
    row = db.execute(f"SELECT {_ANSWER_COLUMNS} FROM answers WHERE request_id = ?", (request_id,)).fetchone()
    if row is None:
        return None
    answer = _answer_row(row)
    if with_replay and _has_replays(db) and (part := db.execute(
            "SELECT part FROM replays WHERE request_id = ?", (request_id,)).fetchone()) is not None:
        answer["replay"] = json.loads(part[0])
    return answer


def without_replay(answer: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in answer.items() if k != "replay"}


def _rating_row(row: tuple[Any, ...]) -> dict[str, Any]:
    return {"request_id": row[0], "created_at": row[1], "rating": row[2],
            "reasons": json.loads(row[3]), "comment": row[4]}


class Listed(NamedTuple):
    """One answer of a selection, without its text."""

    request_id: str
    live_or_failed: bool
    rated: bool
    replay: bool


class StoreReader:
    """The store of a running service, read one record at a time: it cannot write, its memory does not
    grow with the store, and each read ends at once, so a slow reader defers no purge. A recorded answer
    never changes, so what `listed` names is read later as it was, or is gone when the purge took it."""

    def __init__(self, path: Path) -> None:
        self._db = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, isolation_level=None,
                                   timeout=_BUSY_TIMEOUT_MS / 1000)
        try:
            row = self._db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if row is None or row[0] != str(SCHEMA_VERSION):
                raise StoreSchemaError("feedback store schema is not supported by this version")
        except BaseException:
            self._db.close()
            raise

    def close(self) -> None:
        self._db.close()

    def listed(self, *, rated: str | None = None, request_id: str | None = None) -> list[Listed]:
        """The answers by request id: all, those with this rating, or the one."""
        part = "p.request_id IS NOT NULL" if (parts := _has_replays(self._db)) else "0"
        join = "LEFT JOIN replays p ON p.request_id = a.request_id" if parts else ""
        rows = self._db.execute(
            f"SELECT a.request_id, a.telemetry, r.rating IS NOT NULL, {part} FROM answers a"
            f" LEFT JOIN ratings r ON r.request_id = a.request_id {join}"
            " WHERE (?1 IS NULL OR r.rating = ?1) AND (?2 IS NULL OR a.request_id = ?2) ORDER BY a.request_id",
            (rated, request_id))
        return [Listed(row[0], is_live_or_failed(json.loads(row[1])), bool(row[2]), bool(row[3])) for row in rows]

    def answer(self, request_id: str, *, with_replay: bool) -> dict[str, Any] | None:
        return _read_answer(self._db, request_id, with_replay=with_replay)

    def rating(self, request_id: str) -> dict[str, Any] | None:
        row = self._db.execute(
            f"SELECT {_RATING_COLUMNS} FROM ratings WHERE request_id = ?", (request_id,)).fetchone()
        return None if row is None else _rating_row(row)


def store_in_use(path: Path) -> bool:
    """True when another connection holds the store file right now.

    A point-in-time, non-writing lock probe (unreliable across hosts or on NFS);
    it supports, never replaces, stopping the service first."""
    db = sqlite3.connect(str(path), isolation_level=None, timeout=0)
    try:
        db.execute("PRAGMA locking_mode=EXCLUSIVE")
        db.execute("SELECT count(*) FROM sqlite_master").fetchall()
        db.execute("BEGIN EXCLUSIVE")
        db.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError:
        return True
    finally:
        db.close()


class FeedbackStore:
    """Thread-safe single-connection store; the owning process is the only
    writer (WAL lets a read-only export run alongside)."""

    def __init__(self, path: Path, *, clock: Any = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None,
                                   timeout=_BUSY_TIMEOUT_MS / 1000)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA synchronous=NORMAL")
        # Deleted or replaced content is overwritten, not left in free pages:
        # retention (ADR-0005) must hold on disk, not only for reads.
        self._db.execute("PRAGMA secure_delete=ON")
        with self._lock:
            self._db.executescript(_SCHEMA)
            row = self._db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if row is None:
                self._db.execute("INSERT INTO meta VALUES ('schema', ?)", (str(SCHEMA_VERSION),))
            elif row[0] != str(SCHEMA_VERSION):
                raise StoreSchemaError("feedback store schema is not supported by this version")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def record_answer(self, record: AnswerRecord) -> bool:
        """Insert once, with its replay part if it has one; of a chat that is not `_proven` that part is
        only the reason. Returns False when the request_id is already recorded."""
        with self._lock:
            if record.replay is None:
                return self._insert_unlocked(record)
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if inserted := self._insert_unlocked(record):
                    part, chat = record.replay, record.chat_after
                    if not _proven(self._db, record):
                        part, chat = part if part.not_kept else ReplayPart(not_kept="origin_unknown"), None
                    _keep_replay(self._db, record.request_id, part.model_dump(), chat)
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
            return inserted

    def _insert_unlocked(self, record: AnswerRecord) -> bool:
        cursor = self._db.execute(
            "INSERT INTO answers (request_id, created_at, endpoint, query, answer, script,"
            " citations, supplied, telemetry) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT DO NOTHING",
            (record.request_id,
             record.finalized_at if record.finalized_at is not None else self._clock(),
             record.endpoint, record.query, record.answer, record.script,
             json.dumps(record.citations), json.dumps(record.supplied),
             json.dumps(record.telemetry, sort_keys=True)),
        )
        return cursor.rowcount == 1

    def add_rating(self, rating: Rating) -> int:
        """Attach or replace the answer's single rating, keeping its id; raises
        UnknownAnswerError for an unknown request id."""
        with self._lock:
            known = self._db.execute(
                "SELECT 1 FROM answers WHERE request_id = ?", (rating.request_id,)
            ).fetchone()
            if known is None:
                raise UnknownAnswerError(rating.request_id)
            self._db.execute(
                "INSERT INTO ratings (request_id, created_at, rating, reasons, comment)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (request_id) DO UPDATE SET"
                " created_at = excluded.created_at, rating = excluded.rating,"
                " reasons = excluded.reasons, comment = excluded.comment",
                (rating.request_id, self._clock(), rating.rating, json.dumps(rating.reasons),
                 rating.comment),
            )
            row = self._db.execute(
                "SELECT id FROM ratings WHERE request_id = ?", (rating.request_id,)
            ).fetchone()
            return int(row[0])

    def answer(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            return _read_answer(self._db, request_id)

    def rating(self, request_id: str) -> dict[str, Any] | None:
        """The answer's single rating (latest submission), or None."""
        with self._lock:
            r = self._db.execute(
                "SELECT id, created_at, rating, reasons, comment FROM ratings"
                " WHERE request_id = ?", (request_id,)
            ).fetchone()
        if r is None:
            return None
        return {"id": r[0], "created_at": r[1], "rating": r[2], "reasons": json.loads(r[3]),
                "comment": r[4]}

    def is_empty(self) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM answers LIMIT 1").fetchone() is None

    def import_records(self, answers: list[dict[str, Any]], ratings: list[dict[str, Any]], *,
                       keep_existing: bool = False, retention_days: int = 180) -> dict[str, int]:
        """Restore validated export rows all-or-nothing, mirroring the live rules.

        Any conflict raises ImportConflictError unless `keep_existing` (target rows
        win); a newer differing rating replaces. Returns counts only."""
        counts = {"inserted": 0, "duplicate": 0, "conflict": 0, "superseded": 0, "expired": 0}
        now = self._clock()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                skipped: set[str] = set()
                for a in answers:
                    existing = _read_answer(self._db, a["request_id"])
                    if existing is None:
                        self._db.execute(
                            "INSERT INTO answers (request_id, created_at, endpoint, query, answer,"
                            " script, citations, supplied, telemetry) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (a["request_id"], a["created_at"], a["endpoint"], a["query"], a["answer"],
                             a["script"], json.dumps(a["citations"]), json.dumps(a["supplied"]),
                             json.dumps(a["telemetry"], sort_keys=True)))
                        if "replay" in a:
                            _keep_replay(self._db, a["request_id"], a["replay"])
                        counts["inserted"] += 1
                        counts["expired"] += (
                            a["created_at"] < now - kept_days(a["telemetry"], retention_days) * 86400)
                    elif existing == a or without_replay(existing) == without_replay(a) and (
                            "replay" not in a or "replay" not in existing):
                        # The same answer, once with its replay part: what one side has is kept.
                        if "replay" in a and "replay" not in existing:
                            _keep_replay(self._db, a["request_id"], a["replay"])
                        counts["duplicate"] += 1
                    else:
                        counts["conflict"] += 1
                        skipped.add(a["request_id"])
                for r in ratings:
                    if r["request_id"] in skipped:
                        counts["conflict"] += 1
                        continue
                    if self._db.execute("SELECT 1 FROM answers WHERE request_id = ?",
                                        (r["request_id"],)).fetchone() is None:
                        raise UnknownAnswerError(r["request_id"])
                    row = self._db.execute(
                        f"SELECT {_RATING_COLUMNS} FROM ratings WHERE request_id = ?",
                        (r["request_id"],)).fetchone()
                    values = (r["created_at"], r["rating"], json.dumps(r["reasons"]), r["comment"])
                    if row is None:
                        self._db.execute(
                            "INSERT INTO ratings (request_id, created_at, rating, reasons, comment)"
                            " VALUES (?, ?, ?, ?, ?)", (r["request_id"], *values))
                        counts["inserted"] += 1
                    elif _rating_row(row) == r:
                        counts["duplicate"] += 1
                    elif r["created_at"] > row[1]:
                        self._db.execute(
                            "UPDATE ratings SET created_at = ?, rating = ?, reasons = ?, comment = ?"
                            " WHERE request_id = ?", (*values, r["request_id"]))
                        counts["inserted"] += 1
                    elif r["created_at"] < row[1]:
                        counts["superseded"] += 1
                    else:
                        counts["conflict"] += 1
                if counts["conflict"] and not keep_existing:
                    raise ImportConflictError(counts)
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")
        return counts

    def answer_labels(self, request_id: str) -> tuple[str, str | None] | None:
        """Bounded labels of a recorded answer (endpoint, verification state)
        for metrics, without reading its text."""
        with self._lock:
            row = self._db.execute(
                "SELECT endpoint, telemetry FROM answers WHERE request_id = ?", (request_id,)
            ).fetchone()
        if row is None:
            return None
        state = json.loads(row[1]).get("verification_state")
        return row[0], state if isinstance(state, str) else None

    def purge(self, *, retention_days: int) -> dict[str, int | bool]:
        """Delete answers (cascading ratings) past retention, those of live and failed turns past
        their own shorter one (`kept_days`), then truncate the WAL.

        Idempotent: a concurrent reader yields `wal_truncated: false` at once,
        without a busy wait that would stall writers."""
        if retention_days < 1:
            raise ValueError("retention_days must be at least 1")
        now = self._clock()
        cutoffs = (now - retention_days * 86400, now - min(LIVE_AND_FAILED_DAYS, retention_days) * 86400)
        expired = f"created_at < ? OR (created_at < ? AND {_MARK_SQL})"
        with self._lock:
            ratings = self._db.execute(
                "SELECT COUNT(*) FROM ratings WHERE request_id IN"
                f" (SELECT request_id FROM answers WHERE {expired})", cutoffs
            ).fetchone()[0]
            answers = self._db.execute(f"DELETE FROM answers WHERE {expired}", cutoffs).rowcount
            # The WAL still holds pre-delete page images; a held read snapshot
            # makes TRUNCATE busy, so do not wait (writers share this lock).
            self._db.execute("PRAGMA busy_timeout=0")
            try:
                busy = self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            finally:
                self._db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        return {"answers": int(answers), "ratings": int(ratings), "wal_truncated": busy == 0}
