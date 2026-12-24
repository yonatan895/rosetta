"""Stage timing for an ingest run (docs/ingest.md#stage-timing): one JSON line per stage as
it completes and one summary when the run ends, also when it fails.

`run_timing` opens the run (once, in `run_ingest.run`); `stage` times one stage of it. Stages
are flat: each one's seconds are its own wall time and the summary names any time no stage
covered. Code inside a stage adds counts to the open stage with `count`; a parse worker
process, which never sees the parent's stage, returns a `StepClock` with its result instead.
Each stage also logs {"action": "stage_start", "stage": name} when it starts, so a run that is
killed, which logs no summary, shows the stage it was in.
Lines carry names, counts and seconds only: never document text, exception text or keys.
Timing never changes what a run reads, writes or calls, and a stage line is logged even when
no run is open (a direct call in a test). An error inside the timing code itself never fails
or alters the run: it logs the one fixed line {"action": "stage_timing_failed"} and the run
goes on."""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

# The ingest run's own logger, as page_workers.log_pass.
log = logging.getLogger("ingest")

_lock = threading.Lock()  # upsert streams are threads: every count goes through it

# The fixed line an error inside the timing code logs: no exception text, no field values.
_FAILED_LINE = json.dumps({"action": "stage_timing_failed"})


def _guarded[**P, R](work: Callable[P, R]) -> Callable[P, R | None]:
    """The timing code's boundary: an exception inside `work` logs the fixed line and returns
    None; it never reaches, fails or alters the run."""

    @functools.wraps(work)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> R | None:
        try:
            return work(*args, **kwargs)
        except Exception:  # noqa: BLE001 - timing must never fail the run it times
            with contextlib.suppress(Exception):  # not even the fixed line may fail the run
                log.warning(_FAILED_LINE)
            return None

    return guarded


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

    def __init__(self, name: str) -> None:
        self.name = name
        self.fields: dict[str, Any] = {}
        self.started = time.monotonic()

    @_guarded
    def count(self, **fields: Any) -> None:
        with _lock:
            _merge(self.fields, fields)


class _Run:
    def __init__(self) -> None:
        self.started = time.monotonic()
        self.stages: list[dict[str, Any]] = []
        self.open: list[Stage] = []
        self.embed_waits: dict[str, float] = {}  # EndpointBusy.totals over every process


_run: _Run | None = None
_open: list[Stage] = []  # stages open outside a run (a direct call), innermost last


def _open_stages() -> list[Stage]:
    return _run.open if _run is not None else _open


@contextmanager
def stage(name: str, **fields: Any) -> Iterator[Stage]:
    """Time one stage: log {"action": "stage_start", "stage": name} on entry; on exit log
    {"action": "stage", "stage": name, "seconds": wall, ...counts}
    and record it for the run's summary. A stage left by an exception logs "failed": true and
    is the run's failed stage; the exception passes on unchanged."""
    current = Stage(name)
    _start(current, fields)
    failed = False
    try:
        yield current
    except BaseException:
        failed = True
        raise
    finally:
        _finish(current, failed)


@_guarded
def _start(current: Stage, fields: dict[str, Any]) -> None:
    with _lock:
        _merge(current.fields, fields)
        _open_stages().append(current)
    log.info(json.dumps({"action": "stage_start", "stage": current.name}))


@_guarded
def _finish(current: Stage, failed: bool) -> None:
    seconds = time.monotonic() - current.started
    with _lock:
        stack = _open_stages()
        if current in stack:
            stack.remove(current)
        line: dict[str, Any] = {
            "action": "stage",
            "stage": current.name,
            "seconds": round(seconds, 3),
        }
        line.update(_rounded(current.fields))
        if failed:
            line["failed"] = True
        if _run is not None:
            entry: dict[str, Any] = {"stage": current.name, "seconds": round(seconds, 3)}
            if failed:
                entry["failed"] = True
            _run.stages.append(entry)
    (log.warning if failed else log.info)(json.dumps(line))


