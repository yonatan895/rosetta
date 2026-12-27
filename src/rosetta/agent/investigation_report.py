# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The report under an investigation's log: the verdict, each statement with the lines it stands on, the
other causes and what was not checked. Written by code; the model gave the statements and pointed at
notes, and every line shown is the one `Investigation` copied. Every word is in `investigation_texts`."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final

from rosetta.agent import investigation_texts as texts
from rosetta.agent.gitlab_tool import GitLabIssues, GitLabRows
from rosetta.agent.investigation import (
    OTHER,
    Claim,
    Finding,
    Investigation,
    Read,
    one_line,
    verdict_lines,
)
from rosetta.agent.investigation_log import shown, shown_name
from rosetta.agent.splunk_tool import SplunkObservation

LINE_CHARS: Final = 400
NOT_CHECKED_MAX: Final = 12
# What keeps a result that came whole from proving "none" or a count. It says nothing against the rows it
# has, and the ledger states it with the read.
_WHOLE: Final = frozenset({None, "no_proof", "late_data"})


def _code(text: str) -> str:
    """A copied line as a code span, which shows every character as it is."""
    line = one_line(text, LINE_CHARS)
    fence = "`" * (max((len(run) for run in re.findall("`+", line)), default=0) + 1)
    return f"{fence} {line} {fence}" if len(fence) > 1 else f"{fence}{line}{fence}"


def _claim(state: Investigation, claim: Claim, cites: Mapping[int, str]) -> list[str]:
    lines = [texts.CLAIM.format(text=shown(claim.text))]
    for note in (state.notes[number - 1] for number in claim.notes):
        read = state.read_of(note.read)
        assert read is not None
        at = read.observation.acquired_at
        lines.append(texts.CLAIM_LINE.format(
            line=_code(note.text), name=shown_name(read.name), at=state.at(note.read, note.line).words,
            when=texts.CLAIM_WHEN.format(time=at) if at else ""))
    return lines + [texts.CLAIM_PASSAGE.format(cite=shown(cites[number])) for number in claim.passages]


def _other(state: Investigation, letter: str, *, too_late: bool) -> str:
    speak_for, against = state.tally(letter)
    text = shown(state.causes[letter].text)
    if too_late:
        return texts.CAUSE_TOO_LATE.format(letter=letter, text=text)
    if against and not speak_for:
        note = next(note for note in state.notes if (note.letter, note.side) == (letter, "against"))
        read = state.read_of(note.read)
        assert read is not None
        return texts.CAUSE_AGAINST.format(letter=letter, text=text, name=shown_name(read.name), at=state.at(note.read, note.line).words)
    return texts.CAUSE_LEFT.format(letter=letter, text=text)


def _why(state: Investigation, read: Read) -> str:
    """Why a read counts as not checked, "" when it does not: in the ledger's words when it brought nothing."""
    seen = read.observation
    if not seen.has_content:
        return seen.failure
    if seen.shortfall() not in _WHOLE:
        return texts.NOT_CHECKED_BECAUSE["in_part"]
    if isinstance(seen, GitLabIssues) and not seen.rows:
        return seen.nothing
    if (isinstance(seen, SplunkObservation) and not seen.received) or (isinstance(seen, GitLabRows) and not seen.rows):
        return texts.NOT_CHECKED_BECAUSE["nothing_found"]
    return texts.NOT_CHECKED_BECAUSE["in_part"] if read.number in state.shown_in_part else ""


def _not_checked(state: Investigation, end: texts.End | None) -> list[str]:
    left: texts.NotChecked = "no_reads" if end == "reads_used" else "no_time" if end == "time" else "not_asked"
    named = [(read.name or read.planned.asked.tool, why) for read in state.reads if (why := _why(state, read))]
    named += [(name, texts.NOT_CHECKED_BECAUSE[left]) for name in state.unread]
    lines = [texts.NOT_CHECKED_NAME.format(name=shown_name(name), reason=why)
             for name, why in named[:NOT_CHECKED_MAX]]
    if len(named) > NOT_CHECKED_MAX:
        lines.append(texts.NOT_CHECKED_MORE.format(count=len(named) - NOT_CHECKED_MAX))
    return [texts.NOT_CHECKED, *lines] if lines else []


def report_text(
    state: Investigation, found: Finding, end: texts.End | None, ended: str, cites: Mapping[int, str]
) -> str:
    """`ended` is the sentence of `end` ("" for none); `cites` the citation of each excerpt number."""
    others = [letter for letter in state.causes if letter not in (OTHER, found.letter)]
    heading = texts.OTHER_CAUSES
    if found.verdict == "not_found":
        heading = texts.CAUSES_NOT_FOUND
        others[:0] = [] if found.letter is None else [found.letter]
    parts = [
        verdict_lines(state, found, shown), ended,
        "\n".join(line for claim in found.claims for line in _claim(state, claim, cites)),
        "\n".join([heading, *(
            _other(state, letter, too_late=letter == found.letter and "began_after" in found.reasons) for letter in others)])
        if others else "",
        "\n".join(_not_checked(state, end)), texts.GO_ON,
    ]
    return "\n\n".join(part for part in parts if part)
