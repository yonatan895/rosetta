"""Shared policy, screening, redaction, windowing and framing layer for the read-only
z/OS MCP bridge (ADR-0003; pilot controls: ADR-0012).

All z/OS transport I/O runs behind ``ZosBackend`` (``rosetta.mcp.backend``); the default
FTP/FTPS backend lives in ``rosetta.mcp.ftp_backend``. This module owns target grammar
validation, dataset/library and JES prefix/DD allowlists, attribute guards, spool head+tail
windowing, control/bidi stripping, secret and open-PEM redaction, untrusted observation
framing, byte caps, the logon-failure breaker, and stable client error codes. Credentials
never enter error strings, logs or tool results."""

from __future__ import annotations

import codecs
import contextlib
import contextvars
import fcntl
import functools
import re
import sys
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Final, Literal

from rosetta import ebcdic, zos_files, zos_lines, zos_names
from rosetta.agent.prompt_frames import (
    ZOS,
    neutralize_observation_lines,
    observation_begin,
    observation_end,
)
from rosetta.mcp import logon_screen, read_rows
from rosetta.mcp.backend import (
    DEFAULT_ZOS_BACKEND,
    LOGON_MAY_COUNT,
    SUPPORTED_ZOS_BACKENDS,
    ZOS_BACKEND_ENV,
    ZOSMF,
    CutWord,
    DatasetAttributes,
    DatasetListing,
    DatasetRow,
    DirectoryBackend,
    FileNotListed,
    JesUnavailable,
    JobDetail,
    JobFiltersNotSet,
    JobNotListed,
    JobRecord,
    LogonFailed,
    MemberListing,
    MemberRow,
    NotCataloged,
    SourceNotFound,
    StopWord,
    Timeout,
    TlsError,
    UpstreamError,
    ZosBackend,
    ZosBackendError,
    parse_zos_backend,
)
from rosetta.mcp.directory import LISTING_MAX_LINES
from rosetta.mcp.logon_screen import (
    JOIN,
    KEY_WORDS,
    NEXT_WORD,
    OVER_LINES,
    QUOTED,
    TO_TOKEN,
    TO_VALUE,
    TOKEN,
    VALUE_CARDS,
    VALUE_WORDS,
    hidden_to,
    hide_values,
    is_assembler,
    redact_fields,
    redact_keys,
    redact_logons,
    redact_operands,
)
from rosetta.mcp.name_forms import (
    DATASET_FORM_ENV,
    DEFAULT_DATASET_FORM,
    DEFAULT_MEMBER_FORM,
    MEMBER_FORM_ENV,
    NameForms,
    check_form,
)
from rosetta.mcp.refused_names import AskedName, RefusedNames
from rosetta.mcp.step_ends import ROOM_BYTES, StepEnds
from rosetta.program_reader import asked as program_request
from rosetta.program_reader.java import asked as java_request
from rosetta.tool_names import (
    FILE_TOOLS,
    JAVA_TOOL,
    MAP_TOOL,
    PROGRAM_TOOL,
    USS_LIST,
    USS_READ,
    listed,
)
from rosetta.zos_names import (
    batch_job_number,
    dataset_pattern,
    listed_job_id,
    matches_dataset_pattern,
    same_batch_job,
)

# Closed tool vocabulary (ADR-0003 decision 2): the three reads, member_list, dataset_list and dataset_lines
# as the amendments of ADR-0003 and ADR-0012 add them, the program reader (ADR-0030), the reader of Java classes (ADR-0031), the call map (ADR-0033)
# and the two for z/OS UNIX files (ADR-0035). Any other tool is a new decision record.
CLOSED_TOOLS: tuple[str, ...] = (
    "dataset_read", "job_status", "jes_spool_read", "member_list", "dataset_list", "dataset_lines", PROGRAM_TOOL, JAVA_TOOL, MAP_TOOL, *FILE_TOOLS
)

# ADR-0012 D7: approved pilot subset.
PILOT_APPROVED_TOOLS: tuple[str, ...] = ("dataset_read", "job_status", "jes_spool_read")
DEFAULT_ENABLED_TOOLS: tuple[str, ...] = ("dataset_read",)
# The member listing, the data set list and the search inside a data set (mcp/dataset_lines.py), proposed
# amendments of ADR-0012 D2: each registered only when MCP_ENABLED_TOOLS names it. Kept apart from the
# pilot subset, which deployment configuration repeats, until a release offers it there.
LISTING_TOOLS: tuple[str, ...] = ("member_list", "dataset_list", zos_lines.TOOL)

# ADR-0012 D2: only JESMSGLG and JESYSMSG may be read from spool, and what a site lists beside them
# (`FTPConfig.spool_dds`, read by mcp/job_output.py).
ALLOWED_JES_DDS: frozenset[str] = frozenset({"JESMSGLG", "JESYSMSG"})

TRUNCATION_SUFFIX = "\n[... truncated: output exceeded the byte cap ...]"
OBS_BEGIN_PREFIX = observation_begin(ZOS)
OBS_END_MARKER = observation_end(ZOS)

# Spool window: the framed result fits max_bytes, so the agent's head-only cap of the same
# size never drops the tail or END delimiter. After FRAME_RESERVE_BYTES, 1/SPOOL_HEAD_DIVISOR
# goes to the head (job identity) and the rest to the tail (completion codes, abends).
FRAME_RESERVE_BYTES = 1024
SPOOL_HEAD_DIVISOR = 4
# Extra tail bytes so `_tail_start` usually lies before the last T bytes; safety does not
# rest on this size.
TAIL_LOOKBEHIND_BYTES = 4096
SPOOL_GAP_MARKER = (
    "[... z/OS bridge omitted about {n} bytes between the first and last parts"
    " of this spool file ...]"
)
SPOOL_STOP_MARKER = "[... z/OS bridge stopped reading after {n} bytes; the end was not read ...]"
# The agent's default zowe_mcp_timeout_s (a test pins the two equal): the spool stream budget is
# validated against it. The chart renders the agent's timeout, this default included, into the
# bridge as its call deadline (`call_timeout_s`); the bridge itself assumes none.
AGENT_CALL_TIMEOUT_DEFAULT_S = 15.0
FTP_TIMEOUT_DEFAULT_S = 15.0
SPOOL_STREAM_DEFAULT_S = 8.0

# Stable tool-error codes (client-visible; never exception or upstream text). `_tool_error` sends no
# other word, so the agent's table of them is held against this type.
# Of a member that the program reader does not read (mcp/program_text.py).
ProgramErrorCode = Literal["not_a_program", "program_not_whole", "program_too_large"]
JavaErrorCode = Literal["not_java", "java_damaged", "java_too_large"]
# Of a path of z/OS UNIX that is not what was asked for (mcp/uss_files.py).
FileErrorCode = Literal["is_directory", "not_a_directory", "not_a_file", "file_not_text"]
type ErrorCode = Literal[
    "not_found", "denied", "logon_failed", "tls_error", "jes_unavailable", "timeout", "upstream_error",
    "invalid_params", "not_configured", "not_text", "not_online", "not_readable", "names_held",
    "not_in_code_page", "is_library", "not_on_spool", "not_cataloged", "not_asked",
] | ProgramErrorCode | JavaErrorCode | FileErrorCode
NOT_FOUND: Final = "not_found"
DENIED: Final = "denied"
LOGON_FAILED: Final = "logon_failed"
TLS_ERROR: Final = "tls_error"
JES_UNAVAILABLE: Final = "jes_unavailable"
TIMEOUT: Final = "timeout"
UPSTREAM_ERROR: Final = "upstream_error"
INVALID_PARAMS: Final = "invalid_params"
NOT_TEXT: Final = "not_text"
NOT_ONLINE: Final = "not_online"
# Without a list of its own the bridge says what the server's one reply can mean, and no more.
NOT_READABLE: Final = "not_readable"
NOT_READABLE_MESSAGE = "the target was not found, or the z/OS user may not read it"
# Of a read whose data set entry the bridge looked at, and of a job log without a list of the bridge's own
# (both accepted 2026-12-25): what the source established, where one word for all would hide it.
IS_LIBRARY: Final = "is_library"
IS_LIBRARY_MESSAGE = "the data set is a library; name one member of it"
NOT_ON_SPOOL: Final = "not_on_spool"
NOT_ON_SPOOL_MESSAGE = "JES lists no such job for the z/OS user"
# Of a name or a pattern, and only where `dataset_list` may be used: elsewhere it would tell what exists
# (proposed 2026-12-26).
NOT_CATALOGED: Final = "not_cataloged"
NOT_CATALOGED_MESSAGE = (
    "the catalog shows the z/OS user no such data set: it does not exist, or the user may not see it")
NAMES_HELD: Final = "names_held"
NAMES_HELD_MESSAGE = "too many names were refused; no new name is sent for up to 15 minutes"
# Of a look that nobody asked for on this system (decided 2026-12-29 by the coordinator under the maintainer's delegation).
NOT_ASKED: Final = "not_asked"
NOT_ASKED_MESSAGE = (
    "names were refused a short time ago; those that are left are kept for requests that name this system")
NOT_IN_CODE_PAGE_MESSAGE = (
    "a text to look for has characters that the bridge's code page does not hold; nothing was looked through")
NOT_TEXT_MESSAGE = "z/OS data set is not text (undefined record format); it was not read"
NOT_ONLINE_MESSAGE = "z/OS data set is not confirmed on disk; it was not read or recalled"
JOB_FILTERS_MESSAGE = (  # with `jes_unavailable` (accepted 2026-12-25)
    "the z/OS server did not confirm the job filters (owner, name, status) of this request, "
    "so it is not known whether the job exists")

# Closed forms of a data set's attributes (the record formats SITE RECFM documents, and the
# organisations the DIR listing documents); any other value is reported as "unknown".
UNKNOWN = "unknown"
RECFM_VALUES: frozenset[str] = frozenset({
    "F", "FA", "FB", "FBA", "FBM", "FBS", "FBSA", "FBSM", "FM", "FS", "FSA", "FSM",
    "U", "UA", "UM",
    "V", "VA", "VB", "VBA", "VBM", "VBS", "VBSA", "VBSM", "VM", "VS", "VSA", "VSM",
})
DSORG_VALUES: frozenset[str] = frozenset({"PS", "PO", "PO-E", "HFS"})
RECORD_SIZE_MAX = 32767
LIBRARY_DSORGS: frozenset[str] = frozenset({"PO", "PO-E"})
UNDEFINED_RECFM: frozenset[str] = frozenset({"U", "UA", "UM"})

# Fixed lines inside a member listing (model-visible; counts are the only variable part).
LISTING_ORDER_LINE = "Newest changed first; members without statistics follow, by name."
LISTING_NO_DATES_LINE = (
    "No member in this list has a changed date, so the latest member cannot be told from it. "
    "Members are listed by name."
)
LISTING_EMPTY_LINE = "No member matches."
# Instead of it when lines could not be read or the reading stopped (accepted 2026-12-25).
LISTING_NONE_SHOWN_LINE = "No matching member is shown."
LISTING_LEFT_OUT_LINE = "Directory lines left out because they could not be read as members: {n}."
LISTING_NOT_SHOWN_LINE = "Members not shown: {n}. A longer prefix narrows the list."
LISTING_LINE_CAP_LINE = (
    "The bridge stopped reading the directory after {n} lines, so the newest members may be "
    "missing. A longer prefix narrows the list."
)

# Fixed lines inside a data set list (accepted 2026-12-24; counts are the only variable part).
DATASETS_ORDER_LINE = "Data set names that match, by name."
DATASETS_NONE_LINE = "No matching data set name is shown."
DATASETS_NOT_PERMITTED_LINE = (
    "Matching names left out because the lists of this bridge do not permit them: {n}."
)
DATASETS_LEFT_OUT_LINE = "Lines left out because they could not be read as a matching data set name: {n}."
DATASETS_NOT_SHOWN_LINE = "Names not shown: {n}. A narrower pattern shortens the list."
DATASETS_LINE_CAP_LINE = (
    "The bridge stopped reading this list after {n} lines, so names may be missing. "
    "A narrower pattern shortens the list."
)
DATASETS_TIME_CAP_LINE = (
    "The bridge stopped reading this list when its time was over, after {n} lines, so names may be "
    "missing. A narrower pattern shortens the list."
)

# Fixed lines at the start of a job list that left something out (model-visible).
JOBS_OTHER_KINDS_LINE = (
    "Started tasks, TSO sessions and job groups left out: {n}. Only batch jobs are read."
)
JOBS_NOT_PERMITTED_LINE = "Jobs left out because the lists of this bridge do not permit them: {n}."
JOBS_NONE_LINE = "No matching jobs. z/OS lists only jobs that are still on the spool and that its user may see."
# After it when a number was asked for: a job may have a name of that form, and none was looked for.
JOBS_NO_NUMBER_LINE = "Only the job number was looked for. A job whose name has this form is found by its name with its owner."
# After it when a name was asked for that has the form of a job's number, however it is written.
JOBS_NO_NAME_LINE = (
    "Only a job of this name was looked for, and no job number. A batch job is found by its number alone, as JOB and five "
    "digits, with the zeros in front; started tasks and TSO sessions are not read."
)
_LIKE_A_NUMBER_RE = re.compile(r"(?:JOB|J|STC|TSU)[0-9]{1,7}|[ST][0-9]{7}", re.ASCII)
JOBS_LEFT_OUT_LINE = "Lines left out because they could not be read as jobs: {n}."
JOBS_SERVER_LIMIT_LINE = (
    "The z/OS server stopped this list at its own limit, so jobs may be missing."
)
# (accepted 2026-12-25)
JOBS_FILTERS_LINE = "This list may be incomplete, because z/OS did not confirm the filter: {names}."
COMPLETION_AS_LISTED = "completion as listed: "
CLASS_OR_COMPLETION_AS_LISTED = "class or completion as listed: "

