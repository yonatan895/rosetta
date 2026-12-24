# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""How old the live readings are that a chat already holds (docs/agent.md#reading-age).

An answer that used a z/OS, Splunk or GitLab reading stays in its chat with the time it was read. On a
later day the model has no clock to compare that time with. For such a chat the answer prompt states the
time now and the age of each reading, in its last message, and the final frame carries the counts
from which the docs Pipe tells the reader. A chat without a reading gets neither.

The chat is client text. Only what the agent writes is read: the notice or ledger that opens an answer,
and the read lines and findings of a chat summary. A reading whose time is missing or not usable is of
unknown age, and nothing guesses one. The time zone is UTC and is said; the reader's is not known."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from rosetta.agent.chat_compact import READ_BEFORE, split_text
from rosetta.agent.earlier_reads import MAX_EARLIER_READS, SOURCE_WORDS
from rosetta.agent.live_state import ledger_target
from rosetta.agent.prompt_frames import observation_marker
from rosetta.agent.read_findings import UNSTATED, opening
from rosetta.agent.source_result import age_text, seconds_since, utc_now
from rosetta.ports import ChatMessage

HEADING: Final = (
    "It is now {now} (UTC; the reader's own time zone is not known). Earlier answers in this chat used "
    "these readings of live systems:"
)
READING: Final = "- {source} {target}: read at {at}, {age} old"
READING_NO_AGE: Final = "- {source} {target}: read at an unknown time, of unknown age"
UNNAMED: Final = "- {source}: a reading of unknown age"
MORE: Final = "- {count} more, read before these"
RULE: Final = (
    "Each may have changed since. When you use one, say how old it is, or that its age is not known, and "
    "never present it as today's state."
)

_AT: Final = r"acquired_at ([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)"
_LINE_AT: Final = re.compile(rf", {_AT}[,.]", re.ASCII)
# A summary's finding ends with the readings it came from: "(z/OS A.B.C(M), acquired_at ...; ...)", or with
# "time not known" in place of the time.
_FINDING: Final = re.compile(rf"(?:\(|; )(z/OS|Splunk|GitLab) ([^;\n]{{1,400}}?), (?:{_AT}|{UNSTATED})(?=[;)])", re.ASCII)
_BY_WORD: Final = {word: source for source, word in SOURCE_WORDS.items()}
_MARKERS: Final = {source: observation_marker(word.upper()) for source, word in SOURCE_WORDS.items()}


@dataclass(frozen=True, slots=True)
class Reading:
    """One reading at its latest statement; no `target`: the chat says only that there was one."""

    source: str
    target: str
    at: str | None
    age_s: int | None

    def line(self) -> str:
        source = SOURCE_WORDS[self.source]
        if not self.target:
            return UNNAMED.format(source=source)
        if self.age_s is None:
            return READING_NO_AGE.format(source=source, target=self.target)
        return READING.format(source=source, target=self.target, at=self.at, age=age_text(self.age_s))


@dataclass(frozen=True, slots=True)
class Readings:
    """A chat's readings, those of unknown age first, then the oldest first."""

    now: str
    readings: tuple[Reading, ...]

    def statement(self) -> str:
        """The answer prompt's entry; the newest are named."""
        shown = self.readings[-MAX_EARLIER_READS:]
        more = len(self.readings) - len(shown)
        return "\n".join([HEADING.format(now=self.now), *([MORE.format(count=more)] if more else []),
                          *(reading.line() for reading in shown), RULE])

    def fields(self) -> dict[str, Any]:
        """The final frame's counts: no name and no text."""
        ages = [r.age_s for r in self.readings if r.age_s is not None]
        used = {r.source for r in self.readings}
        return {"earlier_readings": {
            "sources": [source for source in SOURCE_WORDS if source in used],
            "count": len(self.readings), "unknown": len(self.readings) - len(ages),
            **({"oldest_s": max(ages), "newest_s": min(ages)} if ages else {})}}


def chat_readings(messages: Sequence[ChatMessage], summary: str | None, now: str | None = None) -> Readings | None:
    """The readings that the earlier messages of a chat and its summary hold; None when they hold
    none. Each target counts once, at its latest statement."""
    now = now or utc_now()
    answers = [m.content for m in messages if m.role == "assistant"]
    lines: list[str] = []
    found: dict[tuple[str, str], Reading] = {}

    def add(source: str, target: str, at: str | None) -> None:
        found[source, target] = Reading(source, target, at, seconds_since(at, now))

    if summary is not None:
        written, carried = split_text(summary)
        for word, target, at in _FINDING.findall(written):
            add(_BY_WORD[word], target, at or None)
        lines += carried.reads
    for answer in answers:
        lines += opening(answer)[0]
    for line in lines:
        for source, marker in _MARKERS.items():
            target, stated, _ = line.removeprefix(f"{marker} ").partition(": ")
            if line == READ_BEFORE.format(marker=marker):
                add(source, "", None)
            elif stated and line.startswith(marker):
                at = _LINE_AT.search(line)
                add(source, ledger_target(target), at[1] if at else None)
    held = [*answers, summary or ""]
    for source, marker in _MARKERS.items():
        # The chat says that this source was read, and no more: the answer itself is no longer there.
        if any(marker in text for text in held) and not any(source == known for known, _ in found):
            add(source, "", None)
    if not found:
        return None
    return Readings(now, tuple(sorted(found.values(), key=lambda r: (r.age_s is not None, -(r.age_s or 0)))))
