# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One call to a source (ADR-0003 decision 6; ADR-0017 D4, D7): what is asked (`SourceRead`), and what came
of it: the closed outcome words, whether the result is the whole of what was asked, and what the z/OS,
Splunk and GitLab observations have in common. Each source module keeps its own checks, texts and
ledger line."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, Self

from rosetta.agent.prompt_frames import (
    neutralize_frames,
    neutralized_cut,
    observation_begin,
    observation_end,
)
from rosetta.agent.user_message import conservative_tokens
from rosetta.zos_names import bare, on_system

DATA: Final = "data"  # of the connector's `structuredContent` (mcp/read_rows.py)
CUT_FOR: Final = "cut_for"  # in it, for this process alone: why it is a part


@dataclass(slots=True, eq=False)
class MadeFor:
    """For which tool of the site a read is made (ADR-0036): its name and version go into the audit, and what the read brought comes
    back as its source answered, since such a tool gets data and not the text that a prompt shows. `target` is the full name of a z/OS
    read where `shown` leaves out what the tool's program made up: for the audit alone, once z/OS has shown that it is there."""

    tool: str  # with its version
    brought: Mapping[str, Any] | None = None
    target: str = ""

    def found(self, asked: SourceRead) -> bool:
        """Whether the answer shows that what was asked for exists. A text can also say that nothing was read, or that no name fits."""
        data = (self.brought or {}).get(DATA)
        if not isinstance(data, Mapping):
            return True
        return "why" not in data and (bool(data.get("rows")) or not (asked.tool in ("dataset_list", "job_status") or "prefix" in asked.sent))


@dataclass(frozen=True, slots=True)
class SourceRead:
    """What a tool is asked for once its check let the arguments pass; only a check makes one, and nothing
    takes it apart again. `key` is the request as one text, by which a repeated one is known, `sent` the
    arguments its source gets, in this order, and `shown` what a log, a ledger or a prompt may call it, ""
    where that is nothing. `system` is the z/OS system it goes to, at a site with several, by its name in the
    systems file (rosetta/zos_systems.py) once a connector gets it. `further` marks a look that nobody asked for, on another system
    (agent/elsewhere.py) or for a name that nobody gave (`answer_tools.name_given`, and for a tool of the site `site_calls.stands`), of
    which that connector is told. `made_for` is set on a read of a tool of the site."""

    tool: str
    key: str
    sent: Mapping[str, Any] = field(default_factory=dict, compare=False)
    shown: str = field(default="", compare=False)
    system: str = field(default="", compare=False)
    further: bool = field(default=False, compare=False)
    made_for: MadeFor | None = field(default=None, compare=False)

    def on(self, system: str) -> SourceRead:
        """This request of a z/OS tool on a system, which its key and its name then carry, without an account."""
        name = bare(system)
        return replace(self, key=on_system(name, self.key), shown=on_system(name, self.shown), system=system)


type Outcome = Literal[
    "complete", "truncated", "not_found", "denied", "unavailable", "dry_run", "no_target"
]
# Why a result cannot support "none", "all" or a count: it was cut (at a row, byte or time limit, or
# to fit the prompt), the source said that it held part back or that finding nothing proves nothing,
# its latest data may be missing, or the call gave no answer.
type Shortfall = Literal[
    "row_limit", "byte_limit", "time_limit", "prompt_cut", "held_back", "no_proof", "late_data",
    "timed_out", "busy", "refused", "not_found", "failed", "not_made",
]
# A fixed table row of a source: a code's outcome and its fixed text.
type OutcomeText = tuple[Outcome, str]