_QUALIFIER_RE = re.compile(r"^[A-Z#$@][A-Z0-9#$@-]{0,7}$")
_MEMBER_RE = re.compile(r"^[A-Z#$@][A-Z0-9#$@]{0,7}$")
_JES_IDENT_RE = re.compile(r"^[A-Z#$@][A-Z0-9#$@]{0,7}$")
_SPOOL_ID_RE = re.compile(r"^\d{1,5}$")
_CHANGED_RE = re.compile(r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}$")
_FORBIDDEN_NAME_CHARS = frozenset("'\"*?%/\\")

# Redaction patterns (applied after control/bidi stripping).
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
# Open-ended keys (after complete blocks): a BEGIN whose END the byte cap cut off redacts
# to the text end; an END without its BEGIN redacts from the text start.
_PEM_OPEN_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*\Z")
_PEM_OPEN_END_RE = re.compile(r"\A[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
PRIVATE_KEY_RULES = (_PEM_PRIVATE_KEY_RE, _PEM_OPEN_BEGIN_RE, _PEM_OPEN_END_RE)
# One BEGIN or END line of those patterns, for tracking a key across a read.
_PEM_MARKER_RE = re.compile(r"-----(BEGIN|END) [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END_RE = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")
_GAP = rf"(?:\s++|{TO_VALUE})"
_VALUE = rf"(?:{QUOTED}|(?:{JOIN}|[^\s,;])++)"
_KV_SECRET_RE = re.compile(rf"(?i)\b({VALUE_WORDS})({_GAP}*[=:]{_GAP}*)(?:\((?:{logon_screen.MARK}|[^)\n])*+\)?|{_VALUE})")
_QUOTED_KEY_RE = re.compile(
    rf"(?i)\b((?:{VALUE_WORDS}){logon_screen.KEY_QUOTE}{_GAP}*[=:]{_GAP}*){logon_screen.NO_LITERAL}{logon_screen.KEYED_VALUE}"
)
_SPACE_PASSWORD_RE = re.compile(
    rf"(?i)\b(password|passwd|passphrase)(\s*+{NEXT_WORD}(?!\s*[^\s,;]+,)\s*+|\s++)"
    r"(?!(?:is|was|were|for|to|in|of|not|must|should|cannot|expired|revoked|"
    r"changed|required|invalid|failed|error|length|rules?|policy)\b)"
    rf"{_VALUE}"
)
_AUTH_SCHEME_RE = re.compile(rf"(?i)\b(Bearer|Basic)({TO_TOKEN})(?=[A-Za-z0-9._~+/=-]{{8}}){TOKEN}++")
# What one of these three rules finds and is no secret as a whole: the rule stays as it is, and leaves that alone.
_PLAIN_RE = re.compile(r"(?:[^\W\d]+(?!\w)|\d{1,4}(?!\w)|\W)*")
_ON_NEXT_LINE_RE = re.compile(
    r"(?i)['\"]|\(\[REDACTED\]|\S++[ \t]*+(?:\d{8}[ \t]*+)?(?:\n|\Z)|(?=\S*[A-Z])(?=\S*\d)\S{4}")
_LABELLED_RE = re.compile(rf"(?i)(?<=\n){logon_screen.LABELLED}")
_BASIC_WORD_RE = re.compile(r"(?:[A-Z]?[a-z]{1,15}|[A-Z]{1,15})(?:[-/.]+[a-z]{0,15})*")
_TOKEN_OPERAND_RE = re.compile(r"TOKEN=[A-Z@#$]{1,8}")


def _no_secret(match: re.Match[str], *, assembler: bool) -> bool:
    text, at, end = match.string, match.end(match.lastindex or 0), match.end()
    if end - at > logon_screen.SHORT:
        return False
    if match.re is _AUTH_SCHEME_RE:
        return match[1].lower() == "basic" and _BASIC_WORD_RE.fullmatch(text, at, end) is not None
    if match.re is _KV_SECRET_RE:
        # In a program of assembler language an operand that names a field.
        return assembler and _TOKEN_OPERAND_RE.fullmatch(match.group()) is not None or (
            logon_screen.NO_VALUE_RE.match(text, at) is not None and _PLAIN_RE.fullmatch(text, at, end) is not None)
    if logon_screen.names_a_card(text, match.start(), at):
        return True
    if match[2].isspace() and "\n" in match[2]:
        # A password stands alone there, is quoted, or has digits and is no label of a statement in or below a remark of assembler language.
        remark = assembler or text.startswith("*", text.rfind("\n", max(0, match.start() - 80), match.start()) + 1)
        if _ON_NEXT_LINE_RE.match(text, at) is None or (remark and _LABELLED_RE.match(text, at)):
            return "\n" not in text[at:end]
    found = logon_screen.NO_PASSWORD_RE.match(text, at)
    return found is not None and (found.end() == end or _PLAIN_RE.fullmatch(text, at, end) is not None)


# Spool text imitating the bridge's own window markers.
_WINDOW_MARKER_RE = re.compile(r"(?i)\[\s*\.\.\.\s*z/OS\s+bridge\b[^\n]*")
# A key up to where its value may start, and the rules that can run on from it over a line end.
_TO_VALUE = r"(?:[\s=:(+\\-]++|\d{8}(?=\s))*+"
_KEY_RE = re.compile(rf"(?i)(?:{VALUE_WORDS}|{KEY_WORDS}|{logon_screen.PASSWORD_STEMS}){_TO_VALUE}")
_OVER_LINES = (_KV_SECRET_RE, _SPACE_PASSWORD_RE, _AUTH_SCHEME_RE, *OVER_LINES, _QUOTED_KEY_RE, *logon_screen.KEYS_OVER_LINES)
# The cut start of a tail ring, whose keyword may be lost: a line of two words at most, and the lines
# that a continuation mark or a comma leaves open or that a JCL card continues in column 16, as it
# does a quoted value. The clauses of a field of COBOL follow its name on lines of their own.
_CUT_START_RE = re.compile(
    rf"(?:[ \t]*+(?:\S++[ \t]*+){{0,2}}\n(?:[ \t]*+(?:PIC|VALUE)\b[^\n]*\n)*+)?(?:[^\n]*\\{logon_screen.CARD_END})*+"
    rf"(?:[^\n]*[-+,]{logon_screen.CARD_END}|[^\n]*\n(?=// {{13}}\S)){{0,{VALUE_CARDS}}}{_TO_VALUE}"
)


class _CallerLeft(TimeoutError):
    """The caller went away before its FTP connection was opened, so none is opened. Classified
    as the timeout it would have become; the answer has no reader."""


class _LogonBreakerOpen(Exception):
    """Logon-failure breaker is open; no backend connection or logon attempted."""


class _DeniedError(Exception):
    """Target or operation denied by bridge policy before or during execution."""


class _InvalidParamsError(Exception):
    """Malformed target or tool parameter rejected before any backend call."""


def _has_disallowed_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) >= 127 or ch in _FORBIDDEN_NAME_CHARS for ch in value)


def parse_dataset_target(dataset: str, member: str | None = None) -> tuple[str, str | None]:
    """Validate and canonicalize an exact MVS dataset or PDS(MEMBER) target.

    Refuses quotes, wildcards, relative GDGs, control/non-ASCII, internal whitespace and
    double members."""
    if not isinstance(dataset, str) or _has_disallowed_chars(dataset):
        raise _InvalidParamsError("dataset contains invalid characters")
    raw_dsn = dataset.strip(" ")
    if not raw_dsn or " " in raw_dsn:
        raise _InvalidParamsError("dataset must be a single valid MVS name")

    raw_mem: str | None = None
    if member is not None:
        if not isinstance(member, str) or _has_disallowed_chars(member):
            raise _InvalidParamsError("member contains invalid characters")
        if member != "":
            stripped = member.strip(" ")
            if not stripped or " " in stripped or "(" in stripped or ")" in stripped:
                raise _InvalidParamsError("member must be a valid PDS member name")
            raw_mem = stripped

    mem_part: str | None
    if "(" in raw_dsn or ")" in raw_dsn:
        if raw_mem is not None:
            raise _InvalidParamsError("member must not be specified both inline and separately")
        if raw_dsn.count("(") != 1 or raw_dsn.count(")") != 1 or not raw_dsn.endswith(")"):
            raise _InvalidParamsError("malformed PDS member syntax")
        dsn_part, _, rest = raw_dsn.partition("(")
        mem_part = rest[:-1]
        if not mem_part:
            raise _InvalidParamsError("PDS member name must not be empty")
    else:
        dsn_part = raw_dsn
        mem_part = raw_mem

    dsn = dsn_part.upper()
    if not dsn or len(dsn) > 44 or dsn.startswith(".") or dsn.endswith(".") or ".." in dsn:
        raise _InvalidParamsError("dataset name length or dot placement is invalid")
    qualifiers = dsn.split(".")
    if len(qualifiers) > 22 or any(not _QUALIFIER_RE.fullmatch(q) for q in qualifiers):
        raise _InvalidParamsError("dataset qualifier is invalid")

    mem: str | None = None
    if mem_part is not None:
        mem = mem_part.upper()
        if not _MEMBER_RE.fullmatch(mem):
            raise _InvalidParamsError("PDS member name is invalid")
    return dsn, mem


def canonical_dataset_name(dsn: str, member: str | None = None) -> str:
    return f"{dsn}({member})" if member else dsn


def _split_list(raw: str | Sequence[str]) -> list[str]:
    if isinstance(raw, str):
        return [item.strip() for item in re.split(r"[,\n]", raw) if item.strip()]
    return [item.strip() for item in raw if isinstance(item, str) and item.strip()]


def parse_dataset_allowlist(raw: str | Sequence[str]) -> tuple[str, ...]:
    """Validate and canonicalize operator-configured exact dataset allowlist."""
    entries: list[str] = []
    seen: set[str] = set()
    for item in _split_list(raw):
        try:
            dsn, mem = parse_dataset_target(item)
        except _InvalidParamsError as exc:
            raise ValueError(f"invalid dataset allowlist entry: {exc}") from exc
        canonical = canonical_dataset_name(dsn, mem)
        if canonical not in seen:
            seen.add(canonical)
            entries.append(canonical)
    return tuple(entries)


def parse_library_allowlist(raw: str | Sequence[str]) -> tuple[str, ...]:
    """Validate and canonicalize operator-configured whole-library entries (ADR-0012 D2 as
    amended): each an exact partitioned dataset name with no member, under the same name rule as
    the exact list. An entry admits a request for one exact member of that library, never a read
    of the library itself or of any other name; while member_list is registered, it also admits
    one bounded listing of that library's members (proposed amendment of ADR-0012 D2)."""
    entries: list[str] = []
    seen: set[str] = set()
    for item in _split_list(raw):
        try:
            dsn, mem = parse_dataset_target(item)
        except _InvalidParamsError as exc:
            raise ValueError(f"invalid library allowlist entry: {exc}") from exc
        if mem is not None:
            raise ValueError("invalid library allowlist entry: a library entry names no member")
        if dsn not in seen:
            seen.add(dsn)
            entries.append(dsn)
    return tuple(entries)


def parse_enabled_tools(raw: str | Sequence[str]) -> tuple[str, ...]:
    """Validate `MCP_ENABLED_TOOLS` against the ADR-0012 pilot subset, the listing tools, the
    search inside a data set and the two for z/OS UNIX files (non-empty)."""
    items = _split_list(raw)
    if not items:
        raise ValueError("MCP_ENABLED_TOOLS must name at least one approved tool")
    enabled: list[str] = []
    seen: set[str] = set()
    for name in items:
        if name not in (*PILOT_APPROVED_TOOLS, *LISTING_TOOLS, *FILE_TOOLS):
            raise ValueError(f"tool is not in the approved pilot subset: {name}")
        if name not in seen:
            seen.add(name)
            enabled.append(name)
    return tuple(enabled)


def parse_jes_prefixes(raw: str | Sequence[str]) -> tuple[str, ...]:
    """Validate JES jobname/owner prefixes (exact prefixes, never wildcards)."""
    entries: list[str] = []
    seen: set[str] = set()
    for item in _split_list(raw):
        if _has_disallowed_chars(item) or " " in item:
            raise ValueError("JES prefix contains invalid or wildcard characters")
        upper = item.upper()
        if not _JES_IDENT_RE.fullmatch(upper):
            raise ValueError("JES prefix must match [A-Z#$@][A-Z0-9#$@]{0,7}")
        if upper not in seen:
            seen.add(upper)
            entries.append(upper)
    return tuple(entries)


# The kinds of name a site may leave to its security product (MCP_SECURITY_PRODUCT_DECIDES).
DATASETS = "datasets"
JOBS = "jobs"
OPEN_KINDS: tuple[str, ...] = (DATASETS, JOBS)


def parse_open_kinds(raw: str | Sequence[str]) -> tuple[str, ...]:
    """The kinds of name the security product alone decides (ADR-0012 D2 as proposed 2026-12-22)."""
    kinds = _split_list(raw)
    if any(kind not in OPEN_KINDS for kind in kinds):
        raise ValueError("MCP_SECURITY_PRODUCT_DECIDES must name only datasets and jobs")
    return tuple(dict.fromkeys(kinds))


