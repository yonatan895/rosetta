"""The z/OS bridge's directory backend: list a library's members, describe one data set.

One small interface (ADR-0012 D2 and ADR-0003 decision 2 as proposed for the member listing)
with the FTP `LIST` as its first implementation. A backend returns typed fields and counts,
never text for the caller: library-list policy, name and prefix validation, the prefix filter,
sorting, caps, rendering, the untrusted frame and the stable error codes stay above it in
`bridge.py`, so another backend to the same system is one new class.

The FTP parser reads the listing shapes the z/OS Communications Server IP User's Guide shows
for the DIR subcommand: the data set listing, the member listing of a text library with
statistics, and the member listing of a load library. It finds a header by its column names
and splits the rows by those columns. A row that does not fit is counted, never guessed at; a
bare valid member name is a member without statistics. A malformed listing never raises.
Not on that page, read defensively and confirmed by the site probe: the data set header with
a Unit column, an entry shown as a volume word and the name only (a migrated data set), and
the MIGRAT and ARCIVE placeholder volumes."""

from __future__ import annotations

import contextlib
import ftplib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Literal, Protocol, Self

from rosetta.mcp.name_forms import FormRefused, NameForms, NameFormUse

ListingForm = Literal["statistics", "load", "names", "unrecognized", "empty"]
Location = Literal["online", "not_online", "unknown"]

