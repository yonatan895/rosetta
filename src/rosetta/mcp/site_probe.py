"""Read-only z/OS site probe for the FTP bridge (checks and receipt: ADR-0012 D8).

Runs in the bridge pod with its config and code: one session, at most one logon, no
retry. Server-wording matchers are assumptions under test: an unrecognised shape is
`inconclusive`, never `fail`; an unexpected exception exits 3 with the receipt whole."""

from __future__ import annotations

import codecs
import contextlib
import ftplib
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from rosetta.mcp import bridge, ftp_backend
from rosetta.mcp.backend import JesUnavailable, LogonFailed, SourceNotFound, TlsError
from rosetta.mcp.bridge import FTPConfig, LogonBreaker
from rosetta.mcp.ftp_backend import FTPSession, name_missing
from rosetta.mcp.name_forms import (
    AUTO,
    KNOWN_DATASET_FORMS,
    KNOWN_MEMBER_FORMS,
    SITE_DATASET_FORM_KEY,
    SITE_MEMBER_FORM_KEY,
    NameFormUse,
    render,
)
from rosetta.probe_receipt import PROBE_ERROR, Receipt, ReceiptError
from rosetta.zos_names import same_batch_job

PROBE = "zos"

CHECKS: tuple[str, ...] = (
    "zos.control_connect",
    "zos.tls",
    "zos.logon",
    "zos.site_notrailingblanks",
    "zos.site_sbsendeol",
    "zos.stat_sbdataconn",
    "zos.passive_data",
    "zos.dataset_read_ascii",
    "zos.jes_site_notrailingblanks",
    "zos.jes_site_sbsendeol",
    "zos.jes_filters",
    "zos.jes_interface_level2",
    "zos.jes_spool_mapping",
)
_JES_CHECKS: tuple[str, ...] = CHECKS[-5:]
# Recorded after CHECKS only when the operator names a library (--library): the member
# listing's forms on this server, by counts and closed values only.
MEMBER_LIST_CHECK = "zos.member_list"
# Recorded last, only when the data set check's configured name form was refused (5xx) and
# another known form read the same target: the site key and which known form worked. With the
# key set to `auto`, the data set check reads as the bridge would (each known form in order
# until one reads) and this records which form read it, with `configured=auto`.
NAME_FORM_CHECK = "zos.dataset_name_form"
# Recorded after CHECKS only while MCP_DATASET_ATTRIBUTES is on and a data set is named: whether
# the named data set's entry confirms it on disk, which the bridge requires before any read.
DATASET_ENTRY_CHECK = "zos.dataset_entry"

# SITE operand -> check id suffix (the operands are ftp_backend.TEXT_FORMAT_SITES).
_PIN_SUFFIX = {"NOTRAILINGBLANKS": "notrailingblanks", "SBSENDEOL=CRLF": "sbsendeol"}

# STAT: the SBDATACONN line, assumed to carry (file system page, network page);
# the network page is the code page of the TYPE A bytes the bridge decodes.
SBDATACONN_RE = re.compile(
    r"(?i)SBDATACONN\b[^\n(]*\(\s*([A-Za-z0-9_.-]{1,32})\s*,\s*([A-Za-z0-9_.-]{1,32})\s*\)"
)
# JESMSGLG starts with the JES job log banner (spaced or not); JESJCL or JESYSMSG
# records under the listed JESMSGLG id are the APAR PI98636 shift.
JOB_LOG_HEADER_RE = re.compile(r"(?i)J\s?E\s?S\s?[23]\s+J\s?O\s?B\s+L\s?O\s?G")
JCL_RECORD_RE = re.compile(r"^\s*\d*\s*//")
SYSMSG_RECORD_RE = re.compile(r"^\s*(?:IEF|IGD)[A-Z]?\d{3}I\b")
HEADER_SCAN_LINES = 5

# Translated text: at least this share of bytes printable ASCII, TAB, CR or LF (EBCDIC is
# mostly high bytes), with no other control bytes and no U+FFFD.
ASCII_TEXT_MIN_PERCENT = 90
# The LIST of one job is a few dozen lines; past this the listing is abandoned.
LIST_MAX_LINES = 2000
_REPLACEMENT = "\N{REPLACEMENT CHARACTER}"


