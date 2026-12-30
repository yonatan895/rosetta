"""The z/OS bridge's directory types and DIR listing parsers: list a library's members,
describe one data set.

Shared typed directory structures (``DatasetAttributes``, ``MemberListing``, ``MemberRow``,
``DirectoryBackend``, ``SourceNotFound``) live in ``rosetta.mcp.backend`` and are
re-exported here alongside the pure DIR listing parsers. The FTP ``FtpDirectory``
implementation lives in ``rosetta.mcp.ftp_backend``.

The parser reads the listing shapes the z/OS Communications Server IP User's Guide shows
for the DIR subcommand: the data set listing, the member listing of a text library with
statistics, and the member listing of a load library. It finds a header by its column names
and splits the rows by those columns. A row that does not fit is counted, never guessed at; a
bare valid member name is a member without statistics. A malformed listing never raises.
Not on that page, read defensively and confirmed by the site probe: the data set header with
a Unit column, an entry shown as a volume word and the name only (a migrated data set), and
the MIGRAT and ARCIVE placeholder volumes."""

from __future__ import annotations

import re
from collections.abc import Sequence

from rosetta.mcp.backend import (
    EMPTY_LISTING,
    FILE_KINDS,
    UNKNOWN_ENTRY,
    DatasetAttributes,
    DatasetListing,
    DatasetRow,
    DirectoryBackend,
    FileRow,
    ListingForm,
    Location,
    MemberListing,
    MemberRow,
    PathListing,
    SourceNotFound,
    StopWord,
    UpstreamError,
)
from rosetta.program_reader.java.asked import exact_path
from rosetta.zos_names import MVS_DSN_MAX, MVS_QUALIFIER

__all__ = [
    "DESCRIBE_MAX_LINES",
    "EMPTY_LISTING",
    "LISTING_MAX_LINES",
    "UNKNOWN_ENTRY",
    "DatasetAttributes",
    "DatasetListing",
    "DatasetRow",
    "DirectoryBackend",
    "ListingForm",
    "Location",
    "MemberListing",
    "MemberRow",
    "SourceNotFound",
    "linked_path",
    "parse_dataset_entry",
    "parse_dataset_listing",
    "parse_member_listing",
    "parse_path_listing",
]

# The bridge stops reading a member directory after this many lines (header included).
LISTING_MAX_LINES = 10_000
# A data set entry is one row; a longer answer is not the entry of one exact name.
DESCRIBE_MAX_LINES = 64

_DSN_RE = re.compile(rf"{MVS_QUALIFIER}(?:\.{MVS_QUALIFIER})+")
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
    "NAME",
    "SIZE",
    "TTR",
    "ALIAS-OF",
    "AC",
    "---------",
    "ATTRIBUTES",
    "---------",
    "AMODE",
    "RMODE",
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
            # Name Size TTR Alias-of AC: blank where it is no alias, and AC is a number.
            alias = tokens[3] if len(tokens) > 4 and _MEMBER_TOKEN_RE.fullmatch(tokens[3]) else None
            row = MemberRow(tokens[0], alias_of=alias)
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
    """The entry of the exact data set ``name``, judged over the whole reply. The data set is
    "online" only when the reply's non-blank lines are exactly two: a known data set header,
    then one row that fills every header column, names ``name`` (bare or quoted) and has a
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
        return DatasetAttributes(
            location="not_online" if _location(tokens[0]) == "not_online" else "unknown"
        )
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


def parse_dataset_listing(
    lines: Sequence[str], *, stopped: StopWord | None = None
) -> DatasetListing:
    """The rows of a data set list: a known data set header, then one line for each name, which
    stands last. Each is judged alone as ``parse_dataset_entry`` judges one entry, so a migrated
    data set is "not_online" and one on tape, or in words nobody documented, is "unknown". Without
    the header nothing is a row. A line whose last word is no data set name is left out."""
    content = [line for line in lines if line.strip()]
    rows: list[DatasetRow] = []
    if content and _words(content[0]) in _DATASET_HEADERS:
        for line in content[1:]:
            name = line.split()[-1].strip("'").upper()
            if len(name) <= MVS_DSN_MAX and _DSN_RE.fullmatch(name):
                rows.append(DatasetRow(name, parse_dataset_entry([content[0], line], name)))
        content = content[1:]
    return DatasetListing(tuple(rows), len(lines), len(content) - len(rows), stopped)


# A row of z/OS UNIX: mode, links, owner, group, size (of a device two numbers), date, name. The book shows the mode, as
# all of ls -l, with a mark behind it at times, and gives a time in place of the year of a file changed lately.
_FILE_ROW_RE = re.compile(
    r"([-dlpbcse])[-rwxsStT]{9}\S{0,2}\s+\d+\s+\S+\s+\S+\s+(?:(\d+)|\d+\s*,\s*\d+)\s+"
    r"([A-Za-z]{3}\s+\d{1,2}\s+(?:\d{1,2}:\d{2}|\d{4}))\s+(\S.*)", re.ASCII)
_TOTAL_RE = re.compile(r"\s*total\s+\d+\s*", re.ASCII | re.IGNORECASE)


def _file_row(line: str) -> FileRow | None:
    found = _FILE_ROW_RE.fullmatch(line.rstrip())
    if found is None:
        return None
    letter, size, changed, name = found.groups()
    kind = FILE_KINDS.get(letter, "other")
    target = ""
    if kind == "link":
        name, _, target = name.partition(" -> ")
    return FileRow(name, kind, int(size) if size and kind == "file" else None, " ".join(changed.split()), target)


def parse_path_listing(lines: Sequence[str], path: str, *, stopped: StopWord | None = None) -> tuple[PathListing, str]:
    """(what a LIST of a z/OS UNIX path says that it is, where it leads when it is a link). A directory answers with a
    line "total" and a row for each entry; any other path with the one row that names it. An answer that is neither is
    none: a refusal in an unknown form may look so, and the limits on refused names count it."""
    content = [line for line in lines if line.strip()]
    total = bool(content) and _TOTAL_RE.fullmatch(content[0]) is not None
    rows = [_file_row(line) for line in content[total:]]
    named = [row for row in rows if row is not None]
    bare = path.rstrip("/")
    if not total and len(rows) == len(named) == 1 and named[0].name.rstrip("/") in (bare, bare.rpartition("/")[2]):
        return PathListing(named[0].kind), named[0].target
    if not total and not named:
        fault = UpstreamError("the answer lists no z/OS UNIX path")
        fault.name_refused = True
        raise fault
    entries = tuple(row for row in named if row.name not in (".", ".."))
    # The book does not say whether LIST shows names that begin with a dot; one of them, "." among them, proves it.
    return PathListing("directory", entries, len(lines), len(rows) - len(named), stopped, any(row.name.startswith(".") for row in named)), ""


def linked_path(link: str, target: str) -> str | None:
    """Where a symbolic link leads, None for a target that is no path written out: one with "..", which counts from
    where the link really stands, or one with $SYSNAME, which z/OS alone fills in."""
    path = target if target.startswith("/") else f"{link.rpartition('/')[0]}/{target}"
    return path if "$" not in target and exact_path(path) else None
