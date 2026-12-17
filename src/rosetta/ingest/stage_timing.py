"""Stage timing for an ingest run (docs/ingest.md#stage-timing): one JSON line per stage as
it completes and one summary when the run ends, also when it fails.

`run_timing` opens the run (once, in `run_ingest.run`); `stage` times one stage of it. Stages
are flat: each one's seconds are its own wall time and the summary names any time no stage
covered. Code inside a stage adds counts to the open stage with `count`; a parse worker
process, which never sees the parent's stage, returns a `StepClock` with its result instead.
Lines carry names, counts and seconds only: never document text, exception text or keys.
Timing never changes what a run reads, writes or calls, and a stage line is logged even when
no run is open (a direct call in a test)."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

# The ingest run's own logger, as page_workers.log_pass.
log = logging.getLogger("ingest")

_lock = threading.Lock()  # upsert streams are threads: every count goes through it


def _merge(into: dict[str, Any], fields: dict[str, Any]) -> None:
    """Numbers add, nested objects merge, anything else (a name, a flag) is set."""
    for key, value in fields.items():
        if isinstance(value, dict):
            _merge(into.setdefault(key, {}), value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            into[key] = into.get(key, 0) + value
        else:
            into[key] = value


def _rounded(fields: dict[str, Any]) -> dict[str, Any]:
    return {
        key: _rounded(value) if isinstance(value, dict)
        else round(value, 3) if isinstance(value, float) else value
        for key, value in fields.items()
    }


class Stage:
    """One open stage: its name, start and the counts added while it runs."""

    def __init__(self, name: str, fields: dict[str, Any]) -> None:
        self.name = name
        self.fields: dict[str, Any] = {}
        _merge(self.fields, fields)
        self.started = time.monotonic()

    def count(self, **fields: Any) -> None:
        with _lock:
            _merge(self.fields, fields)


class _Run:
    def __init__(self) -> None:
        self.started = time.monotonic()
        self.stages: list[dict[str, Any]] = []
        self.open: list[Stage] = []


_run: _Run | None = None
_open: list[Stage] = []  # stages open outside a run (a direct call), innermost last


def _open_stages() -> list[Stage]:
    return _run.open if _run is not None else _open


@contextmanager
def stage(name: str, **fields: Any) -> Iterator[Stage]:
    """Time one stage; on exit log {"action": "stage", "stage": name, "seconds": wall, ...counts}
    and record it for the run's summary. A stage left by an exception logs "failed": true and
    is the run's failed stage; the exception passes on unchanged."""
    current = Stage(name, fields)
    with _lock:
        _open_stages().append(current)
    failed = False
    try:
        yield current
    except BaseException:
        failed = True
        raise
    finally:
        seconds = time.monotonic() - current.started
        with _lock:
            stack = _open_stages()
            if current in stack:
                stack.remove(current)
            line: dict[str, Any] = {"action": "stage", "stage": name, "seconds": round(seconds, 3)}
            line.update(_rounded(current.fields))
            if failed:
                line["failed"] = True
            if _run is not None:
                entry: dict[str, Any] = {"stage": name, "seconds": round(seconds, 3)}
                if failed:
                    entry["failed"] = True
                _run.stages.append(entry)
        (log.warning if failed else log.info)(json.dumps(line))


def count(**fields: Any) -> None:
    """Add counts to the innermost open stage; nothing when no stage is open."""
    with _lock:
        stack = _open_stages()
        if stack:
            _merge(stack[-1].fields, fields)


@contextmanager
def timed(field: str) -> Iterator[None]:
    """Add the wall seconds of the block to `field` of the open stage (a part of a stage that
    is worth seeing alone, such as the copy's id readback)."""
    started = time.monotonic()
    try:
        yield
    finally:
        count(**{field: time.monotonic() - started})


class StepClock:
    """Seconds per named step of one unit of work (a document in a parse worker or an upsert
    stream), plus counts; picklable, so a worker process returns it with its result."""

    def __init__(self) -> None:
        self.seconds: dict[str, float] = {}
        self.counts: dict[str, int] = {}
        self._mark = time.monotonic()

    def lap(self, step: str) -> None:
        """Add the seconds since the last lap (or the start) to `step`."""
        now = time.monotonic()
        self.seconds[step] = self.seconds.get(step, 0.0) + now - self._mark
        self._mark = now

    def add(self, step: str, seconds: float) -> None:
        self.seconds[step] = self.seconds.get(step, 0.0) + seconds

    def restart(self) -> None:
        """Start the next lap now (time already given to steps by `add`)."""
        self._mark = time.monotonic()

    def tally(self, name: str, n: int) -> None:
        self.counts[name] = self.counts.get(name, 0) + n


class TimedEmbedder:
    """An Embedder that adds the seconds of each dense and sparse call to a StepClock, and the
    endpoint requests a dense call sent when the inner embedder counts them (`requests`).
    It passes every call through unchanged."""

    def __init__(self, inner: Any, clock: StepClock) -> None:
        self._inner = inner
        self._clock = clock

    def dense(self, texts: list[str]) -> Any:
        before = getattr(self._inner, "requests", 0)
        started = time.monotonic()
        try:
            return self._inner.dense(texts)
        finally:
            self._clock.add("dense", time.monotonic() - started)
            self._clock.tally("dense_requests", getattr(self._inner, "requests", 0) - before)

    def sparse(self, texts: list[str]) -> Any:
        started = time.monotonic()
        try:
            return self._inner.sparse(texts)
        finally:
            self._clock.add("sparse", time.monotonic() - started)

    def dense_query(self, queries: list[str]) -> Any:
        return self._inner.dense_query(queries)

    def sparse_query(self, queries: list[str]) -> Any:
        return self._inner.sparse_query(queries)


@contextmanager
def run_timing() -> Iterator[dict[str, Any]]:
    """Open the run's timing; when it ends, by return or exception, log the summary
    {"action": "stages", "result", "total_seconds", "unattributed_seconds", "stages": [...]}
    plus "failed_stage" when the run raised out of a stage (the last stage an exception left).
    The caller sets "exit_code" in the yielded dict; a run that raised, or exits non-zero, has
    result "failed". An exception raised between stages names no stage."""
    global _run
    run = _Run()
    outcome: dict[str, Any] = {"exit_code": None}
    with _lock:
        _run = run
    raised = False
    try:
        yield outcome
    except BaseException:
        raised = True
        raise
    finally:
        total = time.monotonic() - run.started
        with _lock:
            _run = None
        covered = sum(entry["seconds"] for entry in run.stages)
        failed = raised or outcome.get("exit_code") not in (0, None)
        summary: dict[str, Any] = {
            "action": "stages",
            "result": "failed" if failed else "ok",
            "total_seconds": round(total, 3),
            "unattributed_seconds": round(max(total - covered, 0.0), 3),
            "stages": run.stages,
        }
        if raised and run.stages and run.stages[-1].get("failed"):
            summary["failed_stage"] = run.stages[-1]["stage"]
        (log.warning if failed else log.info)(json.dumps(summary))
