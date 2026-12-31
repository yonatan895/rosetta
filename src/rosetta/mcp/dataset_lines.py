"""The lines of one data set that hold a text, or those from a line on (ADR-0012 D2 as amended
2026-12-24): the data set is streamed from its start, looked through in blocks and forgotten.

FTP sends an MVS data set only from its start, so a line far down costs the transfer of all before it.
Nothing is kept but the lines to show and the text around the block at hand, so memory does not grow
with the data set. A text is looked for in what an ordinary read would show, never in a hidden value: a
match or a count on one would give the value away. Screening costs far more than searching, so a block
is screened only when its raw text holds a match or a line to show; each is screened with the text
before and after it, so that a secret that stands across an edge is hidden as in an ordinary read."""

from __future__ import annotations

import codecs
import json
import re
import time
from collections.abc import Callable, Sequence
from functools import partial
from typing import Any, Final, Literal

from rosetta.mcp import bridge, read_rows
from rosetta.mcp.backend import CutWord, DirectoryBackend, StreamEnd, Timeout, ZosBackend
from rosetta.mcp.logon_screen import REDACTED
from rosetta.zos_lines import (
    NOT_IN_CODE_PAGE,
    TOOL,
    LinesWanted,
    can_occur,
    lines_wanted,
    may_differ,
    pattern_of,
)

BLOCK_CHARS: Final = 512 * 1024
MARGIN_CHARS: Final = 64 * 1024
CONTEXT_LINES: Final = 3
ROWS_MAX: Final = 200
LINE_SHOWN_CHARS: Final = 1000
_BEFORE_MATCH_CHARS: Final = 200

# Fixed lines of a result (accepted 2026-12-24). Every line of the data set starts with its number, so
# none of its own text can pass for one of these.
LOOKED_FOR_LINE = "Looked for, upper and lower case alike: {texts}."
LOOKED_THROUGH_LINE = "Lines looked through: {first} to {last}{end}"
SHOWN_LINE = "Lines shown: {first} to {last}{end}"
AT_END = ", which is the end of the data set."
MORE_FOLLOWS = ". More lines follow."
STOPPED = {
    "byte_cap": (". The bridge stopped there, at its limit of {limit} bytes for one data set. It cannot reach the "
                 "lines after that, and asking again does not change it."),
    "time_cap": ". The bridge stopped there because its time was over. The lines after that were not looked at.",
    "long_line": (". The bridge stopped there because the next line is longer than {long} characters. The lines "
                  "after that were not looked at."),
}
NO_LINES_LINE = "The data set has no lines."
PAST_END_LINE = "The data set ends at line {last}, before line {first}."
NOT_REACHED_LINE = "Line {first} was not reached. Lines read: {read}{end}"
NONE_IN_ALL_LINE = "No line of the data set holds what was looked for."
NONE_IN_PART_LINE = "None of these lines holds what was looked for. That says nothing about the other lines."
MATCHES_LINE = "Lines that hold it: {matched}, the last of them line {last}. Of these are shown: {shown}."
# Said in place of the two above, or beside matches, where a line may hold a text that the search cannot see.
UNSURE_NONE_LINE = "No line was found. That does not show that the text is missing: {why}."
UNSURE_MORE_LINE = "More lines may hold what was looked for: {why}."
UNSURE = {
    "undecoded": "some characters of these lines are not in the bridge's code page and could not be read",
    "reverse": "right-to-left text may be stored in reverse order",
    "variant": "the characters ! | \N{CENT SIGN} [ ] ^ and \N{NOT SIGN} may arrive from z/OS as other ones",
}
HIDDEN_LINE = "Values shown as [REDACTED] are hidden and were not searched."
ROWS_LINE = 'Each line starts with its number, then ":" when it holds the text or "-" when it only stands near.'
GO_ON_LINE = 'To go on, ask again with "from_line": {line}.'
LEFT_OUT_ROW = "--"
# Bytes kept for the fixed lines: three looked-for texts of 64 characters and the sentences.
HEAD_RESERVE_BYTES: Final = 2048
LINE_CUT = "[... z/OS bridge cut this line of {n} characters ...]"