class _SessionLost(Exception):
    """The session can no longer be trusted (socket error, aborted transfer)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _ListCapExceeded(Exception):
    pass


@dataclass(frozen=True, slots=True)
class ProbeTargets:
    """Operator-named targets, validated before any connection."""

    dataset: str | None = None
    member: str | None = None
    job_id: str | None = None
    library: str | None = None
    prefix: str | None = None


def validate_targets(
    config: FTPConfig,
    *,
    dataset: str | None = None,
    job_id: str | None = None,
    library: str | None = None,
    prefix: str | None = None,
) -> ProbeTargets:
    """Check the named targets against the bridge policy; ValueError (fixed
    message, never the target) when one would be refused."""
    dsn: str | None = None
    mem: str | None = None
    if dataset:
        try:
            dsn, mem = bridge._check_dataset_policy(config, dataset)
        except (bridge._InvalidParamsError, bridge._DeniedError):
            raise ValueError("--dataset must be an exact entry of MCP_DATASET_ALLOWLIST") from None
    jid: str | None = None
    if job_id:
        try:
            jid = bridge._validate_job_id(job_id)
        except bridge._InvalidParamsError:
            raise ValueError("--job-id must be an exact JOBnnnnn id") from None
        if not (config.jes_jobname_prefixes or config.jes_owner_prefixes
                or bridge.JOBS in config.security_product_decides):
            raise ValueError("--job-id needs MCP_JES_JOBNAME_PREFIXES or MCP_JES_OWNER_PREFIXES")
    lib: str | None = None
    pfx: str | None = None
    if prefix and not library:
        raise ValueError("--prefix needs --library")
    if library:
        try:
            lib, pfx = bridge._check_member_list_policy(config, library, prefix)
        except (bridge._InvalidParamsError, bridge._DeniedError):
            raise ValueError(
                "--library must be an exact entry of MCP_LIBRARY_ALLOWLIST, and --prefix "
                "1 to 8 member-name characters"
            ) from None
    return ProbeTargets(dataset=dsn, member=mem, job_id=jid, library=lib, prefix=pfx)


# Setup failures the bridge classifies; anything else is unexpected and exits 3.
_SETUP_ERRORS: tuple[type[BaseException], ...] = (
    *ftplib.all_errors,
    LogonFailed,
    bridge._LogonBreakerOpen,
    TlsError,
)


def _reply_code(exc: BaseException) -> str:
    text = str(exc)
    return text[:3] if text[:3].isdigit() else "???"


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, Exception):
        if isinstance(
            exc, (bridge._InvalidParamsError, bridge._DeniedError, bridge._LogonBreakerOpen)
        ):
            return bridge._classify_error(exc)[0]
        return bridge._classify_error(ftp_backend.translate_ftp_error(exc))[0]
    return bridge.UPSTREAM_ERROR


def codec_name(name: str) -> str | None:
    """Python's canonical codec name for a z/OS code page name, if known."""
    lower = name.lower()
    for candidate in (lower, lower.replace("-", ""), lower.replace("ibm-", "cp")):
        try:
            return codecs.lookup(candidate).name
        except LookupError:
            continue
    return None


def text_facts(raw: bytes, encoding: str, *, final: bool = True) -> dict[str, Any]:
    """Byte-level facts of a TYPE A read (counts only, never the text)."""
    total = len(raw)
    control = sum(1 for b in raw if (b < 0x20 and b not in (9, 10, 13)) or b == 0x7F)
    high = sum(1 for b in raw if b >= 0x80)
    printable = total - control - high
    decoded = codecs.getincrementaldecoder(encoding)(errors="replace").decode(raw, final=final)
    return {
        "bytes": total,
        "crlf_record_ends": b"\r\n" in raw,
        "replacement_chars": decoded.count(_REPLACEMENT),
        "control_bytes": control,
        "high_bytes": high,
        "printable_percent": (printable * 100) // total if total else None,
    }


def spool_head_shape(head: bytes, encoding: str) -> str:
    """`job_log`, `jcl`, `sysmsg` or `unknown` from the first records."""
    text = codecs.getincrementaldecoder(encoding)(errors="replace").decode(head, final=False)
    lines = [line for line in text.replace("\r\n", "\n").split("\n") if line.strip()]
    first = lines[:HEADER_SCAN_LINES]
    if any(JOB_LOG_HEADER_RE.search(line) for line in first):
        return "job_log"
    if any(JCL_RECORD_RE.match(line) for line in first):
        return "jcl"
    if any(SYSMSG_RECORD_RE.match(line) for line in first):
        return "sysmsg"
    return "unknown"