@dataclass(frozen=True, slots=True)
class FTPConfig:
    """Connection settings and ADR-0012 policy bounds; the password arrives via env only.

    `"plain"` transport requires `plain_ftp_accepted=True`; `"ftps"` never downgrades."""

    host: str
    user: str
    password: str
    port: int = 21
    timeout_s: float = FTP_TIMEOUT_DEFAULT_S
    max_bytes: int = 262144
    transport_mode: Literal["ftps", "plain"] = "ftps"
    plain_ftp_accepted: bool = False
    ca_file: str | None = None
    encoding: str = "latin-1"  # TYPE A output code page; latin-1 maps every byte, never fails
    dataset_allowlist: tuple[str, ...] = ()
    # Whole libraries: any one exact member of a listed library (ADR-0012 D2 as amended).
    library_allowlist: tuple[str, ...] = ()
    enabled_tools: tuple[str, ...] = DEFAULT_ENABLED_TOOLS
    jes_jobname_prefixes: tuple[str, ...] = ()
    jes_owner_prefixes: tuple[str, ...] = ()
    # The DD names of job output that may be read beside the two logs (MCP_SPOOL_DDS); empty: none.
    spool_dds: tuple[str, ...] = ()
    # Load modules may be read as text (MCP_PROGRAM_READER): this alone enables zos_program_text.
    program_reader: bool = False
    # Java classes may be read as text (MCP_JAVA_READER): this alone enables zos_java_text.
    java_reader: bool = False
    # The call map of a program may be asked for (MCP_PROGRAM_MAP): with program_reader it enables zos_program_map.
    program_map: bool = False
    # Where C of a program is made, and the token for it (MCP_DECOMPILER_URL, MCP_DECOMPILER_TOKEN); empty: nobody asks for C.
    decompiler_url: str = ""
    decompiler_token: str = field(default="", repr=False)
    # The kinds of name with no list here on purpose: what the z/OS user may read is then the
    # security product's to say. An empty list alone still denies, so a lost value never widens.
    security_product_decides: tuple[str, ...] = ()
    # The z/OS systems this bridge speaks for (MCP_SYSTEMS), at a site with several; empty: one unnamed.
    systems: tuple[str, ...] = ()
    # Stream ceilings of jes_spool_read and dataset_lines: past either, the read stops where it is.
    spool_stream_max_bytes: int = 16 * 1024 * 1024
    spool_stream_max_s: float = SPOOL_STREAM_DEFAULT_S
    # FTP sessions this process may have open at once (MCP_FTP_MAX_SESSIONS); 0: no limit.
    max_sessions: int = 0
    # Lines of one library's directory a member listing reads (zos.max_listing_lines, limits.py).
    listing_max_lines: int = LISTING_MAX_LINES
    # A tools/call's total deadline from its arrival (MCP_FTP_CALL_TIMEOUT_S): the agent's z/OS
    # read timeout, so the bridge stops when its reader has stopped waiting (`CallDeadline`).
    # None (unset): no total deadline, as a bridge that does not know its agent's wait must not
    # cut a call that agent still waits for.
    call_timeout_s: float | None = None
    # dataset_read asks for the data set's directory entry first (MCP_DATASET_ATTRIBUTES).
    dataset_attributes: bool = False
    # How a data set and a member name are written on the wire (name_forms.py; site keys).
    dataset_form: str = DEFAULT_DATASET_FORM
    member_form: str = DEFAULT_MEMBER_FORM
    # Backend selector (`MCP_ZOS_BACKEND`, default `"ftp"`; unknown values fail closed).
    backend: str = DEFAULT_ZOS_BACKEND
    # The EBCDIC page of the texts, named in each z/OSMF request (MCP_ZOSMF_CODE_PAGE); empty: that server's own.
    code_page: str = ""
    # The forms in use for the life of this configuration (one per bridge process): with
    # `auto` it holds the learned form per kind. Built from the two fields above.
    name_forms: NameForms = field(init=False, repr=False, compare=False)
    # The refused names of this process (refused_names.py), used only for an open kind.
    refused_names: RefusedNames = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "backend", parse_zos_backend(self.backend))
        if self.backend == ZOSMF:
            if self.code_page and not re.fullmatch(r"IBM-\d{3,5}", self.code_page, re.ASCII):
                raise ValueError("the z/OSMF code page must be written as IBM-1047 is")
            object.__setattr__(self, "encoding", "utf-8")  # each text is asked for in it
        if self.transport_mode not in ("ftps", "plain"):
            raise ValueError("transport_mode must be 'ftps' or 'plain'")
        if self.transport_mode == "plain" and not self.plain_ftp_accepted:
            raise ValueError("plain FTP requires explicit owner acceptance (plain_ftp_accepted=True)")
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        if self.max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if self.decompiler_url and not (self.program_reader and re.fullmatch(r"http://[a-z0-9.-]+(?::[0-9]{1,5})?", self.decompiler_url)
                                        and re.fullmatch(r"[A-Za-z0-9_-]{16,}", self.decompiler_token)):
            raise ValueError("MCP_DECOMPILER_URL needs MCP_PROGRAM_READER=true, the form http://NAME:PORT and a token of 16 or more of A-Za-z0-9_- in MCP_DECOMPILER_TOKEN")
        if self.spool_stream_max_bytes < self.max_bytes:
            raise ValueError("spool_stream_max_bytes must be at least max_bytes")
        agent_wait_s = max(self.call_timeout_s or 0.0, AGENT_CALL_TIMEOUT_DEFAULT_S)
        if not 0 < self.spool_stream_max_s < agent_wait_s:
            raise ValueError(
                "spool_stream_max_s must be positive and below the agent's "
                f"{agent_wait_s:g}s call timeout"
            )
        if self.max_sessions < 0:
            raise ValueError("max_sessions must be 0 (no limit) or a positive number of sessions")
        if self.call_timeout_s is not None and not self.call_timeout_s > self.spool_stream_max_s:
            raise ValueError("call_timeout_s must be above spool_stream_max_s")
        try:
            codecs.lookup(self.encoding)
        except LookupError as exc:
            raise ValueError(f"unknown encoding: {self.encoding}") from exc
        object.__setattr__(self, "enabled_tools", (
            *parse_enabled_tools([name for name in self.enabled_tools if name not in (PROGRAM_TOOL, JAVA_TOOL, MAP_TOOL)]),
            *([PROGRAM_TOOL] if self.program_reader else []), *([JAVA_TOOL] if self.java_reader else []),
            *([MAP_TOOL] if self.program_reader and self.program_map else [])))
        object.__setattr__(
            self, "dataset_allowlist", parse_dataset_allowlist(self.dataset_allowlist)
        )
        object.__setattr__(
            self, "library_allowlist", parse_library_allowlist(self.library_allowlist)
        )
        object.__setattr__(
            self, "jes_jobname_prefixes", parse_jes_prefixes(self.jes_jobname_prefixes)
        )
        object.__setattr__(
            self, "jes_owner_prefixes", parse_jes_prefixes(self.jes_owner_prefixes)
        )
        object.__setattr__(self, "spool_dds", zos_names.spool_dds(self.spool_dds))
        object.__setattr__(
            self, "security_product_decides", parse_open_kinds(self.security_product_decides)
        )
        for kind, lists in (
            (DATASETS, (self.dataset_allowlist, self.library_allowlist)),
            (JOBS, (self.jes_jobname_prefixes, self.jes_owner_prefixes)),
        ):
            if kind in self.security_product_decides and any(lists):
                raise ValueError(f"MCP_SECURITY_PRODUCT_DECIDES names {kind} while a list of them is set")
        if files := [name for name in self.enabled_tools if name in FILE_TOOLS]:
            if DATASETS not in self.security_product_decides:
                raise ValueError(f"MCP_ENABLED_TOOLS names {listed(files)}, for which the security product alone must decide "
                                 "(MCP_SECURITY_PRODUCT_DECIDES=datasets): no list of this bridge names a z/OS UNIX path")
            if unknown := [page for page in self.unix_pages if ebcdic.table_of(page) is None]:
                raise ValueError(f"MCP_ENABLED_TOOLS names {listed(files)}, and {unknown[0]} is no EBCDIC code page that this bridge can read")
        object.__setattr__(self, "refused_names", RefusedNames())
        check_form(DATASET_FORM_ENV, self.dataset_form, member=False)
        check_form(MEMBER_FORM_ENV, self.member_form, member=True)
        object.__setattr__(self, "name_forms", NameForms(self.dataset_form, self.member_form))

    @property
    def text_page(self) -> str:
        """The codec that holds the characters a text of z/OS can have. Over z/OSMF that is the EBCDIC page:
        a text to look for that the page lacks is refused, never reported as missing. Of a page that
        Python does not know only the plain ASCII characters are taken as held."""
        if self.backend != ZOSMF:
            return self.encoding
        number = self.code_page.removeprefix("IBM-") or "1047"
        if number == "1047":
            return "latin-1"  # the same characters in another order
        try:
            return codecs.lookup(f"cp{int(number):03d}").name
        except LookupError:
            return "ascii"

    @property
    def unix_pages(self) -> tuple[str, ...]:
        """The EBCDIC pages that a z/OS UNIX file may be in, in the order in which they are tried: the connection's own and
        that of z/OS UNIX. An FTP connection names only the page of its answers, and IBM-424 goes with a Hebrew one."""
        own = self.code_page if self.backend == ZOSMF else (
            "IBM-424" if codecs.lookup(self.encoding).name in ("iso8859-8", "cp1255") else "")
        return tuple(dict.fromkeys(filter(None, (own, ebcdic.UNIX_PAGE))))


# One refused logon stops all further ones. A password that went out and whose answer was not recorded
# may have been counted by the security product, so the second in a row stops them too.
_LOGON_STOP = 2
_LOGON_REFUSED = 3
LOGON_STOPPED = (
    "mcp bridge: the z/OS FTP logon was refused, so no further logon is sent until an operator acts: correct the "
    "user's Secret and replace the pod (docs/deploy.md#zos-logon-stop)"
)
LOGON_UNANSWERED = (
    "mcp bridge: two z/OS FTP logons in a row ended without a recorded answer, so no further logon is sent until an "
    "operator acts: check whether this container or a site probe was stopped during a logon, whether the FTP server "
    "answers, and with the security team whether the user is suspended; then replace the pod "
    "(docs/deploy.md#zos-logon-stop)"
)
LOGON_COUNT_UNUSABLE = (
    "mcp bridge: the count of z/OS FTP logons cannot be read or written, so no logon is sent: check that the "
    "pod's /tmp volume is writable and not full, or replace the pod; the next read tries again "
    "(docs/deploy.md#zos-logon-stop)"
)


def for_connection(backend: str, text: str) -> str:
    """A fixed text of the bridge for the connection in use: over z/OSMF "z/OS" stands where it names FTP."""
    return re.sub(r"(?:z/OS )?FTPS?\b", "z/OS", text) if backend == ZOSMF else text


def _logon_count(exc: Exception) -> int:
    """What a failed session setup adds to the count: 0 when no password went out, or the server
    answered that its service is not available."""
    if isinstance(exc, LogonFailed):
        return _LOGON_REFUSED
    link: BaseException | None = exc
    while link is not None:
        if LOGON_MAY_COUNT in getattr(link, "__notes__", ()):
            return 1 if isinstance(link, (OSError, EOFError)) else _LOGON_REFUSED
        link = link.__cause__
    return 0


