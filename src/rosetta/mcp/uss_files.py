# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Text files and directories of z/OS UNIX (ADR-0035). The site's security product alone decides which of them the
connector's user may read; what is sent for one is a path that `rosetta.zos_files` takes.

A path is looked at before it is read, and only a regular file is opened: a read of a pipe takes its data away and can
wait without end. The bytes come as z/OS holds them, and this module says of which code page they are: UTF-8 when all that
was read is text in it, else the first EBCDIC page of `FTPConfig.unix_pages` in which it is text, else none, and then
nothing of the file is shown."""

from __future__ import annotations

import codecs
import re
import time
from collections.abc import Callable
from typing import Any, Final

from rosetta import ebcdic
from rosetta.mcp import bridge, read_rows
from rosetta.mcp.backend import CutWord, FileRow, StopWord, StreamEnd, Timeout, ZosBackend
from rosetta.mcp.dataset_lines import LineScan, found, render, room_for_lines
from rosetta.tool_names import USS_LIST, USS_READ
from rosetta.zos_lines import LinesWanted

# What no text holds: control characters other than tabs, line and page ends, the backspace and the escape of a listing.
_NO_TEXT_RE: Final = re.compile(r"[\x00-\x07\x0e-\x1a\x1c-\x1f\x7f-\x84\x86-\x9f]")
_NEXT_LINE: Final = "\x85"  # the line end of a text file in EBCDIC

# What a call says of a path that it does not read (PROPOSED 2026-12-30). The agent has its own words for each code.
MESSAGES: Final[dict[bridge.FileErrorCode, str]] = {
    "is_directory": "the path is a directory; uss_list lists it",
    "not_a_directory": "the path is no directory; uss_read reads a file",
    "not_a_file": "the path leads to no regular file; nothing was opened",
    "file_not_text": "the file is text neither in UTF-8 nor in the connector's EBCDIC code page; nothing of it is shown",
}
# Fixed lines of a result (PROPOSED 2026-12-30). Those of the lines of a file are dataset_lines' own.
IN_UTF_8_LINE = "Read as UTF-8: all bytes that were read are text in it."
IN_EBCDIC_LINE = "Read as EBCDIC, code page {page}: the bytes that were read are no UTF-8 text."
ENTRIES_LINE = "Entries of directory {path}, by name."
NO_ENTRIES_LINE = "No entry of directory {path} is shown."
FILES_NOT_SHOWN_LINE = "Names not shown: {n}."
FILES_LEFT_OUT_LINE = "Lines left out because they could not be read as an entry of the directory: {n}."
FILES_DOTS_LINE = "The server listed no name that begins with a dot, so such names may be missing."
FILES_STOPPED: Final[dict[StopWord, str]] = {
    "line_cap": "The bridge stopped reading this directory after {n} lines, so names may be missing.",
    "time_cap": "The bridge stopped reading this directory when its time was over, after {n} lines, so names may be missing.",
}


class _Ebcdic(codecs.IncrementalDecoder):
    def __init__(self, page: str) -> None:
        super().__init__("strict")
        table = ebcdic.table_of(page)
        assert table is not None  # FTPConfig takes no other page
        self._table = table

    def decode(self, data: Any, final: bool = False) -> str:
        return codecs.charmap_decode(data, "strict", self._table)[0].replace(_NEXT_LINE, "\n")


class _Reading:
    """The bytes of a file taken for text of one code page, as long as they are that."""

    def __init__(self, page: str, line: str, decoder: codecs.IncrementalDecoder, scan: LineScan) -> None:
        self.page, self.line, self.scan = page, line, scan
        self._decoder = decoder
        self.fits = self._going = True

    def feed(self, chunk: bytes, *, final: bool = False) -> bool:
        """Whether more of the file is wanted."""
        if not (self.fits and self._going):
            return False
        try:
            text = self._decoder.decode(chunk, final)
        except UnicodeDecodeError:
            self.fits = False
            return False
        self.fits = _NO_TEXT_RE.search(text) is None
        self._going = self.fits and self.scan.feed(text.encode())
        return self._going

    def finish(self, ended: StreamEnd) -> None:
        if ended == "complete":
            self.feed(b"", final=True)
        elif ended == "deadline":
            self.scan.stop = "time_cap"
        self.scan.finish(complete=ended == "complete" and self.scan.stop is None)


def uss_read(
    backend: ZosBackend, config: bridge.FTPConfig, path: str, wanted: LinesWanted, *, clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """The lines of one text file from the one that is wanted on, as many as a result holds: at most the bytes and the
    time of a job log's are transferred for them."""
    try:
        kind = backend.list_path(path, most=2).kind  # enough to tell a directory
        if kind == "directory":
            return bridge._tool_error("is_directory", MESSAGES["is_directory"])
        if kind != "file":
            return bridge._tool_error("not_a_file", MESSAGES["not_a_file"])

        def scan() -> LineScan:
            return LineScan(wanted, "utf-8", ceiling=config.spool_stream_max_bytes, room=room_for_lines(config))

        readings = [_Reading("UTF-8", IN_UTF_8_LINE, codecs.getincrementaldecoder("utf-8")("strict"), scan()),
                    *(_Reading(page, IN_EBCDIC_LINE.format(page=page), _Ebcdic(page), scan()) for page in config.unix_pages)]

        def take(chunk: bytes) -> bool:
            wants = [one.feed(chunk) for one in readings]  # each of them is fed
            return next((more for one, more in zip(readings, wants, strict=True) if one.fits), False)

        now = clock or getattr(backend, "clock", None) or time.monotonic
        ended = backend.stream_file(path, take, deadline=now() + config.spool_stream_max_s, timeout_s=config.timeout_s, clock=now)
        for one in readings:
            one.finish(ended)
        read = next((one for one in readings if one.fits), None)
        if read is None:
            return bridge._tool_error("file_not_text", MESSAGES["file_not_text"])
        if ended == "deadline" and not read.scan.last:
            raise Timeout("the file did not start in time")
        read_rows.give(lambda: {**(its := found(read.scan, wanted)), "code_page": read.page,
                                "rows": [{"number": row["number"], "text": row["text"]} for row in its["rows"]]})
        return render(read.scan, wanted, path, config.spool_stream_max_bytes, tool=USS_READ, notes=[read.line])
    except Exception as exc:  # noqa: BLE001 - mapped to stable codes
        return bridge._failure(exc)