@dataclass
class _ZosRun:
    config: FTPConfig
    targets: ProbeTargets
    clock: Callable[[], float]
    results: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    default_reason: str = "not_reached"
    error: BaseException | None = None

    def put(self, check: str, status: str, **fields: Any) -> None:
        """Record a check once; the first outcome stands, but a pass replaces an inconclusive
        one (a later transfer can prove the passive data connection)."""
        earlier = self.results.get(check)
        if earlier is None or (earlier[0] == "inconclusive" and status == "pass"):
            self.results[check] = (status, fields)

    def receipt(self) -> Receipt:
        receipt = Receipt(PROBE)
        unset = PROBE_ERROR if self.error is not None else self.default_reason
        extra = (
            *((DATASET_ENTRY_CHECK,) if self._entry_checked() else ()),
            *((MEMBER_LIST_CHECK,) if self.targets.library else ()),
            *((NAME_FORM_CHECK,) if NAME_FORM_CHECK in self.results else ()),
        )
        for check in (*CHECKS, *extra):
            status, fields = self.results.get(check, ("inconclusive", {"reason": unset}))
            try:
                receipt.add(check, status, **fields)
            except ReceiptError as exc:  # a probe bug: the record is withheld
                self.error = self.error or exc
                receipt.add(check, "inconclusive", reason=PROBE_ERROR)
        if self.error is not None:
            receipt.abort(self.error)
        return receipt

    def record_setup(
        self, progress: list[str], exc: BaseException | None, breaker: LogonBreaker, ftp: Any
    ) -> None:
        ftps = self.config.transport_mode == "ftps"
        if isinstance(exc, bridge._LogonBreakerOpen):
            self.default_reason = "breaker_open"
            self.put("zos.control_connect", "inconclusive", reason="breaker_open")
            return
        unexpected = exc is not None and not isinstance(exc, _SETUP_ERRORS)
        if unexpected:
            # The stage it hit stays unset (`probe_error`); never a fail.
            self.error = exc
        if "connected" not in progress:
            if unexpected:
                return
            self.put("zos.control_connect", "fail", reason=_error_code(exc) if exc else None)
            return
        self.put("zos.control_connect", "pass")
        tls_facts: dict[str, Any] = {"ca_file_configured": bool(self.config.ca_file)}
        if not ftps:
            self.put("zos.tls", "inconclusive", reason="plain_mode", plain_accepted=True)
        elif "tls" not in progress:
            if not unexpected:
                self.put("zos.tls", "fail", reason="tls_error", **tls_facts)
        else:
            tls_facts["tls_version"] = _tls_version(ftp)
            if "protected" in progress:
                self.put("zos.tls", "pass", prot_p=True, **tls_facts)
            elif "logon" in progress:
                if not unexpected:
                    self.put("zos.tls", "fail", reason="prot_p_refused", prot_p=False, **tls_facts)
            else:
                self.put("zos.tls", "pass", prot_p=None, **tls_facts)
        logon_tried = "tls" in progress or not ftps
        if "logon" in progress:
            self.put("zos.logon", "pass", logon_attempts=1)
        elif logon_tried and unexpected:
            self.put("zos.logon", "inconclusive", reason=PROBE_ERROR, logon_attempts=1)
        elif logon_tried and exc is not None:
            failed = isinstance(exc, LogonFailed)
            self.put(
                "zos.logon",
                "fail",
                reason="logon_failed" if failed else _error_code(exc),
                logon_attempts=1,
                breaker_open=breaker.is_open(),
            )
        if exc is not None and "logon" in progress:
            self.default_reason = "session_lost"

    def after_logon(self, ftp: Any) -> None:
        session = FTPSession(ftp, self.config, clock=self.clock)
        try:
            self.site_pins(ftp, "site")
            self.stat(ftp)
            confirmed = self.dataset_entry(session)
            self.dataset(session, confirmed=confirmed)
            self.member_list(session)
            self.jes(session)
        except _SessionLost as lost:
            self.default_reason = lost.reason
            return
        self.put("zos.passive_data", "inconclusive", reason="no_transfer")

    def site_pins(self, ftp: Any, prefix: str) -> None:
        for operand in ftp_backend.TEXT_FORMAT_SITES:
            check = f"zos.{prefix}_{_PIN_SUFFIX[operand]}"
            try:
                code, confirmed = ftp_backend.site_reply(ftp, operand)
            except ftplib.error_temp as exc:
                self.put(check, "inconclusive", reason="transient", reply_code=_reply_code(exc))
                continue
            except (OSError, EOFError):
                raise _SessionLost("session_lost") from None
            except ftplib.Error as exc:
                self.put(
                    check, "inconclusive", reason="unexpected_reply", reply_code=_reply_code(exc)
                )
                continue
            self.put(check, "pass" if confirmed else "fail", reply_code=code, confirmed=confirmed)

    def stat(self, ftp: Any) -> None:
        check = "zos.stat_sbdataconn"
        configured = codecs.lookup(self.config.encoding).name
        try:
            reply = ftp.sendcmd("STAT")
        except (OSError, EOFError):
            raise _SessionLost("session_lost") from None
        except ftplib.Error as exc:
            self.put(check, "inconclusive", reason="stat_refused", reply_code=_reply_code(exc))
            return
        code = reply[:3] if reply[:3].isdigit() else "???"
        facts: dict[str, Any] = {"reply_code": code, "configured_codec": configured}
        match = SBDATACONN_RE.search(reply)
        if match is None:
            reason = "unparsed" if "sbdataconn" in reply.lower() else "not_reported"
            self.put(check, "inconclusive", reason=reason, **facts)
            return
        server = codec_name(match.group(2))
        if server is None:
            self.put(check, "inconclusive", reason="unknown_code_page", **facts)
            return
        self.put(
            check,
            "pass" if server == configured else "fail",
            server_codec=server,
            matches_configured=server == configured,
            **facts,
        )

    def _transfer_failed(self, exc: BaseException) -> None:
        """A data transfer raised: classify it for the passive-data check."""
        if isinstance(exc, ftplib.error_temp) and _reply_code(exc) == "425":
            self.put(
                "zos.passive_data", "fail", reason="data_connection_refused", reply_code="425"
            )
        elif isinstance(exc, (OSError, EOFError)):
            self.put("zos.passive_data", "fail", reason="data_connection_failed")
        else:
            self.put("zos.passive_data", "inconclusive", reason="no_data_transferred")

    def _entry_checked(self) -> bool:
        return self.config.dataset_attributes and self.targets.dataset is not None

    def dataset_entry(self, session: FTPSession) -> bool:
        """With MCP_DATASET_ATTRIBUTES on, the named data set's entry as the bridge reads it
        before a read: pass only when it confirms the data set on disk. Closed values and reply
        codes only. True when a read may follow."""
        if not self._entry_checked():
            return True
        check = DATASET_ENTRY_CHECK
        try:
            entry = bridge.closed_attributes(
                ftp_backend.ftp_directory(session.ftp, self.config).describe_dataset(
                    self.targets.dataset or ""
                )
            )
        except SourceNotFound:
            self.put(check, "fail", reason="not_found", reply_code="550")
            return False
        except ftplib.error_temp as exc:
            self.put(check, "inconclusive", reason="transient", reply_code=_reply_code(exc))
            return False
        except (OSError, EOFError) as exc:
            self._transfer_failed(exc)
            raise _SessionLost("session_lost") from None
        except ftplib.Error as exc:
            self.put(check, "fail", reason="list_refused", reply_code=_reply_code(exc))
            return False
        self.put("zos.passive_data", "pass", via="dataset_entry")
        if entry["location"] != "online":
            self.put(check, "fail", reason="not_confirmed_on_disk", **entry)
            return False
        self.put(check, "pass", **entry)
        return True

    def dataset(self, session: FTPSession, *, confirmed: bool = True) -> None:
        check = "zos.dataset_read_ascii"
        dsn, mem = self.targets.dataset, self.targets.member
        if dsn is None:
            self.put(check, "inconclusive", reason="no_dataset_named")
            return
        if not confirmed:
            # The bridge would not read it either: no RETR, so no recall.
            self.put(check, "inconclusive", reason="not_confirmed_on_disk")
            return
        form = self.config.name_forms.of(mem is not None)
        use = NameFormUse()
        try:
            ftp_backend._pin_text_format(session.ftp)
            raw, truncated = form.send(
                dsn, mem, lambda name: ftp_backend.retr_name(session.ftp, name, self.config.max_bytes),
                missing=name_missing, use=use,
            )
        except (OSError, EOFError) as exc:
            self._transfer_failed(exc)
            self.put(check, "inconclusive", reason="session_lost")
            raise _SessionLost("session_lost") from None
        except ftplib.error_temp as exc:
            # A 4xx (on the SITE pin or the RETR) is transient by definition.
            self._transfer_failed(exc)
            self.put(check, "inconclusive", reason="transient", reply_code=_reply_code(exc))
            return
        except ftplib.Error as exc:
            self._transfer_failed(exc)
            code = _reply_code(exc)
            reason = "not_found" if code == "550" else "refused"
            self.put(check, "fail", reason=reason, reply_code=code)
            if isinstance(exc, ftplib.error_perm) and not form.auto:
                self._known_name_forms(session, dsn, mem)
            return
        self.put("zos.passive_data", "pass", via="dataset_read")
        if form.auto:
            key = SITE_MEMBER_FORM_KEY if mem else SITE_DATASET_FORM_KEY
            self.put(NAME_FORM_CHECK, "pass", key=key, form=use.forms[form.kind], configured=AUTO)
        facts = text_facts(raw, self.config.encoding, final=not truncated)
        facts["truncated"] = truncated
        if not raw:
            self.put(check, "inconclusive", reason="empty", **facts)
        elif facts["replacement_chars"]:
            self.put(check, "fail", reason="replacement_chars", **facts)
        elif facts["control_bytes"]:
            self.put(check, "fail", reason="control_bytes", **facts)
        elif facts["printable_percent"] < ASCII_TEXT_MIN_PERCENT:
            self.put(check, "fail", reason="not_ascii_text", **facts)
        else:
            self.put(check, "pass", **facts)
        if truncated:
            # The transfer was aborted: later replies may be out of step.
            raise _SessionLost("after_abort")

    def _known_name_forms(self, session: FTPSession, dsn: str, mem: str | None) -> None:
        """After a 5xx on the configured name form: each other known form once, on the same
        session and the same allowlisted target, until one reads; that one is recorded. The data
        set check's verdict stays the configured form's."""
        key, configured, known = (
            (SITE_MEMBER_FORM_KEY, self.config.member_form, KNOWN_MEMBER_FORMS) if mem
            else (SITE_DATASET_FORM_KEY, self.config.dataset_form, KNOWN_DATASET_FORMS)
        )
        tried = {render(configured, dsn, mem)}
        for token, form in known:
            name = render(form, dsn, mem)
            if name in tried:
                continue
            tried.add(name)
            try:
                _, truncated = ftp_backend._capped_retr(session.ftp, f"RETR {name}", self.config.max_bytes)
            except ftplib.error_perm:
                continue
            except (OSError, EOFError) as exc:
                self._transfer_failed(exc)
                raise _SessionLost("session_lost") from None
            except ftplib.Error:
                return  # a transient reply is no fact about the form
            self.put(NAME_FORM_CHECK, "pass", key=key, form=token)
            if truncated:
                raise _SessionLost("after_abort")
            return

    def member_list(self, session: FTPSession) -> None:
        """The named library's entry (location and closed attributes), then, only when it is
        on disk, its member listing: form, rows kept, rows with a date, rows left out, rows
        the server returned outside the prefix. Counts and closed values only."""
        library, prefix = self.targets.library, self.targets.prefix
        if library is None:
            return
        check = MEMBER_LIST_CHECK
        backend = ftp_backend.ftp_directory(session.ftp, self.config)
        try:
            entry = bridge.closed_attributes(backend.describe_dataset(library))
            facts: dict[str, Any] = dict(entry)
            if entry["location"] != "online":
                reason = "not_online" if entry["location"] == "not_online" else "entry_unknown"
                self.put(check, "inconclusive", reason=reason, **facts)
                return
            listing = backend.list_members(library, prefix)
        except SourceNotFound:
            self.put(check, "inconclusive", reason="not_found", reply_code="550")
            return
        except ftplib.error_temp as exc:
            self.put(check, "inconclusive", reason="transient", reply_code=_reply_code(exc))
            return
        except (OSError, EOFError) as exc:
            self._transfer_failed(exc)
            raise _SessionLost("session_lost") from None
        except ftplib.Error as exc:
            self.put(check, "fail", reason="list_refused", reply_code=_reply_code(exc))
            return
        self.put("zos.passive_data", "pass", via="member_list")
        kept, left_out, outside = bridge.screen_member_rows(listing, prefix)
        facts.update(
            form=listing.form,
            rows=len(kept),
            rows_with_changed=sum(1 for row in kept if row.changed is not None),
            rows_left_out=left_out,
            rows_outside_prefix=outside,
            line_ceiling=listing.stopped,
            prefix_named=prefix is not None,
        )
        if listing.form == "unrecognized":
            self.put(check, "inconclusive", reason="unrecognized_listing", **facts)
        elif not kept:
            self.put(check, "inconclusive", reason="empty_listing", **facts)
        else:
            self.put(check, "pass", **facts)
        if listing.stopped:
            # The listing was aborted: later replies may be out of step.
            raise _SessionLost("after_abort")

    def jes(self, session: FTPSession) -> None:
        jid = self.targets.job_id
        if jid is None:
            for check in _JES_CHECKS:
                self.put(check, "inconclusive", reason="no_job_named")
            return
        try:
            filters = ftp_backend._jes_mode(session)
        except JesUnavailable as exc:
            code = _reply_code(exc)
            self.put("zos.jes_interface_level2", "fail", reason="jes_refused", reply_code=code)
            for check in _JES_CHECKS:
                self.put(check, "inconclusive", reason="jes_refused")
            return
        except (OSError, EOFError):
            raise _SessionLost("session_lost") from None
        except ftplib.Error as exc:
            for check in _JES_CHECKS:
                self.put(check, "inconclusive", reason="transient", reply_code=_reply_code(exc))
            return
        self.site_pins(session.ftp, "jes_site")
        lines = self._list_job(session, jid, filters)
        # Every search by name and owner sets these filters, and is refused where one is not confirmed.
        if filters.unconfirmed:
            self.put("zos.jes_filters", "fail", reason="not_confirmed", settings="+".join(filters.unconfirmed))
        else:
            self.put("zos.jes_filters", "pass")
        if lines is None:
            return
        level2 = "zos.jes_interface_level2"
        if any(ftp_backend._is_level2_header(line) for line in lines):
            self.put(level2, "pass", listing_lines=len(lines))
        elif lines:
            self.put(level2, "fail", reason="no_level2_header", listing_lines=len(lines))
            self.put("zos.jes_spool_mapping", "inconclusive", reason="no_level2_header")
            return
        else:
            self.put(level2, "inconclusive", reason="empty_listing")
            self.put("zos.jes_spool_mapping", "inconclusive", reason="empty_listing")
            return
        self.spool_mapping(session, jid, lines)

    def _list_job(self, session: FTPSession, jid: str, filters: ftp_backend.JobFilters) -> list[str] | None:
        lines: list[str] = []

        def collect(line: str) -> None:
            if len(lines) >= LIST_MAX_LINES:
                raise _ListCapExceeded
            lines.append(line)

        try:
            ftp_backend._jes_list(session.ftp, filters, f"LIST {jid}", collect)
        except _ListCapExceeded:
            with contextlib.suppress(Exception):
                session.ftp.abort()
            self.put("zos.passive_data", "pass", via="jes_list")
            self.put("zos.jes_interface_level2", "inconclusive", reason="listing_too_long")
            raise _SessionLost("after_abort") from None
        except (OSError, EOFError) as exc:
            self._transfer_failed(exc)
            raise _SessionLost("session_lost") from None
        except ftplib.Error as exc:
            self._transfer_failed(exc)
            code = _reply_code(exc)
            reason = "job_not_found" if code == "550" else "list_refused"
            self.put("zos.jes_interface_level2", "inconclusive", reason=reason, reply_code=code)
            self.put("zos.jes_spool_mapping", "inconclusive", reason=reason)
            return None
        self.put("zos.passive_data", "pass", via="jes_list")
        return lines

    def spool_mapping(self, session: FTPSession, jid: str, lines: list[str]) -> None:
        check = "zos.jes_spool_mapping"
        job: dict[str, Any] | None = None
        spool: dict[int, tuple[str, int | None]] = {}
        for line in lines:
            parsed_job = ftp_backend._parse_job_line(line)
            if parsed_job is not None and same_batch_job(parsed_job["job_id"], jid):
                job = parsed_job
                continue
            parsed = ftp_backend._parse_spool_table_line(line)
            if parsed is not None:
                spool[parsed[0]] = (parsed[1], parsed[2])
        if job is None:
            self.put(check, "inconclusive", reason="job_not_listed")
            return
        if not bridge._matches_jes_prefixes(self.config, job["name"], job["owner"]):
            self.put(check, "inconclusive", reason="job_not_allowlisted")
            return
        ids = sorted(sid for sid, (ddname, _) in spool.items() if ddname == "JESMSGLG")
        if not ids:
            self.put(check, "inconclusive", reason="no_jesmsglg", listed_spool_files=len(spool))
            return
        sid = ids[0]
        listed_bytes = spool[sid][1]
        started = self.clock()
        try:
            capture = session.read_spool(f"RETR {job['job_id']}.{sid}", size_hint=listed_bytes)
        except (OSError, EOFError):
            self.put(check, "inconclusive", reason="session_lost")
            raise _SessionLost("session_lost") from None
        except ftplib.Error as exc:
            self.put(check, "inconclusive", reason="retr_refused", reply_code=_reply_code(exc))
            return
        shape = spool_head_shape(bytes(capture.head), self.config.encoding)
        facts: dict[str, Any] = {
            "listed_spool_files": len(spool),
            **job_row_forms(job),
            "jesmsglg_spool_id": sid,
            "listed_byte_count": listed_bytes,
            "received_bytes": capture.total,
            "stream_complete": capture.complete,
            "elapsed_ms": int((self.clock() - started) * 1000),
            "header_shape": shape,
            "byte_count_equal": (
                listed_bytes == capture.total
                if capture.complete and listed_bytes is not None
                else None
            ),
        }
        if shape == "job_log":
            self.put(check, "pass", **facts)
        elif shape in ("jcl", "sysmsg"):
            self.put(check, "fail", reason="other_dd_shape", **facts)
        else:
            self.put(check, "inconclusive", reason="unrecognized_shape", **facts)


