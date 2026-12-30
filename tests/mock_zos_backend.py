"""An in-memory z/OS: the whole read-only ``ZosBackend`` without ``ftplib``, so tests of policy, screening,
redaction, windowing and framing do not depend on the FTP wire."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import Any

from rosetta.mcp.backend import (
    ByteRead,
    DatasetAttributes,
    DatasetListing,
    JobDetail,
    JobListing,
    JobNotListed,
    JobRecord,
    MemberListing,
    PathListing,
    SourceNotFound,
    SpoolReadResult,
    StreamEnd,
)


class MockZosBackend:
    """In-memory typed ``ZosBackend`` without FTP wire emulation (test-only).

    Records every backend call made and intentionally performs no allowlist filtering,
    screening, redaction, or framing so tests prove all policy controls execute strictly
    above ``ZosBackend`` without touching ``ftplib``."""

    def __init__(
        self,
        *,
        datasets: dict[str, bytes | str] | None = None,
        attributes: dict[str, DatasetAttributes] | None = None,
        listings: dict[str, MemberListing] | None = None,
        dataset_lists: dict[str, DatasetListing] | None = None,
        uss_files: dict[str, bytes | str] | None = None,
        paths: dict[str, PathListing] | None = None,
        jobs: Sequence[JobRecord] = (),
        job_details: dict[str, JobDetail] | None = None,
        spools: dict[tuple[str, str], bytes | str] | None = None,
        errors: dict[str, Exception] | None = None,
        chunk_size: int = 8192,
        encoding: str = "latin-1",
    ) -> None:
        self._datasets = dict(datasets or {})
        self._attributes = dict(attributes or {})
        self._listings = dict(listings or {})
        self._dataset_lists = dict(dataset_lists or {})
        self._uss_files = dict(uss_files or {})
        self._paths = dict(paths or {})
        self._jobs = tuple(jobs)
        self._job_details = dict(job_details or {})
        self._spools = dict(spools or {})
        self._errors = dict(errors or {})
        self._chunk_size = max(1, chunk_size)
        self._encoding = encoding
        self.calls: list[tuple[Any, ...]] = []
        self.closed = False

    def _maybe_raise(self, operation: str) -> None:
        exc = self._errors.get(operation)
        if exc is not None:
            raise exc

    def _to_bytes(self, value: bytes | str) -> bytes:
        return value if isinstance(value, bytes) else value.encode(self._encoding)

    def describe_dataset(self, name: str) -> DatasetAttributes:
        self.calls.append(("describe_dataset", name))
        self._maybe_raise("describe_dataset")
        if name not in self._attributes:
            raise SourceNotFound("no such data set")
        return self._attributes[name]

    def stopped(self, what: str) -> bool:
        return False

    def list_members(self, library: str, prefix: str | None, *, until: float | None = None) -> MemberListing:
        self.calls.append(("list_members", library, prefix))
        self._maybe_raise("list_members")
        if library not in self._listings:
            raise SourceNotFound("no such library")
        return self._listings[library]

    def list_datasets(self, pattern: str) -> DatasetListing:
        self.calls.append(("list_datasets", pattern))
        self._maybe_raise("list_datasets")
        if pattern not in self._dataset_lists:
            raise SourceNotFound("no such data set")
        return self._dataset_lists[pattern]

    def read_dataset(
        self, dataset: str, member: str | None, *, max_bytes: int
    ) -> ByteRead:
        self.calls.append(("read_dataset", dataset, member, max_bytes))
        self._maybe_raise("read_dataset")
        key = f"{dataset}({member})" if member else dataset
        if key not in self._datasets:
            raise SourceNotFound("no such data set or member")
        raw = self._to_bytes(self._datasets[key])
        return ByteRead(data=raw[:max_bytes], truncated=len(raw) > max_bytes)

    def list_path(self, path: str, *, most: int) -> PathListing:
        """What `paths` says of it, else a file of `uss_files`."""
        self.calls.append(("list_path", path, most))
        self._maybe_raise("list_path")
        if path in self._paths:
            return self._paths[path]
        if path not in self._uss_files:
            raise SourceNotFound("no such path")
        return PathListing("file")

    def list_jobs(
        self,
        *,
        job_name: str | None = None,
        owner: str | None = None,
        job_id: str | None = None,
        on_job: Callable[[JobRecord], bool],
    ) -> JobListing:
        self.calls.append(("list_jobs", job_name, owner, job_id))
        self._maybe_raise("list_jobs")
        for job in self._jobs:
            if not on_job(job):
                break
        return JobListing()

    def describe_job(self, job_id: str) -> JobDetail:
        self.calls.append(("describe_job", job_id))
        self._maybe_raise("describe_job")
        if job_id not in self._job_details:
            raise JobNotListed("no such job")
        return self._job_details[job_id]

    def stream_spool(
        self,
        job_id: str,
        spool_id: str,
        on_chunk: Callable[[bytes], bool],
        *,
        deadline: float | None = None,
        timeout_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> SpoolReadResult:
        del timeout_s
        self.calls.append(("stream_spool", job_id, spool_id))
        self._maybe_raise("stream_spool")
        key = (job_id, spool_id)
        if key not in self._spools:
            raise SourceNotFound("no such spool file")
        raw = self._to_bytes(self._spools[key])
        for pos in range(0, len(raw), self._chunk_size):
            if deadline is not None and clock() >= deadline:
                return SpoolReadResult(complete=False, ended="deadline")
            if not on_chunk(raw[pos : pos + self._chunk_size]):
                return SpoolReadResult(complete=False, ended="stopped")
        return SpoolReadResult(complete=True, ended="complete")

    def stream_dataset(
        self,
        dataset: str,
        member: str | None,
        on_chunk: Callable[[bytes], bool],
        *,
        deadline: float,
        timeout_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
        binary: bool = False,
    ) -> StreamEnd:
        del timeout_s
        self.calls.append(("stream_dataset", dataset, member, *(["binary"] if binary else [])))
        self._maybe_raise("stream_dataset")
        key = f"{dataset}({member})" if member else dataset
        if key not in self._datasets:
            raise SourceNotFound("no such data set or member")
        raw = self._to_bytes(self._datasets[key])
        for pos in range(0, len(raw), self._chunk_size):
            if clock() >= deadline:
                return "deadline"
            if not on_chunk(raw[pos : pos + self._chunk_size]):
                return "stopped"
        return "complete"

    def stream_file(
        self, path: str, on_chunk: Callable[[bytes], bool], *, deadline: float, timeout_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> StreamEnd:
        del timeout_s
        self.calls.append(("stream_file", path))
        self._maybe_raise("stream_file")
        if path not in self._uss_files:
            raise SourceNotFound("no such path")
        raw = self._to_bytes(self._uss_files[path])
        for pos in range(0, len(raw), self._chunk_size):
            if clock() >= deadline:
                return "deadline"
            if not on_chunk(raw[pos : pos + self._chunk_size]):
                return "stopped"
        return "complete"

    def close(self) -> None:
        self.calls.append(("close",))
        self.closed = True