_UTC_FORM: Final = "%Y-%m-%dT%H:%M:%SZ"
_CUTS: Final[Mapping[str | None, Shortfall]] = {
    "row_cap": "row_limit", "line_cap": "row_limit", "byte_cap": "byte_limit", "cut": "byte_limit",
    "time_cap": "time_limit",
    "dot_names": "held_back",  # a directory list of a server that may leave such names out (ADR-0035)
    "not_judged": "held_back",  # a line may hold what was looked for in a form that the search cannot see
    "program_object": "refused",  # the connector says why it does not read the program, and nothing of it (ADR-0030)
    "no_c": "refused",  # the connector says why there is no C of the program, or not yet (ADR-0034)
}
# The codes that say more than their outcome does.
_CODES: Final[Mapping[str, Shortfall]] = {
    "timeout": "timed_out", "busy": "busy", "rate_limited": "busy", "not_readable": "refused", "not_cataloged": "refused",
    "unauthorized": "refused", "upstream_refused": "refused", "logon_failed": "refused",
}
_NO_ANSWER: Final[Mapping[Outcome, Shortfall]] = {
    "not_found": "not_found", "denied": "refused", "unavailable": "failed",
    "dry_run": "not_made", "no_target": "not_made",
}


def shortfall(outcome: Outcome, code: str | None) -> Shortfall | None:
    """Why a result of `outcome` and `code` is not whole, None when it is. ValueError for an
    outcome outside the closed set, for a cut that does not say what cut it (or a cut's code on
    another outcome), and for a call without an answer that does not say why."""
    if (code in _CUTS) == (outcome == "truncated"):
        if outcome == "truncated":
            return _CUTS[code]
        if outcome == "complete":
            return None
        if outcome in _NO_ANSWER and code is not None:
            return _CODES.get(code, _NO_ANSWER[outcome])
    raise ValueError("a source result states a known outcome and what cut or stopped it")


def stated(texts: Mapping[str, OutcomeText], code: str) -> tuple[Outcome, str]:
    """The outcome and code a source states for `code`; one its table does not hold (another
    release's gateway or bridge) is a failed call."""
    known = code if code in texts else "upstream_error"
    return texts[known][0], known


def stated_cut(word: object) -> str:
    """The code of a cut that a source states as `word`; one that no table holds (another release's
    gateway or bridge) is still a cut, taken for one at a byte limit."""
    return word if isinstance(word, str) and word in _CUTS else "byte_cap"


def utc_now() -> str:
    """The acquisition time of an observation, UTC to the second."""
    return datetime.now(UTC).strftime(_UTC_FORM)


def seconds_since(at: str | None, now: str) -> int | None:
    """From an acquisition time to `now`, both as `utc_now` writes them. None, an unknown age, for a
    time that is missing, has another form or lies after `now`."""
    try:
        start, end = (datetime.strptime(text, _UTC_FORM).replace(tzinfo=UTC) for text in (at or "", now))
    except ValueError:
        return None
    return int((end - start).total_seconds()) if end >= start else None