class LogonBreaker:
    """Stops logons before the security product suspends the shared user (ADR-0012 D9). One logon
    is under way at a time. Each is counted before it starts, as one without an answer, and the count is
    corrected when the answer is known: a success clears it, a refusal stops. After a refused one, or two in
    a row without an answer, none is sent until an operator acts: `reset()`, or a new pod. Time never starts
    them again. `state_file` keeps the count over a restart of the container, whenever it dies, and shares
    the count and the one logon at a time with the site probe run beside the bridge. A count that cannot
    be written admits no logon."""

    def __init__(self, *, state_file: Path | None = None, backend: str = DEFAULT_ZOS_BACKEND) -> None:
        self._state_file = state_file
        self._backend = backend  # for the words of its lines only: the count is one for both connections
        self._cond = threading.Condition(threading.Lock())
        self._count = 0
        self._in_flight = False
        self._lock_file: IO[str] | None = None
        self._unusable = False
        self._told: str | None = None

    def _claim_locked(self) -> bool:
        """The turn to log on, held over every process that shares the file (the kernel takes it back when
        one dies), with the count read under it. False: another process has it, or no lock can be had."""
        if self._state_file is None:
            return True
        try:
            lock_file = open(f"{self._state_file}.lock", "w", encoding="ascii")  # noqa: SIM115 - held over the logon
        except OSError:
            self._unusable = True
            return False
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._unusable = not isinstance(exc, BlockingIOError)
            lock_file.close()
            return False
        self._unusable = False
        self._lock_file = lock_file
        # Below the stop the file has the newer word: the other process may have logged on since.
        self._count = max(self._count, self._stored()) if self._count >= _LOGON_STOP else self._stored()
        return True

    def _release_locked(self) -> None:
        if self._lock_file is not None:
            self._lock_file.close()
            self._lock_file = None

    def _stored(self) -> int:
        if self._state_file is None:
            return 0
        try:
            return int(self._state_file.read_text(encoding="ascii"))
        except FileNotFoundError:
            return 0
        except (OSError, ValueError):  # it was written, and does not say how far
            return _LOGON_STOP

    def _store_locked(self, count: int) -> bool:
        """Whole or not at all: a kill leaves the old count or the new one."""
        if self._state_file is None:
            return True
        try:
            if count:
                new = Path(f"{self._state_file}.new")
                new.write_text(str(count), encoding="ascii")
                new.replace(self._state_file)
            else:
                self._state_file.unlink(missing_ok=True)
        except OSError:
            self._unusable = True
            return False
        self._unusable = False
        return True

    def _why(self, count: int) -> str | None:
        if count >= _LOGON_STOP:
            line = LOGON_STOPPED if count >= _LOGON_REFUSED else LOGON_UNANSWERED
        elif self._unusable:
            line = LOGON_COUNT_UNUSABLE
        else:
            return None
        return for_connection(self._backend, line)

    def _tell(self, line: str | None) -> None:
        """Log once why no logon is sent."""
        if line and line != self._told:
            print(line, file=sys.stderr, flush=True)
        self._told = line

    @contextlib.contextmanager
    def logon_slot(self, *, wait_s: float) -> Iterator[None]:
        """Admit one logon attempt, counted before the block runs; record its outcome when it exits.

        Raises `_LogonBreakerOpen` once stopped or when the count cannot be kept, `TimeoutError` after
        `wait_s`."""
        deadline = time.monotonic() + wait_s
        with self._cond:
            while self._in_flight or not self._claim_locked():
                if self._unusable and not self._in_flight:
                    self._tell(self._why(self._count))
                    raise _LogonBreakerOpen("FTP logon breaker is open")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("no logon slot within the FTP timeout")
                self._cond.wait(min(remaining, 0.1))  # another process cannot notify
            if self._count >= _LOGON_STOP or not self._store_locked(self._count + 1):
                self._release_locked()
                self._tell(self._why(self._count))
                raise _LogonBreakerOpen("FTP logon breaker is open")
            self._in_flight = True
        added: int | None = 1  # None: the logon succeeded
        try:
            yield
            added = None
        except Exception as exc:
            added = _logon_count(exc)
            raise
        finally:
            with self._cond:
                self._in_flight = False
                self._count = 0 if added is None else min(_LOGON_REFUSED, self._count + added)
                self._store_locked(self._count)
                self._release_locked()
                self._cond.notify_all()
                self._tell(self._why(self._count))

    def reset(self) -> bool:
        """The operator's: logons start again. False, and nothing changed, while a logon is under way or
        when the count cannot be written."""
        with self._cond:
            if self._in_flight or not self._claim_locked():
                return False
            done = self._store_locked(0)
            if done:
                self._count = 0
            self._release_locked()
            self._tell(self._why(self._count))
            return done

    def why_stopped(self) -> str | None:
        """The log line for the operator while no logon is sent. The count is only looked at here: the one
        in the file can be that of a logon under way in the other process."""
        with self._cond:
            return self._why(self._count if self._in_flight else max(self._count, self._stored()))

    def is_open(self) -> bool:
        return self.why_stopped() is not None