type Stop = Literal["byte_cap", "time_cap", "long_line"]


def _marks(match: re.Match[str]) -> str:
    """One mark for each line of a private key, so that the lines keep their numbers."""
    return "\n".join([REDACTED] * (match.group().count("\n") + 1))


def _normalised(text: str) -> str:
    """`bridge._normalize_zos_text` at C speed: megabytes pass through here."""
    for end in ("\r\n", "\r", "\N{LINE SEPARATOR}", "\N{PARAGRAPH SEPARATOR}"):
        text = text.replace(end, "\n")
    return text.translate(bridge._control_table())


class LineScan:
    """Looks through a stream of bytes for the lines wanted. `feed` returns False when no more is
    needed or the ceiling is passed; `finish` looks at what is left."""

    def __init__(self, wanted: LinesWanted, encoding: str, *, ceiling: int, room: int) -> None:
        self._wanted, self._ceiling, self._room = wanted, ceiling, room
        self._decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        self._texts = re.compile("|".join(map(pattern_of, wanted.find)), re.IGNORECASE) if wanted.find else None
        # Texts not found so far that may be stored in another form, each with why.
        self._other_form = {re.compile(pattern_of(text), re.IGNORECASE): why for text in wanted.find if (why := may_differ(text))}
        self._undecoded = False
        self._new: list[str] = []
        self._new_chars = 0
        self._text = ""  # normalised: the lookbehind, then what was not looked at
        self._at = 0  # where the latter begins
        self._dropped = False  # whether the file goes on before `_text`
        self._keys = bridge._OpenKey(encoding)  # fed what was dropped
        self.total = 0
        self.last = 0  # lines looked at
        self.stop: Stop | None = None
        self.full = False
        self.rows: dict[int, tuple[str, bool]] = {}  # number -> (line as shown, whether it matches)
        self.matched = self.last_match = 0
        self.cut_lines = False

    def feed(self, chunk: bytes) -> bool:
        if self.total + len(chunk) > self._ceiling:
            self.stop = "byte_cap"
            return False
        self.total += len(chunk)
        self._take(self._decoder.decode(chunk))
        return self._new_chars < BLOCK_CHARS or self._look(final=False)

    def finish(self, *, complete: bool) -> None:
        if self._ended:
            return
        if complete:
            self._take(self._decoder.decode(b"", final=True))
        self._look(final=True, complete=complete)

    @property
    def _ended(self) -> bool:
        return self.stop == "long_line" or (self.full and self._texts is None)

    def read_on(self, numbers: list[int], end: str) -> list[str]:
        """What a read without a text to look for says before its lines."""
        if self.full or numbers[-1] < self.last:
            return [SHOWN_LINE.format(first=numbers[0], last=numbers[-1], end=MORE_FOLLOWS),
                    GO_ON_LINE.format(line=numbers[-1] + 1)]
        return [SHOWN_LINE.format(first=numbers[0], last=numbers[-1], end=end)]

    def _take(self, decoded: str) -> None:
        self._new.append(decoded)
        self._new_chars += len(decoded)

    def _join(self, *, final: bool) -> None:
        text = "".join(self._new)
        held = "\r" if text.endswith("\r") and not final else ""  # its LF may come with the next bytes
        self._new, self._new_chars = [held] if held else [], len(held)
        self._text += _normalised(text[: len(text) - len(held)])

    def _look(self, *, final: bool, complete: bool = True) -> bool:
        self._join(final=final)
        if final and not complete:  # the last line may be half a line
            self._text = self._text[: max(self._at, self._text.rfind("\n") + 1)]
        while self._at < len(self._text):
            left = len(self._text) - self._at
            if left < BLOCK_CHARS + MARGIN_CHARS and not final:
                break
            if left <= BLOCK_CHARS:
                end = len(self._text)
            else:
                end = self._text.rfind("\n", self._at, self._at + BLOCK_CHARS) + 1
                if end <= self._at:
                    self.stop = "long_line"
                    return False
            self._block(end, more=not (final and complete))
            self._drop(end)
            if self._ended:
                return False
        return True

    def _drop(self, end: int) -> None:
        """Forget what is no longer needed as lookbehind of the next block."""
        keep = self._text.rfind("\n", 0, max(0, end - MARGIN_CHARS)) + 1
        if keep:
            self._keys.feed_text(self._text[:keep])
            self._dropped = True
        self._text, self._at = self._text[keep:], end - keep

    def _block(self, end: int, *, more: bool) -> None:
        """Look at the lines from `_at` to `end`; `more`: the file goes on after `_text`."""
        count = self._text.count("\n", self._at, end) + (self._text[end - 1] != "\n")
        before = self.last
        self.last += count
        if self.last < self._wanted.from_line:
            return
        if self._texts is not None:
            self._undecoded = self._undecoded or self._text.find("\N{REPLACEMENT CHARACTER}", self._at, end) >= 0
            if self._texts.search(self._text, self._at, end) is None:
                return
        lines = self._screened(min(len(self._text), end + MARGIN_CHARS), more=more)
        offset = self._text.count("\n", 0, self._at) - before - 1  # of line n in `lines`
        for number in range(max(before + 1, self._wanted.from_line), self.last + 1):
            line = lines[number + offset]
            if self._texts is None:
                if not self._keep([(number, line, 0)]):
                    return
                self.rows[number] = (self.rows[number][0], True)
                continue
            at = self._match(line, self._texts)
            if at is None:
                continue
            for text in [one for one in self._other_form if self._match(line, one) is not None]:
                del self._other_form[text]
            self.matched, self.last_match = self.matched + 1, number
            if number not in self.rows and not self.full:
                for around in (CONTEXT_LINES, 0):
                    low = max(number - around, 1, -offset)
                    near = range(low, min(number + around, len(lines) - 1 - offset) + 1)
                    if self._keep([(n, lines[n + offset], at if n == number else 0) for n in near if n not in self.rows]):
                        break
            if number in self.rows:
                self.rows[number] = (self._shown(line, at), True)

    @property
    def unsure(self) -> list[str]:
        """Why a line may hold a text that was not found in it."""
        return [UNSURE[why] for why in UNSURE if why in self._other_form.values() or (why == "undecoded" and self._undecoded)]

    @staticmethod
    def _match(line: str, texts: re.Pattern[str]) -> int | None:
        """Where a line holds a text, beside its hidden values."""
        start = 0
        for part in line.split(REDACTED):
            if found := texts.search(part):
                return start + found.start()
            start += len(part) + len(REDACTED)
        return None

    def _keep(self, lines: list[tuple[int, str, int]]) -> bool:
        """Take the lines in if they all fit; when they do not, no later one is taken either."""
        rows = {number: (self._shown(line, at), False) for number, line, at in lines}
        size = sum(bridge._utf8_len(text) + len(str(number)) + 3 + len(LEFT_OUT_ROW) + 1 for number, (text, _) in rows.items())
        if size > self._room or (self._texts is not None and len(self.rows) + len(rows) > ROWS_MAX):
            self.full = True
            return False
        self.full = False
        self._room -= size
        self.rows.update(rows)
        return True

    def _shown(self, line: str, at: int) -> str:
        """A screened line as a result shows it: a long one is cut around its match, with a mark."""
        if len(line) <= LINE_SHOWN_CHARS:
            return bridge._neutralized_part(line)
        self.cut_lines = True
        start = max(0, min(at - _BEFORE_MATCH_CHARS, len(line) - LINE_SHOWN_CHARS))
        kept, mark = line[start : start + LINE_SHOWN_CHARS], LINE_CUT.format(n=len(line))
        return (f"{mark} " if start else "") + bridge._neutralized_part(kept) + (
            f" {mark}" if start + LINE_SHOWN_CHARS < len(line) else "")

    def _screened(self, end: int, *, more: bool) -> list[str]:
        """The lines of the text up to `end` as an ordinary read of the whole would show them. The
        first ones of a text whose start was dropped may have lost what tells a secret: they are hidden."""
        text = self._text[:end]
        start = bridge._tail_start(text) if self._dropped else 0
        opened = self._keys.open
        for marker in bridge._PEM_MARKER_RE.finditer(text, 0, start):
            opened = marker.group(1) == "BEGIN"
        lead, rest = (REDACTED + "\n") * text.count("\n", 0, start), text[start:]
        if opened:
            closing = bridge._PEM_END_RE.search(rest)
            upto = closing.end() if closing else len(rest)
            lead += "\n".join([REDACTED] * (rest.count("\n", 0, upto) + 1))
            rest = rest[upto:]
        for pattern in (bridge._PEM_PRIVATE_KEY_RE, bridge._PEM_OPEN_BEGIN_RE, bridge._PEM_OPEN_END_RE):
            rest = pattern.sub(_marks, rest)
        cut = more or end < len(self._text)
        lines = (lead + bridge._redact_zos_text(rest, leading=self._dropped, cut=cut)).split("\n")
        if cut or text.endswith("\n"):
            lines.pop()  # half a line, or nothing
        return lines