# The bridge stops reading a member directory after this many lines (header included).
LISTING_MAX_LINES = 10_000
# A data set entry is one row; a longer answer is not the entry of one exact name.
DESCRIBE_MAX_LINES = 64
# The server's reply when no member matches the pattern. The guide shows no such reply: it is
# read only on the member listing, after the entry showed the library on disk, and only in
# this exact form; any other 550 stays "not found" (absent and not permitted look alike).
_NO_MEMBERS_REPLY = re.compile(r"550 no members found\.?", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class MemberRow:
    """One member as the source states it: `changed` is "YYYY/MM/DD HH:MM" or None (no
    statistics), `lines` the current line count where the source keeps one."""

    name: str
    changed: str | None = None
    lines: int | None = None


@dataclass(frozen=True, slots=True)
class MemberListing:
    form: ListingForm
    rows: tuple[MemberRow, ...]
    lines_read: int
    left_out: int  # lines that could not be read as a member row
    stopped: bool  # the line ceiling was reached and the rest was not read


@dataclass(frozen=True, slots=True)
class DatasetAttributes:
    """A data set's directory entry; None where the source gave nothing readable."""

    location: Location
    recfm: str | None = None
    lrecl: int | None = None
    blksize: int | None = None
    dsorg: str | None = None


UNKNOWN_ENTRY = DatasetAttributes(location="unknown")
EMPTY_LISTING = MemberListing(form="empty", rows=(), lines_read=0, left_out=0, stopped=False)


class SourceNotFound(Exception):
    """The source answered that the name does not exist or may not be read (one answer)."""


def name_refused(exc: BaseException) -> bool:
    """A permanent reply that may be about the name: a missing or refused name (550, here
    `SourceNotFound`) or any other 5xx outside the 53x family (logon, account and security
    states: 530, 532, 534, 535, ...). A server that cannot parse a name form answers with such a
    reply (a 501), as one that has no such name does. A transient reply, a timeout, a socket or
    TLS failure is never one."""
    if isinstance(exc, SourceNotFound):
        return True
    return isinstance(exc, ftplib.error_perm) and not str(exc).strip().startswith("53")


def name_missing(exc: BaseException) -> bool:
    """A refusal that today reads as `not_found` (550): the answer `auto` gives when every
    known form was refused and one of them was refused this way."""
    return isinstance(exc, SourceNotFound) or (
        isinstance(exc, ftplib.error_perm) and str(exc).strip().startswith("550")
    )


_ABSENT = object()


class NameCommand:
    """The one name-carrying command (a RETR or LIST) of a `NameForm.send` attempt. Leaving with
    a permanent refusal (`name_refused`) of that command itself, before its transfer opened,
    raises `FormRefused`, the only reply on which `auto` tries another form. Anything else
    leaves unchanged: a refusal of a command the session sent before it (TYPE, PASV, EPSV, SITE),
    a final reply after the transfer opened or data arrived, a 53x reply, a transient reply, a
    socket or TLS failure. To know which command was sent last, the session's own `sendcmd`,
    `transfercmd` and (ftplib) `putcmd` are watched while the block runs and restored after; a
    test double whose `retrlines` is the command itself counts its own failure as the command's."""

    _WATCHED = ("sendcmd", "putcmd", "transfercmd")

    def __init__(self, ftp: Any, command: str) -> None:
        self._ftp = ftp
        self._command = command
        self._last: str | None = None
        self._opened = False
        self._saved: dict[str, object] = {}

    def data(self) -> None:
        """Data of the transfer arrived: a later reply is no refusal of the name."""
        self._opened = True

    def __enter__(self) -> Self:
        instance = vars(self._ftp)
        for name in self._WATCHED:
            original = getattr(self._ftp, name, None)
            if original is not None:
                self._saved[name] = instance.get(name, _ABSENT)
                instance[name] = self._watch(name, original)
        return self

    def _watch(self, name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def watched(*args: Any, **kwargs: Any) -> Any:
            if args:
                self._last = str(args[0])
            result = original(*args, **kwargs)
            if name == "transfercmd":
                self._opened = True
            return result

        return watched

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        instance = vars(self._ftp)
        for name, before in self._saved.items():
            if before is _ABSENT:
                instance.pop(name, None)
            else:
                instance[name] = before
        if (exc is not None and not self._opened and self._last in (None, self._command)
                and name_refused(exc)):
            raise FormRefused(exc) from None


class DirectoryBackend(Protocol):
    """Read-only directory reads of the one z/OS system behind the bridge. Names arrive
    validated and canonical (upper case, no quotes); the prefix is None or 1 to 8 member
    characters. Raise `SourceNotFound` for a missing or unreadable name; any other exception
    is mapped to a stable code above."""

    def list_members(self, library: str, prefix: str | None) -> MemberListing: ...

    def describe_dataset(self, name: str) -> DatasetAttributes: ...


_MEMBER_TOKEN_RE = re.compile(r"[A-Z#$@][A-Z0-9#$@]{0,7}")
_DATE_RE = re.compile(r"\d{4}/\d{2}/\d{2}")
_TIME_RE = re.compile(r"\d{2}:\d{2}")
_VVMM_RE = re.compile(r"\d{2}\.\d{2}")
_DIGITS_RE = re.compile(r"\d{1,9}")
# A volume serial: 1 to 6 characters. MIGRAT and ARCIVE are the placeholder volumes the
# storage manager catalogs a migrated data set on, so they never mean "on disk".
_VOLSER_RE = re.compile(r"[A-Z0-9#$@]{1,6}")
_NOT_ON_DISK_VOLUMES = frozenset({"MIGRAT", "ARCIVE"})

_DATASET_HEADERS: tuple[tuple[str, ...], ...] = (
    ("VOLUME", "REFERRED", "EXT", "USED", "RECFM", "LRECL", "BLKSZ", "DSORG", "DSNAME"),
    ("VOLUME", "UNIT", "REFERRED", "EXT", "USED", "RECFM", "LRECL", "BLKSZ", "DSORG", "DSNAME"),
)
_STATISTICS_HEADER = ("NAME", "VV.MM", "CREATED", "CHANGED", "SIZE", "INIT", "MOD", "ID")
_LOAD_HEADER = (
    "NAME", "SIZE", "TTR", "ALIAS-OF", "AC", "---------", "ATTRIBUTES", "---------", "AMODE", "RMODE"
)


def _words(line: str) -> tuple[str, ...]:
    return tuple(word.upper() for word in line.split())


def _header_form(line: str) -> ListingForm | None:
    words = _words(line)
    if words == _STATISTICS_HEADER:
        return "statistics"
    if words == _LOAD_HEADER:
        return "load"
    return None


def _statistics_row(tokens: list[str]) -> MemberRow | None:
    """Name VV.MM Created Changed(date time) Size Init Mod Id: nine tokens, each in its form."""
    if len(tokens) != 9:
        return None
    name, vvmm, created, date, time, size, init, mod, _user = tokens
    if not (
        _MEMBER_TOKEN_RE.fullmatch(name)
        and _VVMM_RE.fullmatch(vvmm)
        and _DATE_RE.fullmatch(created)
        and _DATE_RE.fullmatch(date)
        and _TIME_RE.fullmatch(time)
        and all(_DIGITS_RE.fullmatch(value) for value in (size, init, mod))
    ):
        return None
    return MemberRow(name, f"{date} {time}", int(size))


def parse_member_listing(lines: Sequence[str], *, stopped: bool = False) -> MemberListing:
    """Rows of a member directory listing. The first line that is a documented member header
    sets the form, and non-blank lines before it are left out. Without one, only bare valid
    member names are read (form "names"). Blank lines are skipped and not counted."""
    form: ListingForm | None = None
    start = 0
    for index, line in enumerate(lines):
        found = _header_form(line)
        if found is not None:
            form, start = found, index + 1
            break
    rows: list[MemberRow] = []
    left_out = sum(1 for line in lines[: max(start - 1, 0)] if line.strip())
    for line in lines[start:]:
        tokens = line.split()
        if not tokens:
            continue
        row: MemberRow | None = None
        if len(tokens) == 1:
            if _MEMBER_TOKEN_RE.fullmatch(tokens[0]):
                row = MemberRow(tokens[0])
        elif form == "statistics":
            row = _statistics_row(tokens)
        elif form == "load" and _MEMBER_TOKEN_RE.fullmatch(tokens[0]):
            row = MemberRow(tokens[0])
        if row is None:
            left_out += 1
        else:
            rows.append(row)
    if form is None:
        form = "names" if rows else "unrecognized"
    return MemberListing(form, tuple(rows), len(lines), left_out, stopped)


def _int_field(value: str) -> int | None:
    return int(value) if _DIGITS_RE.fullmatch(value) else None


def _location(volume: str) -> Location:
    if _VOLSER_RE.fullmatch(volume) and volume not in _NOT_ON_DISK_VOLUMES:
        return "online"
    return "not_online"


def parse_dataset_entry(lines: Sequence[str], name: str) -> DatasetAttributes:
    """The entry of the exact data set `name`, judged over the whole reply. The data set is
    "online" only when the reply's non-blank lines are exactly two: a known data set header,
    then one row that fills every header column, names `name` (bare or quoted) and has a
    volume serial in the volume column. Any other reply is not a confirmation: within that
    same two-line shape, a row of a non-serial volume word and the name (as a migrated entry
    is shown) or a full row on a non-serial volume is "not_online"; everything else is
    "unknown". Nothing is skipped: a line before, between or after makes the reply "unknown".
    The lines are the data-connection text only; ftplib reads the FTP status replies (125,
    250) on the control connection, so they never reach this parser."""
    content = [line for line in lines if line.strip()]
    if len(content) != 2:
        return UNKNOWN_ENTRY
    header = _words(content[0])
    if header not in _DATASET_HEADERS:
        return UNKNOWN_ENTRY
    tokens = content[1].split()
    if len(tokens) < 2 or tokens[-1].strip("'").upper() != name:
        return UNKNOWN_ENTRY
    if len(tokens) == 2:
        return DatasetAttributes(location="not_online" if _location(tokens[0]) == "not_online" else "unknown")
    if len(tokens) != len(header):
        return UNKNOWN_ENTRY
    column = dict(zip(header, tokens, strict=True))
    return DatasetAttributes(
        location=_location(column["VOLUME"]),
        recfm=column["RECFM"],
        lrecl=_int_field(column["LRECL"]),
        blksize=_int_field(column["BLKSZ"]),
        dsorg=column["DSORG"],
    )


class _LineCeiling(Exception):
    pass


class _NoMembers(Exception):
    pass


class FtpDirectory:
    """The FTP implementation: one `LIST` in the default (MVS) file type per read, on an exact
    quoted name or on the library with the one pattern this class writes. No CWD, no SITE, no
    other verb. On the member listing the exact "no members found" reply is an empty listing;
    any other 550 is `SourceNotFound`; other replies propagate. Names are written through
    `forms` (a fixed form: one LIST; `auto`: see name_forms.py). The entry LIST learns a data
    set form only from a reply that names the exact data set; the member LIST learns a member
    form only from a listing it can read; "no members found" learns nothing and tries no other."""

    def __init__(self, ftp: Any, *, forms: NameForms, use: NameFormUse | None = None) -> None:
        self._ftp = ftp
        self._forms = forms
        self._use = use

    def list_members(self, library: str, prefix: str | None) -> MemberListing:
        pattern = f"{prefix}*" if prefix else "*"

        def send(name: str) -> MemberListing:
            command = f"LIST {name}"
            with NameCommand(self._ftp, command) as watch:
                lines, stopped = self._list(command, LISTING_MAX_LINES, stop=True, members=True, on_line=watch.data)
            return parse_member_listing(lines, stopped=stopped)

        try:
            return self._forms.member.send(
                library, pattern, send, missing=name_missing, use=self._use,
                proves=lambda listing: listing.form != "unrecognized",
            )
        except _NoMembers:
            return EMPTY_LISTING

    def describe_dataset(self, name: str) -> DatasetAttributes:
        def send(wire: str) -> DatasetAttributes:
            command = f"LIST {wire}"
            with NameCommand(self._ftp, command) as watch:
                lines, overflow = self._list(command, DESCRIBE_MAX_LINES, stop=False, on_line=watch.data)
            return UNKNOWN_ENTRY if overflow else parse_dataset_entry(lines, name)

        return self._forms.dataset.send(
            name, None, send, missing=name_missing, use=self._use,
            proves=lambda entry: entry.location != "unknown",
        )

    def _list(
        self, command: str, cap: int, *, stop: bool, members: bool = False,
        on_line: Callable[[], None] | None = None,
    ) -> tuple[list[str], bool]:
        """At most `cap` lines of one listing. With `stop` a longer listing is aborted (the
        session ends after it); without, the rest is received and dropped, so the session
        stays in step for a read that follows."""
        lines: list[str] = []
        overflow = False

        def collect(line: str) -> None:
            nonlocal overflow
            if on_line is not None:
                on_line()
            if len(lines) < cap:
                lines.append(line)
                return
            if stop:
                raise _LineCeiling
            overflow = True

        try:
            self._ftp.retrlines(command, collect)
        except _LineCeiling:
            with contextlib.suppress(Exception):  # best-effort abort only
                self._ftp.abort()
            return lines, True
        except ftplib.error_perm as exc:
            reply = str(exc).strip()
            if members and _NO_MEMBERS_REPLY.fullmatch(reply):
                raise _NoMembers from None
            if reply.startswith("550"):
                raise SourceNotFound("no such data set or member") from None
            raise
        return lines, overflow