@_guarded
def count(**fields: Any) -> None:
    """Add counts to the innermost open stage; nothing when no stage is open."""
    with _lock:
        stack = _open_stages()
        if stack:
            _merge(stack[-1].fields, fields)


@_guarded
def add_embed_waits(totals: dict[str, float]) -> None:
    """Add one embedder's waits for a busy endpoint to the run's sum."""
    with _lock:
        if _run is not None:
            _merge(_run.embed_waits, totals)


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
        self.embed_waits: dict[str, float] = {}
        self._mark = time.monotonic()

    @_guarded
    def lap(self, step: str) -> None:
        """Add the seconds since the last lap (or the start) to `step`."""
        now = time.monotonic()
        self.seconds[step] = self.seconds.get(step, 0.0) + now - self._mark
        self._mark = now

    @_guarded
    def add(self, step: str, seconds: float) -> None:
        self.seconds[step] = self.seconds.get(step, 0.0) + seconds

    @_guarded
    def restart(self) -> None:
        """Start the next lap now (time already given to steps by `add`)."""
        self._mark = time.monotonic()

    @_guarded
    def tally(self, name: str, n: int) -> None:
        self.counts[name] = self.counts.get(name, 0) + n

    @_guarded
    def merge(self, other: StepClock) -> None:
        """Add another clock's seconds and counts (one a worker or thread returned)."""
        for step, seconds in other.seconds.items():
            self.add(step, seconds)
        for name, n in other.counts.items():
            self.tally(name, n)

    @contextmanager
    def call(self, step: str) -> Iterator[None]:
        """Add the seconds of one request to `step` and count it in `<step>_requests`, also
        when it raises."""
        started = time.monotonic()
        try:
            yield
        finally:
            self.add(step, time.monotonic() - started)
            self.tally(f"{step}_requests", 1)


def embed_waits(embedder: Any) -> dict[str, float]:
    """An embedder's waits for a busy endpoint so far; empty for one that never waits."""
    return dict(getattr(getattr(embedder, "busy", None), "totals", {}))


class TimedEmbedder:
    """An Embedder that adds the seconds of each dense and sparse call to a StepClock, and the
    endpoint requests a dense call sent when the inner embedder counts them (`requests`),
    and its waits for a busy endpoint.
    It passes every call and every other attribute through unchanged."""

    def __init__(self, inner: Any, clock: StepClock) -> None:
        self._inner = inner
        self._clock = clock

    def __getattr__(self, name: str) -> Any:
        if name in ("_inner", "_clock"):  # not set yet (a copy being built): no recursion
            raise AttributeError(name)
        return getattr(self._inner, name)

    def dense(self, texts: list[str]) -> Any:
        before = getattr(self._inner, "requests", 0)
        waited = embed_waits(self._inner)
        started = time.monotonic()
        try:
            return self._inner.dense(texts)
        finally:
            self._dense_done(before, waited, started)

    @_guarded
    def _dense_done(self, before: Any, waited: dict[str, float], started: float) -> None:
        self._clock.add("dense", time.monotonic() - started)
        self._clock.tally("dense_requests", getattr(self._inner, "requests", 0) - before)
        now = embed_waits(self._inner)
        _merge(self._clock.embed_waits, {key: total - waited.get(key, 0) for key, total in now.items()})

    def sparse(self, texts: list[str]) -> Any:
        started = time.monotonic()
        try:
            return self._inner.sparse(texts)
        finally:
            self._clock.add("sparse", time.monotonic() - started)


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
        with _lock:
            _run = None
        _summarize(run, outcome, raised)


@_guarded
def _summarize(run: _Run, outcome: dict[str, Any], raised: bool) -> None:
    if run.embed_waits.get("waits") or run.embed_waits.get("gave_up"):
        # Before the summary, which stays the run's last timing line.
        log.warning(json.dumps({
            "action": "embed_waits", "waits": run.embed_waits["waits"],
            "worker_seconds": round(run.embed_waits["seconds"], 1), "gave_up": run.embed_waits["gave_up"],
        }))
    total = time.monotonic() - run.started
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