def _found_lines(scan: LineScan, wanted: LinesWanted, end: str) -> list[str]:
    """What a search says before its lines."""
    head = [LOOKED_FOR_LINE.format(texts=", ".join(
        bridge._neutralized_part(json.dumps(text, ensure_ascii=False)) for text in wanted.find))]
    if scan.last < wanted.from_line:
        return [*head, _none_there(scan, wanted, end)]
    head.append(LOOKED_THROUGH_LINE.format(first=wanted.from_line, last=scan.last, end=end))
    if scan.matched:
        head.append(MATCHES_LINE.format(matched=scan.matched, last=scan.last_match, shown=_matches_shown(scan)))
    if scan.unsure:
        head.append((UNSURE_MORE_LINE if scan.matched else UNSURE_NONE_LINE).format(why="; ".join(scan.unsure)))
    elif not scan.matched:
        head.append(NONE_IN_ALL_LINE if scan.stop is None and wanted.from_line == 1 else NONE_IN_PART_LINE)
    return [*head, HIDDEN_LINE]


def _none_there(scan: LineScan, wanted: LinesWanted, end: str) -> str:
    if scan.stop is not None:
        read = f"1 to {scan.last}" if scan.last else "none"
        return NOT_REACHED_LINE.format(first=wanted.from_line, read=read, end=end)
    return PAST_END_LINE.format(last=scan.last, first=wanted.from_line) if scan.last else NO_LINES_LINE


