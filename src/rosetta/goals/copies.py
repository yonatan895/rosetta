"""What a goal has read of a file is kept with it, so that the file is fetched once (ADR-0029, decision 11): which copies stand, and what of one is shown.

The row of a read says what of its file is kept; the text stands in a row of its own in the same log, so it is there after a restart and goes with its
task. Nothing here decides whether somebody may look at a copy: `Reads` checks each look as it checks a read, before it comes here.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Final, NamedTuple

from rosetta.agent.gitlab_tool import READ_FILE, READ_JOB_LOG, GitLabObservation
from rosetta.agent.live_state import JOB_LOG_DDS, ZosJobLog, ZosLines, ZosObservation
from rosetta.agent.prompt_frames import neutralize_frames
from rosetta.agent.source_result import SourceResult
from rosetta.agent.user_message import conservative_tokens
from rosetta.goals import copy_texts as texts
from rosetta.goals.log import Row
from rosetta.goals.rests import not_its_own
from rosetta.program_reader.asked import C
from rosetta.tool_names import JAVA_TOOL, MAP_TOOL, PROGRAM_TOOL
from rosetta.zos_lines import LinesWanted

SPOOL: Final = "jes_spool_read"
LOGS: Final = (SPOOL, READ_JOB_LOG)  # of a job that has ended, so nothing changes them any more
TOOLS: Final = ("dataset_read", *LOGS, READ_FILE, PROGRAM_TOOL, JAVA_TOOL, MAP_TOOL)  # all others show what is so now, and are never kept
AROUND: Final = 3  # lines before and after one that holds a text
LINE_CHARS: Final = 1000  # of a longer line only this much is shown
FRAME_CHARS: Final = 1000  # kept free for the frame and for our own words
# How a log shows that its job has ended: the messages of z/OS and JES, not one that a program wrote, which has a + before it; and the last line of
# a GitLab runner, with what is left of its colours.
_JOB_ENDED_RE: Final = re.compile(
    r"^[ 01]?\s*(?:\d\d[.:]\d\d[.:]\d\d\s+(?:J\w+\s+|-+\s+)?)?(?:IEF404I|IEF45[23]I|IEF376I|IEF033I|\$HASP395)\s", re.MULTILINE)
_RUNNER_ENDED_RE: Final = re.compile(r"(?:\[[\d;]*[mK])*(?:Job succeeded|ERROR: Job failed\b.*)(?:\[[\d;]*[mK])*\s*")

type Read = Mapping[str, Any]  # the body of a row


class Text(NamedTuple):
    """Lines of a file, as many as came."""

    lines: Sequence[str]
    first: int = 1  # the number of the first of them there
    ends: bool = True  # with the last line of the file, and none is missing between

    @property
    def last(self) -> int:
        return self.first + len(self.lines) - 1

    @property
    def chars(self) -> int:
        return sum(map(len, self.lines)) + len(self.lines)


def keeps(tool: str, args: Mapping[str, Any]) -> bool:
    """Whether what this read brings may be kept: of the files of a job only the two logs, whose text shows that it has ended, and of a
    program no C, whose check may still go on."""
    return tool in TOOLS and (tool != SPOOL or args.get("ddname") in JOB_LOG_DDS) and not (tool == PROGRAM_TOOL and args.get("show") == C)


def standing(rows: Sequence[Row]) -> dict[tuple[str, str], list[Read]]:
    """The reads whose copies may be looked at, by source and file, the one from the start of the file first. A run may change whatever its user may,
    on every system that shares its disks, so after one no copy of z/OS stands but a log. A read from the start takes the place of all before it; one
    that brought nothing, or that was not kept, ends them too."""
    found: dict[tuple[str, str], list[Read]] = {}
    for kind, body, _ in rows:
        if kind in ("job", "ran", "cleared"):
            found = {file: reads for file, reads in found.items() if not file[0].startswith("zos") or reads[0]["tool"] in LOGS}
        elif kind == "read" and "file" in body and "copy" not in body:
            file = body["source"], body["file"]
            if (kept := body.get("kept")) and kept["first"] == 1:
                found[file] = [body]
            elif kept and file in found:
                found[file].append(body)
            elif not body["got"] or not body.get("part"):
                found.pop(file, None)
    return found


def holds(read: Read, look: LinesWanted | None) -> bool:
    """Whether a copy answers a look as its source would: a search needs the whole text, and a line must be there. The lines of a log with a gap are
    counted otherwise at its source."""
    kept = read["kept"]
    if look is None or kept["first"] == 1 and kept["ends"]:
        return bool(kept["first"] == 1)
    return not look.find and read["tool"] not in LOGS and kept["first"] <= look.from_line < kept["first"] + kept["lines"]


def text_of(seen: SourceResult) -> Text:
    """What a read brought of its file, without the lines that others wrote around it."""
    whole = seen.outcome == "complete"
    if isinstance(seen, ZosLines):
        numbered = [(number, line.partition(" ")[2]) for line in seen.body.split("\n") if (number := seen.number_at_source(line))]
        return Text([line for _, line in numbered], numbered[0][0] if numbered else 1, whole)
    first, end = 0, len(seen.body)
    if isinstance(seen, GitLabObservation) and seen.text_span:
        first, end = seen.text_span
    elif isinstance(seen, ZosObservation) and seen.source_end is not None:
        end = seen.source_end
    lines = seen.body[first:end].rstrip("\n").split("\n")
    if not whole and seen.source == "zos" and seen.tool == "dataset_read" and len(lines) > 1:  # type: ignore[attr-defined]
        lines.pop()  # the connector stops at a byte, so it may be a part of a line
    return Text(lines, 1, whole)


def ended(seen: SourceResult, text: Text) -> bool:
    """Whether a read of a log shows that its job has ended; true of what is no log."""
    if isinstance(seen, GitLabObservation):
        return seen.tool != READ_JOB_LOG or _RUNNER_ENDED_RE.fullmatch(next((line for line in reversed(text.lines) if line.strip()), "").strip()) is not None
    if isinstance(seen, ZosObservation) and seen.tool == SPOOL:
        return isinstance(seen, ZosJobLog) and _JOB_ENDED_RE.search("\n".join(text.lines)) is not None
    return True


def shown(seen: SourceResult, text: Text, look: LinesWanted | None, room: int, hides: Callable[[str], bool], notes: Sequence[str] = (),
          before: str = "") -> tuple[str, list[str]]:
    """What the model gets of a text that it can look at again, in at most `room` characters, and the lines of it that its source did not write.
    `seen` is a result of the read that brought it, `hides` tells what the door takes out, `notes` are said where a part is missing, and `before`
    stands before all."""
    parts, said = _parts(text, look, room - FRAME_CHARS, hides, seen.keeps_end)
    everything = parts == [(text.first, list(text.lines))]
    heads = [] if everything else [texts.LINES.format(first=first, last=first + len(lines) - 1) for first, lines in parts]
    body = "\n".join("\n".join([*heads[n:n + 1], *lines]) for n, (_, lines) in enumerate(parts))
    whole = everything and text.first == 1 and text.ends
    part = replace(seen, outcome="complete" if whole else "truncated", code=None if whole else "byte_cap", body=body)  # type: ignore[type-var]
    said += [] if text.ends else notes
    told = "\n".join([before + part.cut_block(neutralize_frames(part.lead + body), 0), *([f"({' '.join(said)})"] if said else [])])
    return told, [*not_its_own(part, told), *heads]


def _parts(text: Text, look: LinesWanted | None, room: int, hides: Callable[[str], bool], from_end: bool) -> tuple[list[tuple[int, list[str]]], list[str]]:
    """The lines to show, each block with the number of its first, and what is to be said of them."""
    lines = text.lines

    def taken(numbers: Sequence[int], at: Callable[[int], int] = lambda _: 0) -> dict[int, str]:
        """As many of these lines, in this order, as there is room for."""
        nonlocal room
        found: dict[int, str] = {}
        for number in numbers:
            safe = neutralize_frames(line := _cut(lines[number - text.first], at(number), hides))
            if (size := max(len(safe) + 1, 3 * conservative_tokens(safe))) > room:
                break
            room -= size
            found[number] = line
        return found
    start = max(look.from_line if look else 1, text.first)
    if start > text.last:
        return [], [texts.PAST_END.format(last=text.last)]
    if look is None or not look.find:
        every = range(start, text.last + 1)
        got = taken(every[::-1] if from_end and look is None else every) or {start: _cut(lines[start - text.first], 0, hides)}
        first, last = min(got), max(got)
        missing = first > text.first or last < text.last
        return [(first, [got[n] for n in range(first, last + 1)])], [texts.HAS_LINES.format(first=text.first, last=text.last)] * missing + (
            [texts.GO_ON_FROM.format(line=last + 1)] if last < text.last else [])
    words = [_plain(one) for one in look.find]
    where = {n: min(at) for n, line in enumerate(lines, text.first) if n >= look.from_line and (at := [p for p in map(_plain(line).find, words) if p >= 0])}
    blocks: dict[int, str] = {}
    left = [*where]
    while left:
        near = [n for n in range(max(text.first, left[0] - AROUND), min(text.last, left[0] + AROUND) + 1) if n not in blocks]
        got = taken(near, lambda n: where.get(n, 0))
        if len(got) < len(near) and blocks:
            break
        blocks |= got or {left[0]: _cut(lines[left[0] - text.first], where[left[0]], hides)}
        left.pop(0)
    numbers = sorted(blocks)
    starts = [n for n in numbers if n - 1 not in blocks]
    notes = [texts.HITS.format(n=len(where), first=start, last=text.last)]
    notes += [texts.HITS_LEFT.format(n=len(left), line=left[0])] if left else []
    ends = [*starts[1:], text.last + 1][:len(starts)]  # without a hit there is no block
    return [(a, [blocks[n] for n in numbers if a <= n < b]) for a, b in zip(starts, ends, strict=True)], notes


def _plain(text: str) -> str:
    """As it is compared: capitals and the forms of one letter count as the same."""
    return unicodedata.normalize("NFC", text).lower()


def _cut(line: str, at: int, hides: Callable[[str], bool]) -> str:
    """A long line around the place `at`. One that the door takes out stays as it is, because a part of it would pass there."""
    if len(line) <= LINE_CHARS or hides(line):
        return line
    start = max(0, min(at - LINE_CHARS // 5, len(line) - LINE_CHARS))
    return f"{line[start:start + LINE_CHARS]} {texts.LINE_CUT.format(first=start + 1, last=start + LINE_CHARS, n=len(line))}"