def _entry_line(row: FileRow) -> str | None:
    """An entry as a result shows it, the name last, since it may hold blanks; None for a name that is no one line. Each name
    is screened alone, so that a word in it hides nothing of the next one."""
    name = f"{row.name} -> {row.target}" if row.target else row.name
    if not name.isprintable():
        return None
    size = "" if row.size is None else f", {row.size} bytes"
    changed = "" if row.changed is None else f", changed {row.changed}"
    return f"{row.kind}{size}{changed}  {bridge.screen_zos_text(name)}"


def uss_list(backend: ZosBackend, config: bridge.FTPConfig, path: str) -> dict[str, Any]:
    """The names of one directory with what each is, its size and when it was changed."""
    try:
        listing = backend.list_path(path, most=config.listing_max_lines)
        if listing.kind == "link":
            return bridge._tool_error("not_a_file", MESSAGES["not_a_file"])
        if listing.kind != "directory":
            return bridge._tool_error("not_a_directory", MESSAGES["not_a_directory"])
        entries = [(row, line) for row in sorted(listing.rows, key=lambda row: row.name) if (line := _entry_line(row)) is not None]
        rows = [line for _, line in entries]
        left_out = listing.left_out + len(listing.rows) - len(rows)

        def tail(shown: int) -> list[str]:
            return [
                *([FILES_STOPPED[listing.stopped].format(n=listing.lines_read)] if listing.stopped else []),
                *([FILES_NOT_SHOWN_LINE.format(n=len(rows) - shown)] if shown < len(rows) else []),
                *([FILES_LEFT_OUT_LINE.format(n=left_out)] if left_out else []),
                *([] if listing.dot_names_shown else [FILES_DOTS_LINE]),
            ]

        head = [(ENTRIES_LINE if rows else NO_ENTRIES_LINE).format(path=path)]
        body, shown = bridge._rows_within(head, rows, tail, config.max_bytes)
        truncation: CutWord | None = listing.stopped or ("byte_cap" if shown < len(rows) else None if listing.dot_names_shown else "dot_names")
        read_rows.give(lambda: {"rows": [{"name": bridge.screen_zos_text(row.name), "kind": row.kind, "size": row.size,
                                          "target": bridge.screen_zos_text(row.target)} for row, _ in entries[:shown]],
                                "whole": truncation is None and not left_out})
        return {
            "content": [{"type": "text", "text": bridge.frame_untrusted_observation(body, tool=USS_LIST, target=path)}],
            "structuredContent": {"names": len(rows), "shown": shown, "left_out": left_out,
                                  "truncated": truncation is not None, "truncation": truncation},
            "isError": False,
        }
    except Exception as exc:  # noqa: BLE001 - mapped to stable codes
        return bridge._failure(exc)