def _matches_shown(scan: LineScan) -> int:
    return sum(1 for _, matches in scan.rows.values() if matches)


def render(scan: LineScan, wanted: LinesWanted, target: str, limit: int, *, tool: str = TOOL, notes: Sequence[str] = ()) -> dict[str, Any]:
    """The result: fixed lines on what was looked through, first, since a planner may see no more than
    the start; then the lines, each with its number. For another `tool` the same words speak of a file, and
    `notes` stand first, behind the model's own texts."""
    numbers = sorted(scan.rows)
    shown_last = numbers[-1] if numbers else 0
    end = AT_END if scan.stop is None else STOPPED[scan.stop].format(limit=limit, long=BLOCK_CHARS)
    if wanted.find:
        head = _found_lines(scan, wanted, end)
        left = scan.matched - _matches_shown(scan)
        if numbers:
            head.append(ROWS_LINE)
        if numbers and left:
            head.append(GO_ON_LINE.format(line=max(n for n in numbers if scan.rows[n][1]) + 1))
    else:
        left = 0
        head = scan.read_on(numbers, end) if numbers else [_none_there(scan, wanted, end)]
    if tool != TOOL:
        texts = len(wanted.find) > 0
        head = [*head[:texts], *notes, *(line.replace("data set", "file") for line in head[texts:])]
    rows: list[str] = []
    before = None
    for number in numbers:
        text, matches = scan.rows[number]
        if before is not None and number > before + 1:
            rows.append(LEFT_OUT_ROW)
        rows.append(f"{number}{':' if matches else '-'} {text}")
        before = number
    truncation: CutWord | None = (
        "time_cap" if scan.stop == "time_cap" else "byte_cap" if scan.stop is not None
        else "row_cap" if scan.full or scan.cut_lines or wanted.from_line > 1 or (not wanted.find and len(numbers) < scan.last)
        else "not_judged" if scan.unsure else None)
    body = "\n".join([*head, *rows])
    return {
        "content": [{"type": "text", "text": bridge.frame_untrusted_observation(body, tool=tool, target=target)}],
        "structuredContent": {
            "first": wanted.from_line, "last": scan.last if wanted.find or not numbers else shown_last,
            "end": scan.stop is None and not (scan.full and not wanted.find),
            "matched": scan.matched, "shown": _matches_shown(scan) if wanted.find else len(numbers),
            "truncated": truncation is not None, "truncation": truncation,
        },
        "isError": False,
    }