class SessionCap:
    """At most `limit` FTP sessions open at once in this process (`MCP_FTP_MAX_SESSIONS`).

    A session is one control connection with the data connection of its current transfer. A
    call takes a slot before its connection is opened and gives it back once QUIT was tried and
    the socket closed. A call that finds no slot waits, first come first served, until `wait_s`
    after it arrived (`arrive`); from then on it takes none, gets `TimeoutError` and opens
    nothing."""

    def __init__(
        self, limit: int, *, wait_s: float, clock: Callable[[], float] = time.monotonic, name: str = "ftp"
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self._name = name  # of the connection, in the log lines
        self._limit = limit
        self._wait_s = wait_s
        self._clock = clock
        self._cond = threading.Condition(threading.Lock())
        self._open = 0
        self._waiting: deque[SessionCall] = deque()

    def arrive(self, within_s: float | None = None) -> SessionCall:
        """One call's place at the cap. Its deadline is fixed here, when the request arrives, so
        time the call spends queued for a worker thread is part of its wait; `within_s` (the
        call's own total, `call_timeout_s`) can only shorten it."""
        wait_s = self._wait_s if within_s is None else min(self._wait_s, within_s)
        return SessionCall(self, self._clock() + wait_s)

    def _counts(self) -> str:
        return f"limit={self._limit} open={self._open} waiting={len(self._waiting)}"

    def _take(self, call: SessionCall) -> None:
        call.refuse_if_left()
        with self._cond:
            in_time = call._deadline - self._clock() > 0
            if in_time and self._open < self._limit and not self._waiting:
                self._open += 1
                call._held = True
                return
            if in_time:
                self._waiting.append(call)
            counts = self._counts()
        if in_time:
            # Whatever ends the wait, the log write included, the call leaves the line.
            try:
                print(f"mcp bridge: {self._name} session wait {counts}", file=sys.stderr, flush=True)
                with self._cond:
                    # The deadline is asked first: a slot that comes free after it is not taken.
                    while not call._left and (remaining := call._deadline - self._clock()) > 0:
                        if self._open < self._limit and self._waiting[0] is call:
                            self._open += 1
                            call._held = True
                            break
                        self._cond.wait(remaining)
            finally:
                with self._cond:
                    self._waiting.remove(call)
                    counts = self._counts()
                    self._cond.notify_all()  # the next in line may be first now
        if call._held:
            return
        call.refuse_if_left()
        print(f"mcp bridge: {self._name} session wait timed out {counts}", file=sys.stderr, flush=True)
        raise TimeoutError("no FTP session slot within the FTP timeout")

    def _give_back(self, call: SessionCall) -> None:
        with self._cond:
            if call._held:
                call._held = False
                self._open -= 1
                self._cond.notify_all()


class SessionCall:
    """One call at a `SessionCap`: its deadline and the slot it holds."""

    def __init__(self, cap: SessionCap, deadline: float) -> None:
        self._cap = cap
        self._deadline = deadline
        self._held = False
        self._left = False

    def take(self) -> None:
        """Take a slot, waiting for one until the deadline (`TimeoutError`) or until the caller
        is known to have left (`caller_left`)."""
        self._cap._take(self)

    def caller_left(self) -> None:
        """The call's caller went away (any thread): a wait for a slot ends now."""
        with self._cap._cond:
            self._left = True
            self._cap._cond.notify_all()

    def refuse_if_left(self) -> None:
        """Raise (a `TimeoutError`) when the caller is known to have left: asked before a slot is
        taken and again before the connection is opened."""
        with self._cap._cond:
            if not self._left:
                return
            counts = self._cap._counts()
        print(f"mcp bridge: {self._cap._name} session not opened, caller left {counts}", file=sys.stderr, flush=True)
        raise _CallerLeft("the caller left before its FTP connection was opened")

    def give_back(self) -> None:
        """Give the slot back: once, however often it is called and whether or not one is held."""
        self._cap._give_back(self)

    def remaining(self) -> float:
        """Seconds left to the deadline: what the wait for a logon slot may still take."""
        return self._deadline - self._cap._clock()


def session_cap(
    config: FTPConfig, *, clock: Callable[[], float] = time.monotonic
) -> SessionCap | None:
    """The cap of a process serving `config`; None while `max_sessions` is 0, so a bridge
    without the key has no cap on its path. A call waits `timeout_s` for a slot at most."""
    if config.max_sessions == 0:
        return None
    return SessionCap(config.max_sessions, wait_s=config.timeout_s, clock=clock, name="z/OS" if config.backend == ZOSMF else "ftp")


class CallDeadline:
    """One tools/call's total deadline (`call_timeout_s` from the call's arrival), whatever its
    steps' own waits: a server that keeps sending a byte now and then restarts every socket wait,
    never this one. While `running`, a timer thread marks the deadline `passed` first and then
    runs, once, every stop registered with `on_pass` (a backend's way to cut its blocked waits; a
    stop registered later runs at once). A wait that a stop cut is no answer: a call without its
    result when the deadline passes answers `timeout`, whatever its interrupted reads returned. A
    result complete before that (`complete`) stands, whatever closing the session takes."""

    def __init__(self, at: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._at = at
        self._clock = clock
        self._lock = threading.Lock()
        self._marked = False
        self._complete = False
        self._stops: list[Callable[[], None]] = []

    @contextlib.contextmanager
    def running(self) -> Iterator[CallDeadline]:
        """Arm the timer and make this the running call's deadline (`current_call_deadline`) in
        this thread; disarm both when the block ends."""
        timer = threading.Timer(max(0.0, self._at - self._clock()), self._pass)
        timer.daemon = True
        token = _CALL_DEADLINE.set(self)
        timer.start()
        try:
            yield self
        finally:
            timer.cancel()
            _CALL_DEADLINE.reset(token)

    def _pass(self) -> None:
        with self._lock:
            self._marked = True
            stops, self._stops = self._stops, []
        for stop in stops:
            with contextlib.suppress(Exception):
                stop()

    def on_pass(self, stop: Callable[[], None]) -> None:
        """Run `stop` (from the timer's thread) when the deadline passes; at once if it has."""
        with self._lock:
            if not self._marked:
                self._stops.append(stop)
                return
        with contextlib.suppress(Exception):
            stop()

    @property
    def passed(self) -> bool:
        return self._marked or self._clock() >= self._at

    def complete(self) -> None:
        """The call has its result; ignored once the deadline passed."""
        self._complete = self._complete or not self.passed

    @property
    def missed(self) -> bool:
        """The deadline passed before the call had its result."""
        return self.passed and not self._complete

    def refuse_if_passed(self) -> None:
        """Raise `TimeoutError` once the deadline passed: asked before each wait of a session."""
        if self.passed:
            raise TimeoutError("the call's deadline passed")

    def remaining(self) -> float:
        return self._at - self._clock()


_CALL_DEADLINE: contextvars.ContextVar[CallDeadline | None] = contextvars.ContextVar(
    "mcp_call_deadline", default=None
)


def current_call_deadline() -> CallDeadline | None:
    """The deadline of the tools/call running in this thread, if any (probes run with none)."""
    return _CALL_DEADLINE.get()


def screen_zos_text(text: str, *, cut: bool = False) -> str:
    """Screen raw z/OS text before returning it (ADR-0012 D6): normalize line ends, drop
    control and format characters but newline and tab, and redact PEM keys, RACF/TSO/JCL
    password operands, secret key-values, Bearer/Basic values and the logon secrets written
    without a keyword, TSO LOGON's among them (`logon_screen`). `cut`: the text ends before its
    file does."""
    return _redact_zos_text(_normalize_zos_text(text), cut=cut)


# One hidden character of a text that is read for its statements. No text that is shown has it: every screen makes the mark of a run of them.
_HIDDEN = chr(0xE000)
_HIDDEN_RE = re.compile(rf"{_HIDDEN}(?:[{_HIDDEN}'(), ]*{_HIDDEN})?")


def marked(text: str) -> str:
    return _HIDDEN_RE.sub(logon_screen.REDACTED, text)


def blanked_zos_text(text: str, *, cut: bool = False) -> str:
    """For a reader of statements: the same rules hide their values here too, but each character in its place, and the apostrophes,
    brackets, commas and blanks among them stay. Of a value over statements of JCL, each of these is screened by itself. So the
    statements are those of the text as it stands."""
    lines = _normalize_zos_text(text)
    shown = _redact_zos_text(lines, cut=cut, statements=True)
    if shown.count("\n") != lines.count("\n"):
        return shown
    return "\n".join(map(_blanked, lines.split("\n"), shown.split("\n"), strict=True))


def _blanked(line: str, shown: str) -> str:
    """A part between two marks is kept only where it can stand at one place alone."""
    if line == shown:
        return line
    first, *parts, last = shown.split(logon_screen.REDACTED) if logon_screen.REDACTED in shown else ("", "")
    if not (line.startswith(first) and line.endswith(last) and len(first) + len(last) <= len(line)):
        first, parts, last = "", [], ""
    low, high = len(first), len(line) - len(last)
    kept = set(range(low)) | set(range(high, len(line)))
    left, right = list[int](), list[int]()
    for part in parts:
        left.append(line.find(part, low, high))
        low = max(low, left[-1] + len(part))
    for part in reversed(parts):
        right.append(line.rfind(part, len(first), high))
        high = max(right[-1], len(first))
    for part, one, other in zip(parts, left, reversed(right), strict=True):
        if one == other >= 0:
            kept.update(range(one, one + len(part)))
    return "".join(char if at in kept or char in "'(), \t" else _HIDDEN for at, char in enumerate(line))


def _normalize_zos_text(text: str) -> str:
    """Line ends to `\\n`; C0/C1 control and format/bidi characters dropped."""
    normalized = (
        text.replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\u2028", "\n")
        .replace("\u2029", "\n")
    )
    return "".join(
        ch
        for ch in normalized
        if ch in ("\n", "\t") or unicodedata.category(ch) not in ("Cc", "Cf")
    )


def _redact_zos_text(cleaned: str, *, leading: bool = False, cut: bool = False, statements: bool = False) -> str:
    """The `screen_zos_text` redactions over already-normalized text; `leading` and `cut` say
    that the file goes on before the text's start or after its end, `statements` that no statement of JCL is part of a value."""
    cleaned = marked(cleaned) if _HIDDEN in cleaned else cleaned
    for rule in PRIVATE_KEY_RULES:
        cleaned = hide_values(rule, cleaned, statements=True) if statements else rule.sub(logon_screen.REDACTED, cleaned)
    cleaned = redact_operands(cleaned, leading=leading, cut=cut, statements=statements)
    assembler = is_assembler(cleaned)
    for rule in (_KV_SECRET_RE, _SPACE_PASSWORD_RE, _AUTH_SCHEME_RE):
        cleaned = hide_values(rule, cleaned, functools.partial(_no_secret, assembler=assembler), statements=statements)
    cleaned = redact_logons(cleaned, leading=leading, cut=cut, statements=statements)
    cleaned = hide_values(_QUOTED_KEY_RE, cleaned, logon_screen.opens_a_block, statements=statements)
    # Each rule above sees the whole text. Those of names come last, so that they take no word away that another rule needs, and they
    # give back what they take of a statement of JCL: they can only hide more.
    return redact_keys(redact_fields(cleaned, cut=cut), cut=cut)


def frame_untrusted_observation(
    text: str, *, tool: str, target: str, window: str | None = None
) -> str:
    """Wrap screened z/OS text in untrusted observation delimiters, neutralizing embedded
    markers by the agent's one rule (`prompt_frames`). `window` (bridge-authored) repeats the
    window facts in the header, since the body's gap marker could be forged by data."""
    safe_body = neutralize_observation_lines(text)
    facts = f" {window}" if window else ""
    header = f"{OBS_BEGIN_PREFIX} (tool={tool} target={target}{facts}) ---"
    if safe_body and not safe_body.endswith("\n"):
        return f"{header}\n{safe_body}\n{OBS_END_MARKER}"
    return f"{header}\n{safe_body}{OBS_END_MARKER}"


def _spool_budget(max_bytes: int, stated: int = 0) -> tuple[int, int, int]:
    """(body B, head H, tail T) UTF-8 byte budgets; B leaves FRAME_RESERVE_BYTES of max_bytes
    for the frame (half the cap when the cap is under twice the reserve) and what `stated` takes."""
    body = max_bytes - min(FRAME_RESERVE_BYTES, max_bytes // 2) - stated
    head = body // SPOOL_HEAD_DIVISOR
    return body, head, body - head


# The text a key marker split by a receive chunk can have before the cut.
PEM_CARRY_CHARS = 1024


@functools.cache
def _control_table() -> dict[int, None]:
    """Translate table dropping what `_normalize_zos_text` drops (built once, ~70 ms)."""
    table: dict[int, None] = {
        cp: None for cp in range(sys.maxunicode + 1) if unicodedata.category(chr(cp)) in ("Cc", "Cf")
    }
    del table[ord("\n")], table[ord("\t")]
    return table


def _marker_text(text: str) -> str:
    """`_normalize_zos_text` for key markers only, at C speed (a split CR LF may give two)."""
    return text.replace("\r", "\n").translate(_control_table())


class _OpenKey:
    """Whether a private key is open after the spool bytes fed so far (last PEM marker seen is
    a BEGIN); chunk-split markers are found via a carry of up to PEM_CARRY_CHARS."""

    def __init__(self, encoding: str) -> None:
        self._decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        self._carry = ""
        self.open = False

    def feed(self, raw: bytes) -> None:
        self.feed_text(self._decoder.decode(raw))

    def feed_text(self, text: str) -> None:
        """Feed text already decoded by `decode_rest` or `feed`."""
        text = self._carry + _marker_text(text)
        consumed = 0
        for match in _PEM_MARKER_RE.finditer(text):
            self.open = match.group(1) == "BEGIN"
            consumed = match.end()
        self._carry = text[max(consumed, text.rfind("\n") + 1, len(text) - PEM_CARRY_CHARS) :]

    def decode_rest(self, raw: bytes) -> str:
        """Decode the bytes after those fed, the decoder state carried over
        (a character split by the last fed chunk is whole)."""
        return self._decoder.decode(raw, final=True)


@dataclass
class _SpoolCapture:
    """Spool receive state: the first `head_cap` bytes, a ring of at least `tail_keep` bytes,
    a byte count; `keys` is fed every byte not in the ring (is the tail inside a key?)."""

    head_cap: int
    tail_keep: int
    ceiling: int
    head_only: bool = False
    head: bytearray = field(default_factory=bytearray)
    tail: deque[bytes] = field(default_factory=deque)
    tail_len: int = 0
    total: int = 0
    evicted: bool = False
    complete: bool = False
    keys: _OpenKey | None = None

    def accept(self, chunk: bytes) -> bool:
        if self.total + len(chunk) > self.ceiling:
            return False
        self.total += len(chunk)
        room = self.head_cap - len(self.head)
        if room > 0:
            self.head.extend(chunk[:room])
            if self.keys is not None:
                self.keys.feed(chunk[:room])
            chunk = chunk[room:]
        if self.head_only:
            return len(self.head) < self.head_cap
        if chunk:
            self.tail.append(chunk)
            self.tail_len += len(chunk)
            while self.tail_len - len(self.tail[0]) >= self.tail_keep:
                evicted = self.tail.popleft()
                self.tail_len -= len(evicted)
                self.evicted = True
                if self.keys is not None:
                    self.keys.feed(evicted)
        return True


_LINE_RE = re.compile(r"[^\n]*\n|[^\n]+")


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _neutralized_part(screened: str) -> str:
    """A screened window part with window-marker and observation-delimiter lookalikes
    neutralized, before it is measured or trimmed: a rewrite can lengthen a line, so the
    part is sized as the frame will carry it."""
    return neutralize_observation_lines(
        _WINDOW_MARKER_RE.sub("[neutralized-window-marker]", screened)
    )


def _screen_part(raw: bytes, encoding: str, *, final: bool) -> str:
    """Decode one window part once (an incomplete trailing character is held
    back unless `final`), screen it, and neutralize lookalikes (`_neutralized_part`)."""
    text = codecs.getincrementaldecoder(encoding)(errors="replace").decode(raw, final=final)
    return _neutralized_part(screen_zos_text(text, cut=not final))


def _keep_first_lines(text: str, budget: int) -> str:
    """Whole lines from the start within budget UTF-8 bytes (a first line
    longer than the budget is cut at a character boundary)."""
    if _utf8_len(text) <= budget:
        return text
    kept: list[str] = []
    used = 0
    for line in _LINE_RE.findall(text):
        size = _utf8_len(line)
        if used + size > budget:
            break
        kept.append(line)
        used += size
    if not kept:
        return text.encode("utf-8")[:budget].decode("utf-8", errors="ignore")
    return "".join(kept)


def _keep_last_lines(text: str, budget: int) -> str:
    """Whole lines from the end within budget UTF-8 bytes (a last line longer
    than the budget keeps its end, cut at a character boundary)."""
    if _utf8_len(text) <= budget:
        return text
    kept: list[str] = []
    used = 0
    for line in reversed(_LINE_RE.findall(text)):
        size = _utf8_len(line)
        if used + size > budget:
            break
        kept.append(line)
        used += size
    if not kept:
        if budget <= 0:
            return ""
        return text.encode("utf-8")[-budget:].decode("utf-8", errors="ignore")
    return "".join(reversed(kept))


def _tail_start(text: str) -> int:
    """The first line start after the ring's first line end that no redaction match can span
    (`len(text)` if none), so screening from there pairs keys and values as whole-file does."""
    cut = _CUT_START_RE.match(text)
    reach, pos = cut.end() if cut else 0, 0
    hidden = dict.fromkeys(_OVER_LINES, 0)
    while start := text.find("\n", reach) + 1:
        while key := _KEY_RE.search(text, pos, start):
            pos = key.start() + 1
            for rule, done in hidden.items():
                if done < pos:
                    hidden[rule] = hidden_to(rule, text, key.start())
            opened = _KEY_RE.match(text, key.start())
            reach = max(reach, opened.end() if opened else 0, *hidden.values())
        if reach < start:
            return start
    return len(text)


def _screen_tail(raw: bytes, encoding: str, keys: _OpenKey | None = None, *, wanted: int | None = None) -> str:
    """Decode and screen an evicted tail ring from `_tail_start`; with `keys`, a private key
    open at the tail start is redacted to its END line (or the tail end) as whole-file is. Of
    the lines ahead of the last `wanted` bytes, which the screen alone reads, none is given."""
    if keys is None:
        decoded = codecs.getincrementaldecoder(encoding)(errors="replace").decode(raw, final=True)
    else:
        decoded = keys.decode_rest(raw)
    text = _normalize_zos_text(decoded)
    start = _tail_start(text)
    rest = text[start:]
    lead = ""
    if keys is not None:
        keys.feed_text(text[:start])
        if keys.open:
            end = _PEM_END_RE.search(rest)
            lead, rest = "[REDACTED]", rest[end.end() :] if end else ""
    screened = _neutralized_part(lead + _redact_zos_text(rest, leading=True))
    if wanted is None:
        return screened
    return "".join(_LINE_RE.findall(screened)[-1 - text.encode("utf-8")[-wanted:-1].count(b"\n") :])


def steps_told(ends: StepEnds, config: FTPConfig, *, running: bool, files: int = 1) -> list[str]:
    """What a read of a job's log says first, in at most half of its room even where that is very small."""
    room = _spool_budget(config.max_bytes)[0]
    said = ends.lines(min(ROOM_BYTES, room // 4), running=running, files=files)
    return _keep_first_lines("\n".join(said), room // 2).splitlines()


def _join_window(head: str, marker: str, tail: str) -> str:
    if head and not head.endswith("\n"):
        head += "\n"
    return f"{head}{marker}\n{tail}"


def _spool_window(
    capture: _SpoolCapture, encoding: str, max_bytes: int, stated: int = 0
) -> tuple[str, dict[str, Any], str | None]:
    """Assemble a spool read into (body, structured fields, header facts); with a gap, head
    and tail are screened apart so no redaction crosses the cut; every part is neutralized
    before it is measured, then trimmed to H and T."""
    body_budget, head_budget, tail_budget = _spool_budget(max_bytes, stated)
    head_raw = bytes(capture.head)
    tail_raw = b"".join(capture.tail)
    if capture.complete and not capture.evicted:
        whole = _screen_part(head_raw + tail_raw, encoding, final=True)
        if _utf8_len(whole) <= body_budget:
            fields = {
                "truncated": False,
                "window": "full",
                "total_bytes": capture.total,
                "omitted_bytes": 0,
                "stream_complete": True,
            }
            read_rows.give(lambda: {"lines": read_rows.lines_of(whole), "gap": None, "whole": True})
            return whole, fields, None
        # H + T = B is under the text's size, so the two parts never overlap.
        return _head_tail_window(
            _keep_first_lines(whole, head_budget),
            _keep_last_lines(whole, tail_budget),
            capture.total,
        )
    cut = head_raw.rfind(b"\n")
    if cut >= 0:
        head_raw = head_raw[: cut + 1]
    head = _keep_first_lines(_screen_part(head_raw, encoding, final=False), head_budget)
    if not capture.complete:
        read_rows.give(lambda: {"lines": read_rows.lines_of(head), "gap": len(read_rows.lines_of(head)), "whole": False})
        body = _join_window(head, SPOOL_STOP_MARKER.format(n=capture.total), "")
        fields = {
            "truncated": True,
            "window": "head_only",
            "total_bytes": None,
            "omitted_bytes": None,
            "stream_complete": False,
        }
        return body, fields, f"window=head-only read_bytes={capture.total}"
    tail = _keep_last_lines(_screen_tail(tail_raw, encoding, capture.keys, wanted=tail_budget), tail_budget)
    return _head_tail_window(head, tail, capture.total)


def _head_tail_window(head: str, tail: str, total: int) -> tuple[str, dict[str, Any], str]:
    omitted = max(0, total - _utf8_len(head) - _utf8_len(tail))
    first = read_rows.lines_of(head)
    read_rows.give(lambda: {"lines": [*first, *read_rows.lines_of(tail)], "gap": len(first), "whole": False})
    body = _join_window(head, SPOOL_GAP_MARKER.format(n=omitted), tail)
    fields = {
        "truncated": True,
        "window": "head_tail",
        "total_bytes": total,
        "omitted_bytes": omitted,
        "stream_complete": True,
    }
    return body, fields, f"window=head+tail omitted_bytes={omitted} total_bytes={total}"


def _tool_result(
    text: str,
    truncated: bool = False,
    *,
    frame_tool: str | None = None,
    frame_target: str | None = None,
) -> dict[str, Any]:
    # Job rows are checked fields, not the start of a file: a cut there hides no logon context.
    screened = screen_zos_text(text, cut=truncated and frame_tool != "job_status")
    if truncated:
        screened += TRUNCATION_SUFFIX
    if frame_tool is not None and frame_target is not None:
        screened = frame_untrusted_observation(screened, tool=frame_tool, target=frame_target)
    return {"content": [{"type": "text", "text": screened}], "isError": False}


class ToolError(dict[str, Any]):
    """An error result. Its attributes stay in the bridge, for `send_unlisted`: the code, whether the
    source refused the name (`ZosBackendError.name_refused`), which it counts, and whether JES listed no
    such job or the catalog showed no such data set."""

    def __init__(self, code: ErrorCode, message: str, *, name_refused: bool = False, no_job: bool = False,
                 not_cataloged: bool = False) -> None:
        super().__init__(content=[{"type": "text", "text": f"{code}: {message}"}], isError=True)
        self.code = code
        self.name_refused = name_refused
        self.no_job = no_job
        self.not_cataloged = not_cataloged


def in_words_of(config: FTPConfig, result: dict[str, Any]) -> dict[str, Any]:
    """The result as the connection in use words it: only the bridge's own error texts name one."""
    if config.backend != ZOSMF or not isinstance(result, ToolError):
        return result
    message = str(result["content"][0]["text"]).removeprefix(f"{result.code}: ")
    return ToolError(result.code, for_connection(config.backend, message), name_refused=result.name_refused)


def _tool_error(code: ErrorCode, message: str) -> dict[str, Any]:
    return ToolError(code, message)


def _failure(exc: Exception) -> dict[str, Any]:
    """The error result of a call that failed at the source."""
    return ToolError(*_classify_error(exc), name_refused=isinstance(exc, ZosBackendError) and exc.name_refused,
                     no_job=isinstance(exc, JobNotListed), not_cataloged=isinstance(exc, NotCataloged))


def _classify_error(exc: Exception) -> tuple[ErrorCode, str]:
    """Stable codes and fixed messages; never exception text, upstream replies or credentials."""
    if isinstance(exc, _InvalidParamsError):
        return INVALID_PARAMS, "invalid target or parameters"
    if isinstance(exc, _DeniedError):
        return DENIED, "requested z/OS target is not permitted"
    if isinstance(exc, _LogonBreakerOpen):
        return LOGON_FAILED, "FTP logon paused by failure breaker"
    if isinstance(exc, LogonFailed):
        return LOGON_FAILED, "FTP logon failed"
    if isinstance(exc, TlsError):
        return TLS_ERROR, "FTPS server verification failed"
    if isinstance(exc, (Timeout, TimeoutError)):
        return TIMEOUT, "FTP operation timed out"
    if isinstance(exc, JobFiltersNotSet):
        return JES_UNAVAILABLE, JOB_FILTERS_MESSAGE
    if isinstance(exc, JesUnavailable):
        return JES_UNAVAILABLE, "JES FTP interface refused the command"
    if isinstance(exc, SourceNotFound):
        return NOT_FOUND, "no such dataset, member, path, job, or spool file"
    return UPSTREAM_ERROR, "FTP request failed"


def _resolve_config(backend: Any, config: FTPConfig | None) -> FTPConfig:
    if config is not None:
        return config
    attached = getattr(backend, "config", None)
    if isinstance(attached, FTPConfig):
        return attached
    raise TypeError("config is required when backend does not carry one")


def _check_dataset_policy(
    config: FTPConfig, dataset: str, member: str | None = None
) -> tuple[str, str | None]:
    """Admit an exact entry of the dataset allowlist, or one named member of a library on the
    library allowlist (exact name equality, never a prefix); a bare library is not a member."""
    dsn, mem = parse_dataset_target(dataset, member)
    canonical = canonical_dataset_name(dsn, mem)
    listed_member = mem is not None and dsn in config.library_allowlist
    if (
        canonical not in config.dataset_allowlist
        and not listed_member
        and DATASETS not in config.security_product_decides
    ):
        raise _DeniedError("dataset is not on the allowlist")
    return dsn, mem


def _matches_jes_prefixes(config: FTPConfig, job_name: str, owner: str) -> bool:
    if JOBS in config.security_product_decides:
        return True
    if not config.jes_jobname_prefixes and not config.jes_owner_prefixes:
        return False
    upper_name = job_name.upper()
    upper_owner = owner.upper()
    if config.jes_jobname_prefixes and not any(
        upper_name.startswith(p) for p in config.jes_jobname_prefixes
    ):
        return False
    return not (
        config.jes_owner_prefixes
        and not any(upper_owner.startswith(p) for p in config.jes_owner_prefixes)
    )


def _validate_jes_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or _has_disallowed_chars(value):
        raise _InvalidParamsError(f"{label} contains invalid characters")
    stripped = value.strip(" ")
    if not stripped or " " in stripped:
        raise _InvalidParamsError(f"{label} must be a single exact identifier")
    upper = stripped.upper()
    if not _JES_IDENT_RE.fullmatch(upper):
        raise _InvalidParamsError(f"{label} is not a valid exact JES identifier")
    return upper


def _validate_job_id(value: str) -> str:
    if not isinstance(value, str) or _has_disallowed_chars(value):
        raise _InvalidParamsError("job_id contains invalid characters")
    stripped = value.strip(" ")
    if not stripped or " " in stripped:
        raise _InvalidParamsError("job_id must be a single exact JOBnnnnn identifier")
    upper = stripped.upper()
    if batch_job_number(upper) is None:
        raise _InvalidParamsError("job_id must match JOBnnnnn")
    return listed_job_id(upper)


def _validate_spool_id(value: str) -> str:
    if not isinstance(value, str) or _has_disallowed_chars(value):
        raise _InvalidParamsError("spool_id contains invalid characters")
    stripped = value.strip(" ")
    if not _SPOOL_ID_RE.fullmatch(stripped) or int(stripped) < 1:
        raise _InvalidParamsError("spool_id must be a positive integer")
    return str(int(stripped))


def _check_job_status_policy(
    config: FTPConfig,
    job_name: str | None = None,
    owner: str | None = None,
    job_id: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    clean_id = _validate_job_id(job_id) if job_id is not None and job_id != "" else None
    clean_name = (
        _validate_jes_identifier(job_name, "job_name")
        if job_name is not None and job_name != ""
        else None
    )
    clean_owner = (
        _validate_jes_identifier(owner, "owner")
        if owner is not None and owner != ""
        else None
    )
    if clean_id is None and not clean_name:
        raise _InvalidParamsError("job_status requires an exact job_id or an exact job_name")
    if JOBS in config.security_product_decides:
        return clean_name, clean_owner, clean_id
    if not config.jes_jobname_prefixes and not config.jes_owner_prefixes:
        raise _DeniedError("JES prefix allowlist is not configured")
    if clean_name and config.jes_jobname_prefixes and not any(
        clean_name.startswith(p) for p in config.jes_jobname_prefixes
    ):
        raise _DeniedError("job_name is outside the allowed JES jobname prefixes")
    if clean_owner and config.jes_owner_prefixes and not any(
        clean_owner.startswith(p) for p in config.jes_owner_prefixes
    ):
        raise _DeniedError("owner is outside the allowed JES owner prefixes")
    return clean_name, clean_owner, clean_id


def ftp_waits(call_timeout_s: float | None) -> tuple[float, float]:
    """(one FTP wait, the reading of one spool file) for a call that may take this long: the shipped
    15 s and 8 s at the shipped call timeout and below it, and the same shares of a longer one."""
    share = max(1.0, (call_timeout_s or 0.0) / AGENT_CALL_TIMEOUT_DEFAULT_S)
    return FTP_TIMEOUT_DEFAULT_S * share, SPOOL_STREAM_DEFAULT_S * share


def _validate_spool_ddname(value: str, config: FTPConfig) -> str:
    """One of the DD names a spool read may name (ADR-0012 D2): any other name is denied before any
    command, as a forbidden DD found by id is."""
    if not isinstance(value, str) or _has_disallowed_chars(value):
        raise _InvalidParamsError("ddname contains invalid characters")
    upper = value.strip(" ").upper()
    if upper not in ALLOWED_JES_DDS and upper not in config.spool_dds:
        raise _DeniedError("ddname is not JESMSGLG or JESYSMSG")
    return upper


def _check_jes_spool_policy(
    config: FTPConfig, job_id: str, spool_id: str | None, ddname: str | None = None
) -> tuple[str, str | None, str | None]:
    """(job id, spool id, DD name) of a permitted spool read: the job id and exactly one of the
    spool id and the DD name, each in its own grammar; both or neither where a site lists DD names."""
    clean_id = _validate_job_id(job_id)
    if bool(spool_id) == bool(ddname) and not config.spool_dds:
        raise _InvalidParamsError("jes_spool_read takes exactly one of spool_id and ddname")
    clean_sid = _validate_spool_id(spool_id) if spool_id else None
    clean_dd = _validate_spool_ddname(ddname, config) if ddname else None
    if JOBS in config.security_product_decides:
        return clean_id, clean_sid, clean_dd
    if not config.jes_jobname_prefixes and not config.jes_owner_prefixes:
        raise _DeniedError("JES prefix allowlist is not configured")
    return clean_id, clean_sid, clean_dd


def validate_tool_policy(name: str, args: dict[str, Any], config: FTPConfig) -> dict[str, Any] | None:
    """Pre-connect policy check so denied/invalid calls never contact a backend."""
    try:
        if name == "dataset_read":
            dataset = args.get("dataset", "")
            member = args.get("member")
            _check_dataset_policy(config, dataset, member if member else None)
        elif name == "job_status":
            _check_job_status_policy(
                config,
                job_name=args.get("job_name") or None,
                owner=args.get("owner") or None,
                job_id=args.get("job_id") or None,
            )
        elif name == "jes_spool_read":
            _check_jes_spool_policy(
                config,
                args.get("job_id", ""),
                args.get("spool_id", ""),
                args.get("ddname") or None,
            )
            asked = args.get("find") is not None or args.get("from_line") is not None
            if asked and (not args.get("ddname") or zos_lines.lines_wanted(args.get("find"), args.get("from_line")) is None):
                raise _InvalidParamsError("no lines of a file are asked for")
        elif name == "member_list":
            _check_member_list_policy(config, args.get("library", ""), args.get("prefix"))
        elif name == "dataset_list":
            _check_dataset_list_policy(config, args.get("pattern"))
        elif name == zos_lines.TOOL:
            if zos_lines.lines_wanted(args.get("find"), args.get("from_line")) is None:
                raise _InvalidParamsError("no lines are asked for")
            _check_dataset_policy(config, args.get("dataset", ""))
        elif name == PROGRAM_TOOL:
            if program_request.asked(args, bool(config.decompiler_url)) is None:
                raise _InvalidParamsError("no text of a program is asked for")
            _check_dataset_policy(config, args["library"], args["member"])
        elif name == MAP_TOOL:
            if (wanted := program_request.map_asked(args)) is None:
                raise _InvalidParamsError("no call map is asked for")
            _check_dataset_policy(config, *((wanted.job,) if wanted.job else (wanted.library, wanted.member)))
            if any(parse_dataset_target(library) != (library, None) for library in wanted.libraries):
                raise _InvalidParamsError("libraries takes exact names")
        elif name == JAVA_TOOL:
            if java_request.asked(args) is None:
                raise _InvalidParamsError("no text of a Java class is asked for")
        elif (name == USS_READ and zos_files.file_wanted(args) is None) or (name == USS_LIST and zos_files.directory_wanted(args) is None):
            raise _InvalidParamsError("no z/OS UNIX path is asked for")
        if not all(zos_lines.can_occur(text, config.text_page) for text in args.get("find") or ()):
            return _tool_error(zos_lines.NOT_IN_CODE_PAGE, NOT_IN_CODE_PAGE_MESSAGE)
    except Exception as exc:  # noqa: BLE001
        code, message = _classify_error(exc)
        return _tool_error(code, message)
    return None


def asked_name(name: str, args: dict[str, Any], config: FTPConfig) -> AskedName | None:
    """What a call that passed the policy would ask the server for, when only the security product
    decides about it; None when a list of the bridge admitted it, and for a job's status, which
    lists jobs and opens nothing. No list is about paths of z/OS UNIX. A call map asks for many names, and
    sends each through the limits itself (mcp/program_map.py)."""
    if name in (JAVA_TOOL, *FILE_TOOLS):  # each path has its own permission, and a list and a read need different ones
        return AskedName(args["path"], f"{name} {args['path']}")
    if DATASETS in config.security_product_decides:
        if name in ("dataset_read", zos_lines.TOOL):
            dsn, member = parse_dataset_target(args["dataset"], args.get("member"))
            return AskedName(canonical_dataset_name(dsn, member), dsn)
        if name == PROGRAM_TOOL:
            dsn, member = parse_dataset_target(args["library"], args["member"])
            return AskedName(canonical_dataset_name(dsn, member), dsn)
        if name == "member_list":
            library, _ = parse_dataset_target(args["library"])
            return AskedName(f"{library}(*)", library)
        if name == "dataset_list":
            # One reply says "none" and "not permitted", so a list without an answer counts as a refused
            # name. The source is the first qualifier's lists, never a data set's own name.
            pattern = _check_dataset_list_policy(config, args["pattern"])
            return AskedName(pattern, f"{pattern.partition('.')[0]}.**")
    if JOBS in config.security_product_decides and name == "jes_spool_read":
        return AskedName(None, _validate_job_id(args["job_id"]))
    return None


def send_unlisted(
    config: FTPConfig, name: AskedName, caller: str, call: Callable[[], dict[str, Any]], *, further: bool = False
) -> dict[str, Any]:
    """`call` under the limits of refused_names.py. A refusal reads as `not_readable`, sent now or
    remembered; a new name past a limit is `names_held`, of a `further` look past its half `not_asked`, and
    nothing is sent. A job that JES does not
    list is counted like a refusal and reads as `not_on_spool`; a log that a listed job does not have
    stays `not_found` and is not counted. A name that the catalog does not show is counted like a refusal
    and reads as `not_cataloged`, where lists of names may be asked for."""
    verdict, charge = config.refused_names.ask(name, caller, further=further)
    if verdict == "repeated":
        return _tool_error(NOT_READABLE, NOT_READABLE_MESSAGE)
    if verdict == "not_cataloged":
        return _tool_error(NOT_CATALOGED, NOT_CATALOGED_MESSAGE)
    if verdict == "held":
        print("mcp bridge: a new name was not sent: too many refused names", file=sys.stderr, flush=True)
        return _tool_error(NAMES_HELD, NAMES_HELD_MESSAGE)
    if verdict == "kept":
        return _tool_error(NOT_ASKED, NOT_ASKED_MESSAGE)
    refused = read = not_cataloged = False
    try:
        result = call()
        read = not result["isError"]
        refused = isinstance(result, ToolError) and result.name_refused
        not_cataloged = isinstance(result, ToolError) and result.not_cataloged and "dataset_list" in config.enabled_tools
    finally:
        config.refused_names.settle(name, charge, refused=refused, read=read, not_cataloged=not_cataloged)
    if isinstance(result, ToolError) and result.code == NOT_FOUND and result.name_refused:
        if result.no_job:
            return _tool_error(NOT_ON_SPOOL, NOT_ON_SPOOL_MESSAGE)
        if not_cataloged:
            return _tool_error(NOT_CATALOGED, NOT_CATALOGED_MESSAGE)
        return _tool_error(NOT_READABLE, NOT_READABLE_MESSAGE)
    return result


def dataset_read(
    backend: ZosBackend,
    dataset: str,
    member: str | None = None,
    *,
    config: FTPConfig | None = None,
    directory: DirectoryBackend | None = None,
) -> dict[str, Any]:
    """Read an allowlisted sequential dataset or PDS member through ``ZosBackend``.
    ``SourceNotFound`` maps to ``not_found``; there is no PDS-without-member fallback
    (ADR-0012 D2).

    With ``dataset_attributes`` on, the data set's directory entry (``directory``, or
    ``backend.describe_dataset`` by default) is read first and returned closed-form in
    ``structuredContent``. The read fails closed: content is read only when the entry
    confirms the data set on disk; any other entry is ``not_online``, one of undefined
    record format ``not_text``, a library without a member ``is_library``, all before any
    content read. With no list of names of its
    own the bridge always looks first: any name can be asked for then, and a read of a
    migrated data set would recall it."""
    cfg = _resolve_config(backend, config)
    try:
        dsn, mem = _check_dataset_policy(cfg, dataset, member)
    except Exception as exc:  # noqa: BLE001
        code, message = _classify_error(exc)
        return _tool_error(code, message)

    canonical = canonical_dataset_name(dsn, mem)
    try:
        attributes, refused = entry_for_read(cfg, directory if directory is not None else backend, dsn, mem)
        if refused is not None:
            return refused
        read = backend.read_dataset(dsn, mem, max_bytes=cfg.max_bytes)
        raw = read.data
        truncated = read.truncated
        if len(raw) > cfg.max_bytes:
            raw = raw[: cfg.max_bytes]
            truncated = True
        text = raw.decode(cfg.encoding, errors="replace")
        result = _tool_result(text, truncated, frame_tool="dataset_read", frame_target=canonical)
        # Of a cut text the last line may be half of one, and the beginning of a name is another name.
        read_rows.give(lambda: {"lines": read_rows.lines_of(screen_zos_text(text, cut=truncated))[:-1 if truncated else None], "whole": not truncated})
        if attributes is not None and cfg.dataset_attributes:
            result["structuredContent"] = {"attributes": attributes}
        return result
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes below
        return _failure(exc)


def entry_for_read(
    config: FTPConfig, directory: DirectoryBackend, dsn: str, member: str | None
) -> tuple[dict[str, str | int] | None, dict[str, Any] | None]:
    """(the entry when the bridge looks at it, the refusal when its content may not be read): the one
    rule on recalls, undefined records and libraries named without a member, for every operation that
    reads a data set's content."""
    if not (config.dataset_attributes or DATASETS in config.security_product_decides):
        return None, None
    attributes = _attributes_for_read(directory, dsn)
    if attributes["location"] != "online":
        return attributes, _tool_error(NOT_ONLINE, NOT_ONLINE_MESSAGE)
    if attributes["recfm"] in UNDEFINED_RECFM:
        return attributes, _tool_error(NOT_TEXT, NOT_TEXT_MESSAGE)
    if member is None and attributes["dsorg"] in LIBRARY_DSORGS:
        return attributes, _tool_error(IS_LIBRARY, IS_LIBRARY_MESSAGE)
    return attributes, None


def closed_attributes(entry: DatasetAttributes) -> dict[str, str | int]:
    """A directory entry in closed form: record format and organisation from their documented
    sets, record length and block size as integers in range, the location; else "unknown"."""

    def size(value: int | None) -> str | int:
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= RECORD_SIZE_MAX:
            return value
        return UNKNOWN

    location = entry.location if entry.location in ("online", "not_online") else UNKNOWN
    return {
        "recfm": entry.recfm if entry.recfm in RECFM_VALUES else UNKNOWN,
        "lrecl": size(entry.lrecl),
        "blksize": size(entry.blksize),
        "dsorg": entry.dsorg if entry.dsorg in DSORG_VALUES else UNKNOWN,
        "location": location,
    }


def _attributes_for_read(directory: DirectoryBackend, dsn: str) -> dict[str, str | int]:
    """The entry for a read, closed-form. A failed lookup propagates and is classified like
    any failed backend call."""
    return closed_attributes(directory.describe_dataset(dsn))


def _validate_member_prefix(prefix: object) -> str | None:
    """None, or 1 to 8 characters of the member alphabet (first A-Z # $ @), upper-cased."""
    if prefix is None or prefix == "":
        return None
    if not isinstance(prefix, str) or _has_disallowed_chars(prefix):
        raise _InvalidParamsError("prefix contains invalid characters")
    upper = prefix.strip(" ").upper()
    if not _MEMBER_RE.fullmatch(upper):
        raise _InvalidParamsError("prefix must be 1 to 8 member-name characters")
    return upper


def _check_member_list_policy(
    config: FTPConfig, library: object, prefix: object
) -> tuple[str, str | None]:
    """An exact library name with no member, equal to an entry of the library list, and an
    optional member prefix. Shapes are checked first, so a malformed request is
    `invalid_params` whatever its library; a library off the list is `denied`."""
    if not isinstance(library, str) or "(" in library or ")" in library:
        raise _InvalidParamsError("library must be one exact library name without a member")
    dsn, _ = parse_dataset_target(library)
    clean_prefix = _validate_member_prefix(prefix)
    if dsn not in config.library_allowlist and DATASETS not in config.security_product_decides:
        raise _DeniedError("library is not on the library list")
    return dsn, clean_prefix


def screen_member_rows(
    listing: MemberListing, prefix: str | None
) -> tuple[list[MemberRow], int, int]:
    """(rows kept, rows left out, rows outside the prefix): a row is kept when its name is
    in the member grammar, its date and line count are in their forms, it starts with
    `prefix` and its name was not seen before. The prefix filter does not trust the server's
    own pattern handling."""
    kept: list[MemberRow] = []
    seen: set[str] = set()
    left_out = listing.left_out
    outside = 0
    for row in listing.rows:
        lines_ok = row.lines is None or (
            isinstance(row.lines, int) and not isinstance(row.lines, bool) and row.lines >= 0
        )
        changed_ok = row.changed is None or (
            isinstance(row.changed, str) and _CHANGED_RE.fullmatch(row.changed) is not None
        )
        named = isinstance(row.name, str) and _MEMBER_RE.fullmatch(row.name) is not None
        if not (named and changed_ok and lines_ok) or row.name in seen:
            left_out += 1
            continue
        if prefix and not row.name.startswith(prefix):
            outside += 1
            continue
        seen.add(row.name)
        kept.append(row)
    return kept, left_out, outside


def _member_line(row: MemberRow) -> str:
    if row.changed is None:
        return f"{row.name:<8}  no statistics"
    lines = "" if row.lines is None else f"  lines {row.lines}"
    return f"{row.name:<8}  changed {row.changed}{lines}"


def _rows_within(
    head: list[str], rows: list[str], tail: Callable[[int], list[str]], max_bytes: int
) -> tuple[str, int]:
    """(body, rows shown): `head`, as many whole rows as fit, and `tail` for that many, so that the
    framed result fits `max_bytes`."""

    def size(lines: list[str]) -> int:
        return sum(_utf8_len(line) + 1 for line in lines)

    budget = max_bytes - min(FRAME_RESERVE_BYTES, max_bytes // 2)
    used = size(head)
    shown = 0
    for count in range(len(rows) + 1):
        if count:
            used += _utf8_len(rows[count - 1]) + 1
        if used + size(tail(count)) <= budget:
            shown = count
        elif used > budget:
            break
    return _keep_first_lines("\n".join([*head, *rows[:shown], *tail(shown)]), budget), shown


def _render_member_list(
    listing: MemberListing, library: str, prefix: str | None, max_bytes: int
) -> dict[str, Any]:
    """The listing as bridge-written lines from typed fields only, newest changed first and
    members without statistics after them by name, cut at a row end so the framed result
    fits `max_bytes`; fixed lines state what is not shown. `structuredContent` holds counts
    only: every name stays inside the untrusted frame."""
    kept, left_out, _ = screen_member_rows(listing, prefix)
    dated = sorted((row for row in kept if row.changed is not None), key=lambda row: row.name)
    dated.sort(key=lambda row: row.changed or "", reverse=True)
    undated = sorted((row for row in kept if row.changed is None), key=lambda row: row.name)
    ordered = [*dated, *undated]
    if not ordered:
        head = [LISTING_NONE_SHOWN_LINE if left_out or listing.stopped else LISTING_EMPTY_LINE]
    elif dated:
        head = [LISTING_ORDER_LINE]
    else:
        head = [LISTING_NO_DATES_LINE]
    rows = [_member_line(row) for row in ordered]

    def tail(shown: int) -> list[str]:
        lines: list[str] = []
        if listing.stopped:
            lines.append(LISTING_LINE_CAP_LINE.format(n=listing.lines_read))
        if shown < len(rows):
            lines.append(LISTING_NOT_SHOWN_LINE.format(n=len(rows) - shown))
        if left_out:
            lines.append(LISTING_LEFT_OUT_LINE.format(n=left_out))
        return lines

    body, shown = _rows_within(head, rows, tail, max_bytes)
    target = f"{library}({prefix or ''}*)"
    truncation: CutWord | None = "line_cap" if listing.stopped else ("byte_cap" if shown < len(rows) else None)
    read_rows.give(lambda: {"rows": [{"name": row.name, "changed": row.changed or "", "lines": row.lines} for row in ordered[:shown]],
                            "whole": truncation is None and not left_out})
    return {
        "content": [
            {
                "type": "text",
                "text": frame_untrusted_observation(body, tool="member_list", target=target),
            }
        ],
        "structuredContent": {
            "form": listing.form,
            "members": len(rows),
            "shown": shown,
            "with_changed": len(dated),
            "without_statistics": len(undated),
            "left_out": left_out,
            "truncated": truncation is not None,
            "truncation": truncation,
        },
        "isError": False,
    }


def member_list(
    directory: DirectoryBackend, config: FTPConfig, library: str, prefix: str | None = None
) -> dict[str, Any]:
    """List the members of one library on the library list (proposed amendment of ADR-0012 D2
    and ADR-0003 decision 2): policy first, with no backend call on a refusal; then the
    library's own directory entry, so a library not proven on disk is `not_online` and its
    directory is never read (no recall); then one listing."""
    try:
        clean_library, clean_prefix = _check_member_list_policy(config, library, prefix)
        entry = closed_attributes(directory.describe_dataset(clean_library))
        if entry["location"] != "online":
            return _tool_error(NOT_ONLINE, NOT_ONLINE_MESSAGE)
        listing = directory.list_members(clean_library, clean_prefix)
        return _render_member_list(listing, clean_library, clean_prefix, config.max_bytes)
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes below
        return _failure(exc)


def _permitted_dataset(config: FTPConfig, name: str) -> bool:
    """Whether some read of data set `name` is one the bridge permits: every name where the security
    product decides, else a library on its list or the data set of an exact entry."""
    return DATASETS in config.security_product_decides or name in config.library_allowlist or any(
        entry.partition("(")[0] == name for entry in config.dataset_allowlist
    )


def _check_dataset_list_policy(config: FTPConfig, pattern: object) -> str:
    """The canonical pattern. With lists, one that fits no name on them is `denied` before any call."""
    clean = dataset_pattern(pattern) if isinstance(pattern, str) else None
    if clean is None:
        raise _InvalidParamsError("pattern must start with one whole qualifier")
    listed = (*config.library_allowlist, *(entry.partition("(")[0] for entry in config.dataset_allowlist))
    if DATASETS not in config.security_product_decides and not any(
        matches_dataset_pattern(clean, name) for name in listed
    ):
        raise _DeniedError("the pattern fits no name on the lists")
    return clean


def _dataset_facts(row: DatasetRow) -> dict[str, Any]:
    """The name and whether a read can find it on disk: the closed words of `closed_attributes`."""
    entry = closed_attributes(row.entry)
    return {"name": row.name, "kind": {"PO": "library", "PO-E": "library", "PS": "sequential"}.get(str(entry["dsorg"]), ""),
            "on_disk": {"online": True, "not_online": False}.get(str(entry["location"]))}


def _dataset_line(facts: dict[str, Any]) -> str:
    kind = f"{facts['kind']}, " if facts["kind"] else ""
    place = "not confirmed on disk" if facts["on_disk"] is None else "on disk" if facts["on_disk"] else "not on disk"
    return f"{facts['name']}  {kind}{place}"


def _render_dataset_list(listing: DatasetListing, config: FTPConfig, pattern: str) -> dict[str, Any]:
    """The names that fit the pattern and may be shown, by name; fixed lines count the rest. The
    filter does not trust the server's own pattern handling."""
    fitting = {row.name: row for row in reversed(listing.rows) if matches_dataset_pattern(pattern, row.name)}
    # A name listed twice (a data set on two volumes) is one name and no line that could not be read.
    left_out = listing.left_out + sum(row.name not in fitting for row in listing.rows)
    permitted = [row for name, row in sorted(fitting.items()) if _permitted_dataset(config, name)]
    hidden = len(fitting) - len(permitted)
    facts = [_dataset_facts(row) for row in permitted]
    rows = [_dataset_line(one) for one in facts]
    stop_line: dict[StopWord, str] = {"line_cap": DATASETS_LINE_CAP_LINE, "time_cap": DATASETS_TIME_CAP_LINE}

    def tail(shown: int) -> list[str]:
        return [
            *([stop_line[listing.stopped].format(n=listing.lines_read)] if listing.stopped else []),
            *([DATASETS_NOT_SHOWN_LINE.format(n=len(rows) - shown)] if shown < len(rows) else []),
            *([DATASETS_NOT_PERMITTED_LINE.format(n=hidden)] if hidden else []),
            *([DATASETS_LEFT_OUT_LINE.format(n=left_out)] if left_out else []),
        ]

    head = [DATASETS_ORDER_LINE if rows else DATASETS_NONE_LINE]
    body, shown = _rows_within(head, rows, tail, config.max_bytes)
    truncation: CutWord | None = listing.stopped or ("byte_cap" if shown < len(rows) else None)
    read_rows.give(lambda: {"rows": facts[:shown], "whole": not (truncation or hidden or left_out)})
    return {
        "content": [
            {"type": "text", "text": frame_untrusted_observation(body, tool="dataset_list", target=pattern)}
        ],
        "structuredContent": {
            "names": len(rows),
            "shown": shown,
            "not_permitted": hidden,
            "left_out": left_out,
            "truncated": truncation is not None,
            "truncation": truncation,
        },
        "isError": False,
    }


def dataset_list(directory: DirectoryBackend, config: FTPConfig, pattern: str) -> dict[str, Any]:
    """The cataloged data set names of one pattern whose first qualifier is written out (ADR-0012 D2
    as amended 2026-12-24): policy first, with no backend call on a refusal, then one list. No data
    set is described, opened or recalled for it."""
    try:
        clean = _check_dataset_list_policy(config, pattern)
        return _render_dataset_list(directory.list_datasets(clean), config, clean)
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes below
        return _failure(exc)


def job_status(
    backend: ZosBackend,
    job_name: str | None = None,
    owner: str | None = None,
    job_id: str | None = None,
    *,
    config: FTPConfig | None = None,
) -> dict[str, Any]:
    """Query one exact batch job matching the JES prefix allowlists through ``ZosBackend``;
    output streams in, capped at ``max_bytes``."""
    cfg = _resolve_config(backend, config)
    try:
        clean_name, clean_owner, clean_id = _check_job_status_policy(
            cfg, job_name=job_name, owner=owner, job_id=job_id
        )
    except Exception as exc:  # noqa: BLE001
        code, message = _classify_error(exc)
        return _tool_error(code, message)

    try:
        cap = cfg.max_bytes
        rendered: list[str] = []
        rows: list[dict[str, Any]] = []
        used = 0
        matched_any_target = False
        allowed_any = False
        truncated = False
        other_kinds = as_listed = not_permitted = 0

        def _accept(job: JobRecord) -> bool:
            nonlocal used, matched_any_target, allowed_any, truncated, other_kinds, as_listed, not_permitted
            name = job.name.upper()
            jid = job.job_id.upper()
            own = job.owner.upper()
            status = job.status.upper()
            if clean_id and not same_batch_job(jid, clean_id):
                return True
            if clean_name and name != clean_name:
                return True
            if clean_owner and own != clean_owner:
                return True
            if not job.batch:
                other_kinds += 1
                return True
            matched_any_target = True
            if not _matches_jes_prefixes(cfg, name, own):
                not_permitted += 1
                return True
            allowed_any = True
            piece = f"{name} {jid} {status}"
            if job.completion:
                label = CLASS_OR_COMPLETION_AS_LISTED if job.class_unclear else COMPLETION_AS_LISTED
                piece += f" {label if job.completion_as_listed else ''}{job.completion}"
                as_listed += job.completion_as_listed
            if rendered:
                piece = "\n" + piece
            encoded = piece.encode("utf-8")
            if used + len(encoded) > cap:
                rendered.append(encoded[: cap - used].decode("utf-8", errors="ignore"))
                truncated = True
                return False
            rendered.append(piece)
            rows.append({"job_name": name, "job_id": jid, "status": status, "completion": screen_zos_text(job.completion or "")})
            used += len(encoded)
            return True

        listing = backend.list_jobs(
            job_name=clean_name,
            owner=clean_owner,
            job_id=clean_id,
            on_job=_accept,
        )
        if matched_any_target and not allowed_any:
            return _tool_error(DENIED, "requested z/OS target is not permitted")
        # A row that fits was listed, so the job is there. Only that there is none, or no other, is open.
        if listing.filters_not_set and not matched_any_target:
            raise JobFiltersNotSet("the job filters were not confirmed")
        filters_not_set = () if clean_id else listing.filters_not_set
        target_label = clean_id or (f"{clean_name}/{clean_owner}" if clean_owner else clean_name)
        # Counts only. `truncated` tells the agent that this list proves no absence.
        left_out = {
            name: value
            for name, value in (
                ("other_kinds", other_kinds),
                ("not_permitted", not_permitted),
                ("unread_lines", listing.unread_lines),
                ("server_limit", listing.server_limit),
                ("filters_not_set", len(filters_not_set)),
            )
            if value
        }
        notes = [
            *([JOBS_FILTERS_LINE.format(names=", ".join(filters_not_set))] if filters_not_set else []),
            *([JOBS_SERVER_LIMIT_LINE] if listing.server_limit else []),
            *([JOBS_LEFT_OUT_LINE.format(n=listing.unread_lines)] if listing.unread_lines else []),
            *([JOBS_OTHER_KINDS_LINE.format(n=other_kinds)] if other_kinds else []),
            *([JOBS_NOT_PERMITTED_LINE.format(n=not_permitted)] if not_permitted else []),
        ]
        result = _tool_result(
            "\n".join([*notes, "".join(rendered) or " ".join([
                JOBS_NONE_LINE, *([JOBS_NO_NUMBER_LINE] if clean_id else [JOBS_NO_NAME_LINE] if _LIKE_A_NUMBER_RE.fullmatch(clean_name or "") else [])])]),
            truncated,
            frame_tool="job_status",
            frame_target=target_label,
        )
        facts = {
            **({"truncated": True, **left_out} if left_out or not rendered else {}),
            **({"completions_as_listed": as_listed} if as_listed else {}),
        }
        read_rows.give(lambda: {"rows": rows, "whole": not (truncated or left_out)})
        return {**result, "structuredContent": facts} if facts else result
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes below
        return _failure(exc)


def job_to_read(backend: ZosBackend, cfg: FTPConfig, jid: str) -> JobDetail:
    """The job with this id and its files, as z/OS lists them, when its name and owner may be read."""
    detail = backend.describe_job(jid)
    if not same_batch_job(detail.job.job_id.upper(), jid):
        raise SourceNotFound("another job was listed")
    if not _matches_jes_prefixes(cfg, detail.job.name, detail.job.owner):
        raise _DeniedError("the job's name or owner is on no list")
    return detail


def jes_spool_read(
    backend: ZosBackend,
    job_id: str,
    spool_id: str | None = None,
    *,
    ddname: str | None = None,
    config: FTPConfig | None = None,
    clock: Callable[[], float] | None = None,
    detail: JobDetail | None = None,
) -> dict[str, Any]:
    """Read one ``JESMSGLG``/``JESYSMSG`` spool file through ``ZosBackend``; checks jobname/owner
    prefixes and the DDNAME from ``backend.describe_job`` before any spool read. Named by its
    spool id or, instead, by its DD name (``JESMSGLG`` or ``JESYSMSG``), whose id is taken
    from the same table (the lowest id of that DD). Returns a
    start-and-end window (``_spool_window``) within ``max_bytes``, after what ``StepEnds`` says of
    the job's steps from every byte that came; ``structuredContent``
    carries ``truncated``, ``window`` and byte counts."""
    cfg = _resolve_config(backend, config)
    try:
        jid, sid, wanted_dd = _check_jes_spool_policy(cfg, job_id, spool_id, ddname)
    except Exception as exc:  # noqa: BLE001
        code, message = _classify_error(exc)
        return _tool_error(code, message)

    try:
        detail = detail or job_to_read(backend, cfg, jid)
        if not detail.spool_files and not detail.server_limit:
            # Cannot verify DDNAME (e.g. JESINTERFACELEVEL=1): fail closed, no spool read.
            return _tool_error(DENIED, "requested z/OS target is not permitted")
        spool_dds = {
            sf.spool_id: (sf.ddname.upper(), sf.byte_count) for sf in detail.spool_files
        }
        if wanted_dd is not None:
            # The spool id is the site's numbering, read from this job's own table: the lowest id
            # of that DD among the ids a spool id may name (1 and up); a job with none: not found.
            of_dd = [num for num, (dd, _) in spool_dds.items() if dd == wanted_dd and num >= 1]
            sid = str(min(of_dd)) if of_dd else None
        if sid is None or int(sid) not in spool_dds:
            if detail.server_limit:  # the file may be one that was not listed, or not readable
                raise UpstreamError("the job's files were not all listed")
            raise FileNotListed("the job has no such file")
        sid_num = int(sid)
        ddname, byte_count = spool_dds[sid_num]
        if ddname not in ALLOWED_JES_DDS:
            return _tool_error(DENIED, "requested z/OS target is not permitted")

        active_clock: Callable[[], float] = (
            clock or getattr(backend, "clock", None) or time.monotonic
        )
        _, head_budget, tail_budget = _spool_budget(cfg.max_bytes)
        capture = _SpoolCapture(
            head_cap=head_budget,
            tail_keep=tail_budget + TAIL_LOOKBEHIND_BYTES,
            ceiling=cfg.spool_stream_max_bytes,
            head_only=byte_count is not None and byte_count > cfg.spool_stream_max_bytes,
            keys=_OpenKey(cfg.encoding),
        )
        ends = StepEnds(detail.job.name, ddname, cfg.encoding)
        stream_res = backend.stream_spool(
            detail.job.job_id.upper(),  # the server's own spelling
            sid,
            ends.watching(capture.accept),
            deadline=active_clock() + cfg.spool_stream_max_s,
            timeout_s=cfg.timeout_s,
            clock=active_clock,
        )
        capture.complete = stream_res.complete
        ends.finish(whole=stream_res.complete)
        stated = steps_told(ends, cfg, running=detail.job.status.upper() == "ACTIVE",
                            files=sum(dd == ddname for dd, _ in spool_dds.values()))
        before = "".join(f"{line}\n" for line in stated)
        body, fields, window = _spool_window(capture, cfg.encoding, cfg.max_bytes, _utf8_len(before))
        if stated:
            fields["stated"] = len(stated)  # the lines before those of the file
        framed = frame_untrusted_observation(
            before + body, tool="jes_spool_read", target=f"{jid}.{sid}({ddname})", window=window
        )
        return {
            "content": [{"type": "text", "text": framed}],
            "structuredContent": fields,
            "isError": False,
        }
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes below
        return _failure(exc)


# Lazy compatibility exports for callers accessing FTP-specific helpers on `bridge`.
# Importing `rosetta.mcp.bridge` never loads `ftplib` or `rosetta.mcp.ftp_backend`.
_FTP_COMPAT_EXPORTS: frozenset[str] = frozenset({
    "FTPSession",
    "TEXT_FORMAT_SITES",
    "TransportProbeResult",
    "connect",
    "ftp_directory",
    "probe_transport",
})


def __getattr__(name: str) -> Any:
    if name in _FTP_COMPAT_EXPORTS:
        from rosetta.mcp import ftp_backend

        return getattr(ftp_backend, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AGENT_CALL_TIMEOUT_DEFAULT_S",
    "ALLOWED_JES_DDS",
    "CLOSED_TOOLS",
    "DEFAULT_ENABLED_TOOLS",
    "DEFAULT_ZOS_BACKEND",
    "DENIED",
    "DSORG_VALUES",
    "INVALID_PARAMS",
    "JES_UNAVAILABLE",
    "LISTING_EMPTY_LINE",
    "LISTING_LEFT_OUT_LINE",
    "LISTING_LINE_CAP_LINE",
    "LISTING_NONE_SHOWN_LINE",
    "LISTING_NOT_SHOWN_LINE",
    "LISTING_NO_DATES_LINE",
    "LISTING_ORDER_LINE",
    "LISTING_TOOLS",
    "LOGON_FAILED",
    "NOT_FOUND",
    "NOT_ONLINE",
    "NOT_ONLINE_MESSAGE",
    "NOT_TEXT",
    "NOT_TEXT_MESSAGE",
    "OBS_BEGIN_PREFIX",
    "OBS_END_MARKER",
    "PEM_CARRY_CHARS",
    "PILOT_APPROVED_TOOLS",
    "RECFM_VALUES",
    "RECORD_SIZE_MAX",
    "SPOOL_GAP_MARKER",
    "SPOOL_HEAD_DIVISOR",
    "SPOOL_STOP_MARKER",
    "SUPPORTED_ZOS_BACKENDS",
    "TAIL_LOOKBEHIND_BYTES",
    "TIMEOUT",
    "TLS_ERROR",
    "TRUNCATION_SUFFIX",
    "UNDEFINED_RECFM",
    "UNKNOWN",
    "UPSTREAM_ERROR",
    "ZOS_BACKEND_ENV",
    "FTPConfig",
    "JesUnavailable",
    "LogonBreaker",
    "LogonFailed",
    "SessionCall",
    "SessionCap",
    "SourceNotFound",
    "Timeout",
    "TlsError",
    "UpstreamError",
    "ZosBackend",
    "ZosBackendError",
    "canonical_dataset_name",
    "closed_attributes",
    "dataset_list",
    "dataset_read",
    "frame_untrusted_observation",
    "jes_spool_read",
    "job_status",
    "member_list",
    "parse_dataset_allowlist",
    "parse_dataset_target",
    "parse_enabled_tools",
    "parse_jes_prefixes",
    "parse_library_allowlist",
    "parse_zos_backend",
    "screen_member_rows",
    "screen_zos_text",
    "validate_tool_policy",
]
