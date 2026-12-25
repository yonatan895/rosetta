"""Read-only site check of the z/OSMF connection (ADR-0012 as amended, accepted 2026-12-25).

It runs in the bridge pod with the bridge's configuration, client and count of logons: at most one logon,
and none while logons are stopped. The receipt has booleans, counts, closed words and the numbers of an answer
that was refused, never a name, a text or a credential. A shape that is not known is `inconclusive`,
never `fail`. The bridge was tested with a stand-in only, so this is the first look at a real z/OSMF."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from rosetta.mcp import bridge
from rosetta.mcp.backend import SourceNotFound, ZosBackendError
from rosetta.mcp.bridge import FTPConfig
from rosetta.mcp.site_probe import ProbeTargets, spool_head_shape, text_facts
from rosetta.mcp.zosmf_backend import ZosmfService, ZosmfSession
from rosetta.probe_receipt import Receipt

PROBE = "zosmf"
CHECKS: tuple[str, ...] = (
    "zosmf.tls",  # the certificate, before any password
    "zosmf.token",  # the one logon
    "zosmf.info",  # which release answers, and that the token is taken
    "zosmf.entry",  # the named data set's directory entry says that it is on disk
    "zosmf.read",  # its text
    "zosmf.members",  # the named library's member list
    "zosmf.recall_refused",  # the named migrated data set stays migrated
    "zosmf.jobs",  # the named job and its files
    "zosmf.spool",  # its JESMSGLG
)
# The part of a text that must be printable: as the FTP site probe asks.
_PRINTABLE_PERCENT = 90


def parse_migrated(config: FTPConfig, name: str | None) -> str | None:
    """The migrated data set the operator names; ValueError with a fixed message when the bridge would not read it."""
    if not name:
        return None
    try:
        dsn, member = bridge._check_dataset_policy(config, name)
    except (bridge._InvalidParamsError, bridge._DeniedError):
        dsn, member = "", None
    if not dsn or member is not None:
        raise ValueError("--migrated must be one data set that the bridge may read, without a member")
    return dsn


class _Checks:
    def __init__(self, service: ZosmfService, targets: ProbeTargets, migrated: str | None) -> None:
        self.service, self.config = service, service.config
        self.targets, self.migrated = targets, migrated
        self.on_disk = False
        self.receipt = Receipt(PROBE)

    def put(self, check: str, status: str, **fields: Any) -> None:
        self.receipt.add(f"{PROBE}.{check}", status, **fields)

    def run(self) -> None:
        try:
            version = self.service.greet()
        except ZosBackendError as exc:
            self.put("tls", "fail", reason=bridge._classify_error(exc)[0], ca_file_configured=bool(self.config.ca_file))
            return
        self.put("tls", "pass", tls_version=version, ca_file_configured=bool(self.config.ca_file))
        if self.service.why_stopped() is not None:
            self.put("token", "inconclusive", reason="breaker_open", logon_attempts=0)
            return
        try:
            session = self.service.open()
        except (ZosBackendError, TimeoutError, bridge._LogonBreakerOpen) as exc:
            self.put("token", "fail", reason=bridge._classify_error(exc)[0], logon_attempts=1,
                     breaker_open=self.service.why_stopped() is not None)
            return
        self.put("token", "pass", logon_attempts=1)
        for check in (self.info, self.entry, self.read, self.members, self.recall_refused, self.jobs):
            check(session)

    @contextmanager
    def _asking(self, check: str, session: ZosmfSession, **facts: Any) -> Iterator[None]:
        """Record a request that failed, with the numbers of its answer."""
        session.fault = {}
        try:
            yield
        except ZosBackendError as exc:
            missing = isinstance(exc, SourceNotFound)
            self.put(check, "fail" if missing else "inconclusive", reason=bridge._classify_error(exc)[0], **facts, **session.fault)

    def info(self, session: ZosmfSession) -> None:
        with self._asking("info", session):
            zosmf, zos = session.release()
            self.put("info", "pass" if zosmf else "inconclusive", zosmf_version=zosmf, zos_version=zos)

    def entry(self, session: ZosmfSession) -> None:
        if self.targets.dataset is None:
            self.put("entry", "inconclusive", reason="no_dataset_named")
            return
        with self._asking("entry", session):
            entry = bridge.closed_attributes(session.describe_dataset(self.targets.dataset))
            self.on_disk = entry["location"] == "online"
            self.put("entry", "pass" if self.on_disk else "fail", **({} if self.on_disk else {"reason": "not_confirmed_on_disk"}), **entry)

    def read(self, session: ZosmfSession) -> None:
        if self.targets.dataset is None or not self.on_disk:
            reason = "no_dataset_named" if self.targets.dataset is None else "not_confirmed_on_disk"
            self.put("read", "inconclusive", reason=reason)
            return
        with self._asking("read", session):
            got = session.read_dataset(self.targets.dataset, self.targets.member, max_bytes=self.config.max_bytes)
            facts = text_facts(got.data, self.config.encoding, final=not got.truncated)
            facts |= {"truncated": got.truncated, "last_line_ends": got.data.endswith(b"\n")}
            printable = facts["printable_percent"]
            if printable is None:
                self.put("read", "inconclusive", reason="empty", **facts)
            elif facts["replacement_chars"] or (printable < _PRINTABLE_PERCENT and not facts["high_bytes"]):
                self.put("read", "fail", reason="not_text", **facts)
            else:
                self.put("read", "pass", **facts)

    def members(self, session: ZosmfSession) -> None:
        library, prefix = self.targets.library, self.targets.prefix
        if library is None:
            self.put("members", "inconclusive", reason="no_library_named")
            return
        with self._asking("members", session):
            entry = bridge.closed_attributes(session.describe_dataset(library))
            if entry["location"] != "online":
                self.put("members", "inconclusive", reason="not_confirmed_on_disk", **entry)
                return
            listing = session.list_members(library, prefix)
            kept, left_out, outside = bridge.screen_member_rows(listing, prefix)
            self.put("members", "pass" if kept else "inconclusive", **({} if kept else {"reason": "empty_listing"}), form=listing.form,
                     rows=len(kept), rows_with_changed=sum(row.changed is not None for row in kept), rows_left_out=left_out,
                     rows_outside_prefix=outside, list_cut=listing.stopped)

    def recall_refused(self, session: ZosmfSession) -> None:
        """Ask for the content of a migrated data set as the bridge asks for every one, and look again."""
        name = self.migrated
        if name is None:
            self.put("recall_refused", "inconclusive", reason="no_migrated_named")
            return
        with self._asking("recall_refused", session):
            if session.describe_dataset(name).location != "not_online":
                self.put("recall_refused", "inconclusive", reason="not_listed_as_migrated")
                return
            try:
                session.read_dataset(name, None, max_bytes=self.config.max_bytes)
            except ZosBackendError as exc:
                answer = {"answer": bridge._classify_error(exc)[0], **session.fault}
            else:
                self.put("recall_refused", "fail", reason="content_came_back")
                return
            still = session.describe_dataset(name).location == "not_online"
            self.put("recall_refused", "pass" if still else "fail", **({} if still else {"reason": "recalled"}), **answer)

    def jobs(self, session: ZosmfSession) -> None:
        number = self.targets.job_id
        if number is None:
            self.put("jobs", "inconclusive", reason="no_job_named")
            self.put("spool", "inconclusive", reason="no_job_named")
            return
        spool: int | None = None
        reason = "job_not_read"
        with self._asking("jobs", session):
            detail = session.describe_job(number)
            job = detail.job
            if not bridge._matches_jes_prefixes(self.config, job.name, job.owner):
                reason = "job_not_allowlisted"
                self.put("jobs", "inconclusive", reason=reason)
            else:
                ids = sorted(one.spool_id for one in detail.spool_files if one.ddname == "JESMSGLG")
                spool, reason = (ids[0] if ids else None), "no_jesmsglg"
                completion = "not_understood" if job.completion_as_listed else "none" if job.completion is None else (
                    "code" if "=" in job.completion else "text")
                self.put("jobs", "pass", listed_spool_files=len(detail.spool_files), files_left_out=detail.server_limit,
                         job_id_digits=sum(char.isdigit() for char in job.job_id), completion_form=completion, jesmsglg_spool_id=spool)
        if spool is None:
            self.put("spool", "inconclusive", reason=reason)
            return
        with self._asking("spool", session):
            head = bytearray()
            total = 0

            def take(chunk: bytes) -> bool:
                nonlocal total
                total += len(chunk)
                head.extend(chunk[: max(0, 4096 - len(head))])
                return total <= self.config.spool_stream_max_bytes

            whole = session.stream_spool(job.job_id, str(spool), take).complete
            shape = spool_head_shape(bytes(head), self.config.encoding)
            self.put("spool", "pass" if whole and shape == "job_log" else "inconclusive", received_bytes=total, end_proven=whole, header_shape=shape)


def run_zosmf_probe(service: ZosmfService, targets: ProbeTargets, *, migrated: str | None = None) -> Receipt:
    """The checks in their order. Always the whole receipt: a check that was not reached says so, and an
    unexpected exception is recorded by its class."""
    run = _Checks(service, targets, migrated)
    try:
        run.run()
    except Exception as exc:  # noqa: BLE001 - recorded by class name only
        run.receipt.abort(exc, CHECKS)
    for check in CHECKS:
        if run.receipt.status_of(check) is None:
            run.receipt.add(check, "inconclusive", reason="not_reached")
    return run.receipt