def found(scan: LineScan, wanted: LinesWanted) -> dict[str, Any]:
    """The lines as data. Behind `last` the next read goes on: where a match had no room, that is the last one with its line."""
    numbers, left = sorted(scan.rows), scan.matched - _matches_shown(scan) if wanted.find else 0
    shown = [n for n in numbers if scan.rows[n][1]]
    last = scan.last if wanted.find and not left or not numbers else shown[-1]
    # A read behind `last` brings what room or time left out, and nothing of a line that was cut or could not be read.
    lost = (scan.cut_lines or bool(scan.unsure) or scan.stop == "long_line" or not numbers and bool(scan.full or left)
            or any("\N{REPLACEMENT CHARACTER}" in text for text, _ in scan.rows.values()))
    whole = scan.stop is None and not (scan.full or left or scan.cut_lines or scan.unsure)
    return {"rows": [{"number": n, "text": scan.rows[n][0], "hit": bool(wanted.find) and scan.rows[n][1]} for n in numbers],
            "last": last, "whole": whole, **({} if whole or lost else {read_rows.CUT_FOR: "time" if scan.stop == "time_cap" else "room"})}


def room_for_lines(config: bridge.FTPConfig) -> int:
    """The bytes of a result that its lines may take."""
    body_room, _, _ = bridge._spool_budget(config.max_bytes)
    return body_room - min(HEAD_RESERVE_BYTES, body_room // 2)


def take(scan: LineScan, stream: Callable[..., StreamEnd], config: bridge.FTPConfig, now: Callable[[], float]) -> None:
    """One transfer into `scan`, of at most the time of a job log's; a stopped one ends the session."""
    ended = stream(scan.feed, deadline=now() + config.spool_stream_max_s, timeout_s=config.timeout_s, clock=now)
    if ended == "deadline":
        scan.stop = "time_cap"
    scan.finish(complete=ended == "complete")
    if scan.stop == "time_cap" and not scan.last:
        raise Timeout("the text did not start in time")


def dataset_lines(
    backend: ZosBackend, config: bridge.FTPConfig, dataset: str, find: object = None, from_line: object = None, *,
    clock: Callable[[], float] | None = None, directory: DirectoryBackend | None = None,
) -> dict[str, Any]:
    """The lines of one permitted data set or member that hold one of the texts, or those from a line on.
    Every rule of `bridge.dataset_read` holds first: the same lists, the same look at the entry where that
    read looks, so nothing is recalled that it would not recall. One transfer, of at most the bytes and
    the time of a job log's; a stopped one ends the session."""
    try:
        dsn, member = bridge._check_dataset_policy(config, dataset, None)
        wanted = lines_wanted(find, from_line)
        if wanted is None:
            raise bridge._InvalidParamsError("no lines are asked for")
        if not all(can_occur(text, config.text_page) for text in wanted.find):
            return bridge._tool_error(NOT_IN_CODE_PAGE, bridge.NOT_IN_CODE_PAGE_MESSAGE)
        _, refused = bridge.entry_for_read(config, directory if directory is not None else backend, dsn, member)
        if refused is not None:
            return refused
        scan = LineScan(wanted, config.encoding, ceiling=config.spool_stream_max_bytes, room=room_for_lines(config))
        take(scan, partial(backend.stream_dataset, dsn, member), config, clock or getattr(backend, "clock", None) or time.monotonic)
        read_rows.give(partial(found, scan, wanted))
        return render(scan, wanted, bridge.canonical_dataset_name(dsn, member), config.spool_stream_max_bytes)
    except Exception as exc:  # noqa: BLE001 — mapped to stable codes
        return bridge._failure(exc)