def age_text(seconds: float) -> str:
    """An age as every prompt states it, in whole hours or days gone by."""
    hours = int(seconds // 3600)
    return "less than one hour" if hours < 1 else f"{hours} h" if hours < 72 else f"{hours // 24} days"


def screened(text: str) -> str:
    """Source text with one form of line end and no control or format character but the tab."""
    return "".join(
        ch for ch in text.replace("\r\n", "\n").replace("\r", "\n")
        if ch in ("\n", "\t") or unicodedata.category(ch) not in ("Cc", "Cf")
    )


def gateway_body(result: Mapping[str, Any]) -> tuple[dict[str, Any], str] | None:
    """The JSON object a gateway framed in its answer and the gateway's own lines after the
    frame, None when the answer does not hold one."""
    content = result.get("content")
    text = content[0].get("text") if isinstance(content, list) and content and isinstance(content[0], dict) else None
    if not isinstance(text, str):
        return None
    opening = text.find("<tool-output ")
    start = text.find("\n", opening) + 1 if opening >= 0 else 0
    end = text.rfind("\n</tool-output>")
    try:
        body = json.loads(text[start:end]) if 0 < start <= end else None
    except (ValueError, RecursionError):
        return None
    return (body, text[end:].strip()) if isinstance(body, dict) else None


class SourceResult:
    """The common part of one source call's observation, for the frozen dataclasses of the three
    source modules. A result that does not state a known outcome, or an incomplete one that does
    not say why, cannot be built."""

    __slots__ = ()

    source: ClassVar[str]
    # The source's frame name (`prompt_frames`), its cut line and its table of codes.
    _FRAME: ClassVar[str]
    _CUT_LINE: ClassVar[str]
    _TEXTS: ClassVar[Mapping[str, OutcomeText]]

    if TYPE_CHECKING:  # the fields every source's dataclass declares
        def __init__(self, **fields: Any) -> None: ...
        @property
        def target(self) -> str: ...
        @property
        def outcome(self) -> Outcome: ...
        @property
        def code(self) -> str | None: ...
        @property
        def acquired_at(self) -> str | None: ...
        @property
        def body(self) -> str: ...
        @property
        def byte_count(self) -> int: ...

    def __post_init__(self) -> None:
        shortfall(self.outcome, self.code)

    @classmethod
    def failed(cls, read: SourceRead, code: str, acquired_at: str | None = None) -> Self:
        """The result of a call that brought no text: its fixed outcome for `code`."""
        outcome, known = stated(cls._TEXTS, code)
        return cls(outcome=outcome, code=known, acquired_at=acquired_at, **cls._asked(read))

    @staticmethod
    def _asked(read: SourceRead) -> dict[str, Any]:
        """What a result states of its request."""
        return {"target": read.shown}

    def shortfall(self, omitted_chars: int = 0) -> Shortfall | None:
        """Why this result, with `omitted_chars` cut to fit a prompt, does not support "none",
        "all" or a count; None when it is the whole of what was asked."""
        return shortfall(self.outcome, self.code) or ("prompt_cut" if omitted_chars > 0 else None)

    @property
    def has_content(self) -> bool:
        """True when the call was answered (a search with rows or none), which then reaches the
        prompt."""
        return self.outcome in ("complete", "truncated")

    def final_outcome(self, omitted_chars: int = 0) -> Outcome:
        """The outcome once prompt fitting is known: a cut read is `truncated`."""
        return "truncated" if self.has_content and omitted_chars > 0 else self.outcome

    @property
    def _when(self) -> str:
        return f", acquired_at {self.acquired_at}" if self.acquired_at else ""

    @property
    def failure(self) -> str:
        """The fixed text of a call that brought nothing, the ledger's words wherever it is stated."""
        return self._TEXTS.get(self.code or "", self._TEXTS["upstream_error"])[1]

    # What a caller that shows only the relevant part of a read needs of its source
    # (agent/read_parts.py).
    @property
    def lead(self) -> str:
        """What stands inside the frame before the text."""
        return ""

    @property
    def records(self) -> range:
        """The numbers (from 1) of the lines that are each one record (a search's row, a member),
        never cut while they fit; empty for a text read line by line."""
        return range(0)

    @property
    def cuttable(self) -> bool:
        """Whether a part of the text may stand for it; the fixed lines of an empty search may not."""
        return True

    @property
    def keeps_end(self) -> bool:
        """Whether a cut keeps the end of the text and not its start."""
        return False

    @property
    def plain(self) -> str:
        """The text as its source wrote it, for the names it holds."""
        return self.body

    def number_at_source(self, line: str) -> int | None:
        """The number the source gives a line of the text, where the text states it."""
        return None

    def own_line(self, number: int, line: str, start: int) -> bool:
        """Whether line `number`, which begins at character `start` of the text, is the source's own
        and not one the agent, the bridge or a gateway wrote."""
        raise NotImplementedError

    @property
    def own_lines(self) -> list[str]:
        """The lines of the text that its source wrote (`own_line`). The others can repeat what the model asked for."""
        own, start = [], 0
        for number, line in enumerate(self.body.removesuffix("\n").split("\n"), 1):
            if self.own_line(number, line, start):
                own.append(line)
            start += len(line) + 1
        return own

    @property
    def own_text(self) -> str:
        """What the source wrote, as it wrote it: the only part of a read that may name a project
        (`answer_tools.NamingTexts`)."""
        return "\n".join(self.own_lines)

    def brought_text(self, omitted_chars: int = 0) -> bool:
        raise NotImplementedError

    def cut_block(self, safe: str, omitted_chars: int) -> str:
        """The block of a read shown in part: its header and frame around `safe`, neutralised
        text that starts with `lead`."""
        return f"{self._header(omitted_chars)}\n{self._framed(safe)}"

    def framed(self, safe: str) -> str:
        """The frame alone around neutralised text: what a planning prompt shows."""
        return self._framed(safe)

    def ledger_line(self, omitted_chars: int = 0) -> str:
        raise NotImplementedError

    def _frame_facts(self) -> str:
        raise NotImplementedError

    def _header(self, omitted_chars: int) -> str:
        raise NotImplementedError

    def _framed(self, safe: str) -> str:
        """The source's one closed frame around `safe`: text its caller neutralised
        (`prompt_frames.neutralize_frames`) once its parts were joined, so a lookalike of any
        prompt frame's delimiter is inert, not only of this frame's."""
        return (
            f"{observation_begin(self._FRAME)} ({self._frame_facts()}) ---\n"
            f"{safe}{'' if not safe or safe.endswith(chr(10)) else chr(10)}{observation_end(self._FRAME)}"
        )

    def _shorter(self, text: str, keep: int) -> str:
        """At most `keep` characters of `text`, at a line end when there is one."""
        newline = text.rfind("\n", 0, keep)
        return text[: newline if newline > 0 else keep]

    def _fitted(self, budget_tokens: int, escape: Callable[[str], str]) -> str:
        """The part of the text that fits `budget_tokens`, priced as the prompt carries it
        (neutralised) and cut in the source's own characters."""
        kept, budget = self.body, max(1, budget_tokens)
        while kept and (tokens := conservative_tokens(neutralize_frames(escape(kept)))) > budget:
            kept = self._shorter(kept, min(len(kept) - 1, max(1, int(len(kept) * budget / tokens * 0.95))))
        return kept

    def prompt_block(
        self, budget_tokens: int, escape: Callable[[str], str] = lambda text: text
    ) -> tuple[str, int]:
        """The delimited untrusted block and the characters cut to fit `budget_tokens`."""
        kept = self._fitted(budget_tokens, escape)
        omitted = len(self.body) - len(kept)
        if omitted:
            kept = kept.rstrip("\n") + "\n" + self._CUT_LINE
        return f"{self._header(omitted)}\n{self._framed(neutralize_frames(escape(self.lead + kept)))}", omitted

    def head_block(self, max_chars: int, escape: Callable[[str], str] = lambda text: text) -> str:
        """The same frame around at most `max_chars` of the text, cut at a line end with the
        visible marker: what a planning prompt shows of a read (ADR-0017 D2)."""
        def cut(limit: int) -> str:
            head = self.body[: max(0, limit - len(self.lead))]
            if len(head) < len(self.body):
                head = self._shorter(head, len(head)).rstrip("\n") + "\n" + self._CUT_LINE
            return escape(self.lead + head)

        return self._framed(neutralized_cut(cut, max_chars))

    def fields(self, omitted_chars: int = 0) -> dict[str, Any]:
        """One read as the response states it: ids, times and counts only."""
        outcome = self.final_outcome(omitted_chars)
        return {
            "target": self.target, "acquired_at": self.acquired_at, "observed_at": None,
            "outcome": outcome, "code": self.code, "truncated": outcome == "truncated",
            "bytes": self.byte_count,
        }


def nothing_read(results: Iterable[SourceResult]) -> str:
    """The answer prompt's statement of the calls among `results` that brought nothing, "" when
    every one was answered. Each is its own ledger line, so the model is told no more than the
    user reads: fixed words and a target of the source's grammar, never a source's text."""
    lines = [result.ledger_line() for result in results if not result.has_content]
    if not lines:
        return ""
    return neutralize_frames(
        f"Reads that brought nothing: {' '.join(lines)} They show nothing about the site: never take "
        "one as proof that something does not exist or did not happen.")
