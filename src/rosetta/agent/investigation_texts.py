# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Every word an investigation writes: its log, its verdict and what it tells the model about a
reply. PROPOSED BYTES, PENDING THE MAINTAINER, each on one line of its own.

The log is written and read back from the same templates (`investigation_log`), so a changed word
changes both. A log an earlier release wrote with other words is then no longer read as one."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final, Literal

type End = Literal["source_off", "too_much"]
type Verdict = Literal["supported", "likely", "not_found"]
type Reason = Literal[
    "statement_without_line", "line_against", "no_test", "other_fits", "order_unchecked", "began_after"
]

# --- the log ---
OTHER_CAUSE: Final = "something else"
LOG_TITLE: Final = "Investigation log, round {round}"
LOG_QUESTION: Final = "- Question: {text}"
LOG_UNDERSTOOD: Final = "- Understood: {text}"
LOG_CAUSE: Final = "- Cause {letter}: {text}"
LOG_DROPPED: Final = "- Cause {letter} dropped: {text}"
LOG_READ: Final = "{number}. {tool} {name}{where}:"
# A read of a source whose ledger names a read only once it brought text: before the result the tool
# alone, then the name beside the outcome, and no name when no text came back.
LOG_READ_UNNAMED: Final = "{number}. {tool}{where}:"
LOG_READ_NAMED_END: Final = "{marker} {name}: {outcome}{when}"
LOG_READ_WHERE: Final = " (named in read {read}, line {line})"
LOG_READ_END: Final = "{marker} {outcome}{when}"
LOG_READ_WHEN: Final = ", {time}"
LOG_NOTE: Final = "- Note {side} {letter}, read {read}, line {line}: {text}"
LOG_SO_FAR: Final = "- So far: {made} of {most} reads. {tallies}. Names not read yet: {unread}"
LOG_TALLY: Final = "{letter} {speak_for} for, {against} against"
LOG_NOT_READ: Final = "- Not read: {name}, named in {place}, line {line}"
LOG_PLACE_READ: Final = "read {read}"
# What a later round's log carries of the rounds before it.
LOG_READ_BEFORE: Final = "- Read before: {tool} {name}, {outcome}"
LOG_NOTED_BEFORE: Final = "- Noted before {side} {letter}, {name}, line {line}: {text}"

# --- why a round ended ---
ENDS: Final[Mapping[End, str]] = MappingProxyType({
    "source_off": "Stopped after {n} of {max} reads: {source} is switched off or may not be used now.",
    "too_much": "Stopped after {n} of {max} reads: the members hold more statements than one round follows.",
})

# --- the verdict ---
VERDICT_LINES: Final[Mapping[Verdict, str]] = MappingProxyType({
    "supported": "**Best supported by the checks:** {cause}",
    "likely": "**Likely:** {cause}",
    "not_found": "**Not found.** The lines that were read do not show the cause.",
})
SUPPORTED_MEANS: Final = "Every statement below has a line that was read in this round, one read could have ruled this cause out and did not, and the cause is not later than the failure. This is not a guarantee: read the lines yourself before you change anything."
NOT_SUPPORTED_BECAUSE: Final = "Not proven, because: {reasons}."
REASONS: Final[Mapping[Reason, str]] = MappingProxyType({
    "statement_without_line": "a statement has no line that was read",
    "line_against": "a line speaks against it",
    "no_test": "no read was made that could have ruled it out",
    "other_fits": "another cause still fits what was read",
    "order_unchecked": "the order in time was not checked",
    "began_after": "it began after the failure",
})

# --- told to the model once, in the prompt after the reply it is about ---
FAULT_REPLY: Final = "The reply was not one JSON object with the keys causes, notes and next."
FAULT_CAUSE: Final = "A cause was not taken: it needs a letter from A to Y and a short text, and at most {most} causes may be open."
FAULT_NOTE: Final = "A note was not taken: it needs a read and a line that were read in this round, a named cause, and for or against."
FAULT_NOTES_MANY: Final = "Only the first {most} notes of a reply are taken."
FAULT_READ: Final = "A read was not taken: it was not in the form asked for."
FAULT_READ_REFUSED: Final = "A read was refused: {why}."
FAULT_READ_AGAIN: Final = "A read was not taken: it was already made in this round."
FAULT_READS_MANY: Final = "Only the first {most} reads of a reply are taken."
FAULT_NO_READ: Final = 'The reply named no read that can be made. Name one, or write "report".'