def job_row_forms(job: dict[str, Any]) -> dict[str, str]:
    """How this server writes a job's row, in closed words: its id (letters and digit count) and what
    stands in the completion column."""
    digits = job["job_id"].lstrip("JOB")
    completion = job["completion"]
    return {
        "job_id_form": f"{job['job_id'].removesuffix(digits)}+{len(digits)}",
        "completion_form": "not_understood" if job["completion_as_listed"]
        else "none" if completion is None else "code" if "=" in completion else "text",
    }


def _tls_version(ftp: Any) -> str | None:
    sock = getattr(ftp, "sock", None)
    version = getattr(sock, "version", None)
    if not callable(version):
        return None
    with contextlib.suppress(Exception):
        value = version()
        return value if isinstance(value, str) else None
    return None


def name_form_lines(receipt: Receipt, *, auto: bool = False) -> list[str]:
    """The airgap.env line for a known name form the probe found working, from the fixed table
    in code (never from the wire): with `auto` False, for a refused configured form; with True,
    for a key set to `auto` (the form that read the target, to pin it). Empty otherwise."""
    known = {SITE_DATASET_FORM_KEY: dict(KNOWN_DATASET_FORMS), SITE_MEMBER_FORM_KEY: dict(KNOWN_MEMBER_FORMS)}
    return [f'{record["key"]}="{known[str(record["key"])][str(record["form"])]}"'
            for record in receipt.records if record["check"] == NAME_FORM_CHECK and record["status"] == "pass"
            and (record.get("configured") == AUTO) == auto]


def run_zos_probe(
    config: FTPConfig,
    targets: ProbeTargets,
    *,
    factory: type[ftplib.FTP] = ftplib.FTP,
    breaker: LogonBreaker | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Receipt:
    """One session, one logon attempt, checks in a fixed order (control, dataset, JES, spool
    last). Always returns the whole receipt: an unexpected exception is recorded as
    `probe_error` (class name only), never raised."""
    run = _ZosRun(config, targets, clock)
    try:
        active = breaker or LogonBreaker()
        progress: list[str] = []
        try:
            ftp = ftp_backend.connect(config, factory, breaker=active, progress=progress)
        except Exception as exc:  # noqa: BLE001 — recorded as a reason code only
            run.record_setup(progress, exc, active, None)
            return run.receipt()
        run.record_setup(progress, None, active, ftp)
        try:
            run.after_logon(ftp)
        finally:
            with contextlib.suppress(Exception):
                ftp.quit()
            with contextlib.suppress(Exception):
                ftp.close()
    except Exception as exc:  # noqa: BLE001 — recorded by class name only
        run.error = exc
    return run.receipt()
