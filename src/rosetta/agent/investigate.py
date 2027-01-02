# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""An investigation on the answer path: a second stage beside tool research (ADR-0017, amendment
accepted 2026-12-24). Only with INVESTIGATION_READS above 0, for a tool-research turn whose message
starts with one of `investigation_texts.START_WORDS`, or is one of MORE_WORDS, alone or with a colon and
the user's own words, under an answer that opens with a log.

One loop of fixed shape: a planning call, its notes and causes, up to three reads one after another,
until the model has nothing left to ask or an end in `investigation_texts.ENDS`; then one call for the
verdict, whose word code decides (`Investigation.finding`), and a report code writes. Each read is an
ordinary read of tool research (`answer_tools.read_once`) with every check, audit line and permission
of one. The log goes to the chat as it happens and is all that a next round knows.

Whatever fails here costs the report and never the answer: the log is closed and the turn is answered
as a tool-research turn is, from the reads made so far, in the time the answer reserve keeps for it."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, cast

from opentelemetry import trace

from rosetta.agent import investigation_log as log_text
from rosetta.agent import investigation_texts as texts
from rosetta.agent.answer import EvidenceEntry
from rosetta.agent.answer_research import (
    StepNotes,
    _planning_prompt_fits_sync,
    _reply_text,
    normalize_query,
    packed_room,
    screen_followup_query,
)
from rosetta.agent.answer_tools import (
    LIVE_READS_MAX,
    PLAN_EXCERPT_CHARS,
    PLAN_LABEL_CHARS,
    PLAN_MAX_EXCERPTS,
    SOURCE_TOOLS,
    SOURCES,
    ZOS_READS_MAX,
    Action,
    InFlight,
    ManualsSearch,
    NamingTexts,
    ToolLedger,
    ToolStopReason,
    _Admitted,
    _neutralize,
    _usable_hits,
    as_search,
    dataset_named,
    datasets_named,
    gitlab_search_refused,
    held_text,
    job_named,
    path_named,
    project_named,
    read_once,
    systems_said,
    systems_section,
    time_before_reserve,
    validated_read,
)
from rosetta.agent.elsewhere import asked_on, logon_refused, looks, missed
from rosetta.agent.follow import LISTING_TOOL, READS_MAX, Limits, follow_there, site_of, taken
from rosetta.agent.follow import OFFER as FOLLOW_OFFER
from rosetta.agent.follow import TOOL as FOLLOW_TOOL
from rosetta.agent.gitlab_tool import LIST_PROJECTS, GitLabRows
from rosetta.agent.investigation import Investigation, Place, Planned, Read, Search, Taken, one_line
from rosetta.agent.investigation_report import report_text
from rosetta.agent.live_state import NAME_REFUSED, ZosObservation
from rosetta.agent.member_references import Reference
from rosetta.agent.prompt_frames import (
    EXCERPTS_DATA,
    NOTES_CLOSE,
    NOTES_OPEN,
    data_close,
    data_open,
    neutralize_frames,
    neutralize_notes,
)
from rosetta.agent.read_parts import TurnReads, looked_for, relevant_part, source_line
from rosetta.agent.source_result import SourceRead, utc_now
from rosetta.agent.splunk_explore import TOOL as SPLUNK_EXPLORE
from rosetta.agent.splunk_explore import offered as explore_offered
from rosetta.agent.splunk_lines import SiteLines
from rosetta.agent.splunk_tool import TOOL as SPLUNK_TOOL
from rosetta.agent.splunk_tool import SplunkOffer
from rosetta.agent.tool_guidance import Guidance
from rosetta.agent.tools import DATASET_TOOLS, Observation, tools_for
from rosetta.agent.turn_record import model_kind, note_stop, tool_call
from rosetta.config import Settings
from rosetta.logs import error_type
from rosetta.ports import ChatMessage, TokenUsage
from rosetta.retrieve.query import NeighbourHit, SearchHit
from rosetta.retrieve.screen import screen_query
from rosetta.tool_names import FILE_TOOLS, JOB_TOOLS
from rosetta.zos_lines import NOT_IN_CODE_PAGE
from rosetta.zos_names import split_system
from rosetta.zos_systems import TurnSystems

if TYPE_CHECKING:
    from rosetta.agent.answer_core import AnswerCoreDeps
    from rosetta.agent.core_ports import RetrievalResult

logger = logging.getLogger(__name__)

# Model calls of one round, the verdict's included, and how often in a row a round takes what brings
# nothing before it ends. The reads are bounded by INVESTIGATION_READS and by each source's own limits.
MODEL_CALLS_MAX: Final = 20
QUIET_STEPS_MAX: Final = 2
UNUSABLE_MAX: Final = 2
REFUSED_NAMES_MAX: Final = 2
BUSY_MAX: Final = 2
# The verdict's call is made in the time kept for the answer, whose place it takes, and gets this part
# of it: the rest is left for the ordinary answer when the call brings no verdict.
VERDICT_PART: Final = 0.25
# Characters of each new text a step may show, tried in this order until the prompt fits.
TEXT_CHARS: Final = (40_000, 20_000, 10_000, 4_000, 1_500)
# From this size on only the newest notes keep their copied line, and the tools' lines are short.
SHORT_FROM_CHARS: Final = 4_000
NOTES_WHOLE: Final = 30
COPIED_CHARS: Final = 400
UNREAD_SHOWN: Final = 60

_OFF: Final = frozenset({"names_held", "unauthorized", "tls_error", "not_configured", "dry_run"})
_BUSY: Final = frozenset({"busy", "rate_limited", "timeout"})
# What the ledger of a turn that is answered in the ordinary way says of a round's end.
_STOPS: Final[Mapping[texts.End, ToolStopReason]] = MappingProxyType({
    "reads_used": "source_call_limit", "time": "stage_budget", "steps": "step_limit",
    "unusable": "malformed_reply", "window": "prompt_budget"})

_WORDS: Final = re.compile(r"\s*([^\W\d_]+)(?![\w-])([\s:,.!-]*)(.*)", re.DOTALL)


@dataclass(frozen=True)
class Start:
    """A turn that is a round: its state, the user's own words for it, and the messages the turn is
    searched and answered with, the newest one the question itself."""

    state: Investigation
    asked: str = field(repr=False)
    wishes: str = field(repr=False)
    messages: list[ChatMessage] = field(repr=False)


def start_of(messages: Sequence[ChatMessage], before: Sequence[ChatMessage]) -> Start | None:
    """The round the newest message asks for, None for an ordinary question. `before` is the chat as
    the client sent it, where the last answer still opens with its log."""
    found = _WORDS.fullmatch(messages[-1].content) if messages else None
    if found is None:
        return None
    word, mark, rest = found[1].casefold(), found[2].strip(), found[3].strip()
    if word in texts.START_WORDS and rest:
        state, asked, wishes = Investigation(rest), rest, ""
    elif word in texts.MORE_WORDS and (not rest or mark.startswith(":")) and len(before) > 1 and before[-2].role == "assistant":
        earlier = log_text.read_log(before[-2].content)
        if earlier is None:
            return None
        state, asked, wishes = earlier, earlier.question, rest
    else:
        return None
    newest = messages[-1].model_copy(update={"content": "\n\n".join(filter(None, (asked, wishes)))})
    return Start(state, asked, wishes, [*messages[:-1], newest])


@dataclass(frozen=True)
class Report:
    """What answers a round that came to a verdict, in place of a model's answer."""

    text: str = field(repr=False)
    cited: tuple[SearchHit, ...]  # the manual excerpts its statements name
    given: tuple[EvidenceEntry, ...]  # those the verdict's prompt held, with how much of each
    usage: TokenUsage


async def run_investigation(
    start: Start, *, emit: Callable[[str], None], searched: Sequence[str], hits: Sequence[SearchHit],
    step0: ZosObservation | None, catalogue: Sequence[str],
    read: Callable[[SourceRead, int, float], Awaitable[Observation]],
    search: Callable[[str, int], Awaitable[RetrievalResult]], deps: AnswerCoreDeps,
    parent_span: trace.Span | None = None, deadline_left: Callable[[], float | None] = lambda: None,
    on_step: Callable[[str, str], None] | None = None, splunk_offers: Sequence[SplunkOffer] = (),
    gitlab_schemas: Mapping[str, Mapping[str, Any]] | None = None, in_flight: InFlight | None = None,
    said: Sequence[str] = (), systems: TurnSystems | None = None,
) -> tuple[ToolLedger, Report | None]:
    """One round. `emit` gets the log's text as it happens; the rest is `run_tool_research`'s. Without
    a report the ledger is answered from as a tool-research turn's is."""
    if any(screen_query(text, settings=deps.settings) == "trap" for text in searched):
        return ToolLedger(() if step0 is None else (step0,), "trap_query", 0), None
    if systems is not None:
        start.state.leave_out(systems.several_accounts)  # as earlier reads: the log does not say the account
    one = _Round(start, emit, searched, hits, catalogue, read, search, deps, deadline_left, on_step,
                 splunk_offers, gitlab_schemas, in_flight, said, systems)
    report: Report | None = None
    word = "failed"
    try:
        one.open(step0)
        if step0 is not None:
            await one.look_on_from(step0)
        await one.run()
        report, word = await one.verdict()
    except Exception as exc:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
        logger.warning("investigation failed (%s)", error_type(exc))
    ledger = one.ledger(word)
    one.close(ledger, report)
    note_stop(ledger.stop_reason)
    if parent_span is not None:
        parent_span.set_attributes(ledger.span_attributes())
    return ledger, report


class _Round:
    def __init__(
        self, start: Start, emit: Callable[[str], None], searched: Sequence[str], hits: Sequence[SearchHit],
        catalogue: Sequence[str], read: Callable[[SourceRead, int, float], Awaitable[Observation]],
        search: Callable[[str, int], Awaitable[RetrievalResult]], deps: AnswerCoreDeps,
        deadline_left: Callable[[], float | None], on_step: Callable[[str, str], None] | None,
        splunk_offers: Sequence[SplunkOffer], gitlab_schemas: Mapping[str, Mapping[str, Any]] | None,
        in_flight: InFlight | None, said: Sequence[str], systems: TurnSystems | None = None,
    ) -> None:
        self.start, self.state, self.emit = start, start.state, emit
        self.searched, self.said, self.catalogue, self.deps = tuple(searched), tuple(said), tuple(catalogue), deps
        self.settings: Settings = deps.settings
        self._read_source, self._search_manuals = read, search
        self.deadline_left, self.in_flight = deadline_left, in_flight
        self.splunk_offers, self.gitlab_schemas = splunk_offers, gitlab_schemas
        self.systems, self.tools = systems, tools_for(self.settings, systems)
        self.steps = StepNotes(on_step)
        # The site's switch bounds the round; a source's own limit bounds its part of it. The z/OS
        # one is this stage's: TOOL_RESEARCH_MAX_ZOS_CALLS is the size of an ordinary question.
        self.limits = {source: lane.most(self.settings) for source, lane in SOURCES.items()} | {"zos": ZOS_READS_MAX}
        self.live = {SOURCE_TOOLS[tool] for tool in catalogue} - {"manuals"}
        self.most = min(self.settings.investigation_reads, LIVE_READS_MAX, sum(self.limits[one] for one in self.live))
        self.calls: Counter[str] = Counter()
        self.held: list[SearchHit] = _usable_hits(hits)
        self.retrieved = sum(1 for hit in hits if not isinstance(hit, NeighbourHit))
        self.seen = {hit.chunk_id for hit in hits}
        self.added: list[SearchHit] = []
        self.made_searches: list[ManualsSearch] = []
        self.searched_keys = {normalize_query(text) for text in searched}
        self.search_timings: Counter[str] = Counter()
        self.passages: dict[int, SearchHit] = {}  # by the number the last prompt gave each
        self.guide = Guidance(self.settings, catalogue, searched, splunk_offers, 1, said, systems) \
            if self.settings.tool_research_guidance_enabled else None
        self.site_lines = SiteLines(splunk_offers)
        self.may_follow = self.settings.tool_research_follow_enabled and FOLLOW_TOOL in catalogue
        self.with_members: set[str] = set()  # members the reply in hand asks for with those they use
        self.look_on: set[str] = set()  # reads of which what is not found is looked for on the other systems (agent/elsewhere.py)
        self.followed_names: list[str] = []
        self.newest: list[Read] = []  # the texts the next prompt shows
        self.faults: tuple[str, ...] = ()
        self.end: texts.End | None = None
        self.end_source = "zos"
        self.model_calls = self.quiet = self.unusable = self.refused = 0
        self.busy: Counter[str] = Counter()
        self.off: set[str] = set()
        self.libraries: set[str] = set()  # libraries that gave something, so that a miss there is no refusal
        self.usage = TokenUsage()
        self.opened = self.mid_line = False

    # --- the log ---

    def open(self, step0: ZosObservation | None) -> None:
        wishes = self.start.wishes
        self.emit(log_text.open_log(self.state, (texts.UNDERSTOOD_WISHES if wishes else texts.UNDERSTOOD).format(
            reads=self.most, wishes=wishes)))
        self.opened = True
        if step0 is not None:
            # The read of the data set the question itself names, made before any planning.
            system, name = split_system(step0.target)
            planned = Planned(SourceRead(step0.tool, step0.target, {"dataset": name}, step0.target, system))
            self.calls["zos"] += 1
            self.look_on |= {planned.asked.key} if self.systems is not None and self.systems.may_lie_elsewhere else set()
            self.emit(log_text.read_start(self.state.next_number, planned))
            self._take_in(planned, step0)

    def close(self, ledger: ToolLedger, report: Report | None) -> None:
        """The end of the log: with a report the ledger every answer opens with, folded away under the
        log's lines; without one the reason, and the ordinary answer brings its own ledger."""
        if not self.opened:
            return
        text = "\n" if self.mid_line else ""
        if report is None:
            quiet = self.state.round > 1 and not self.state.notes and not self.state.round_before_noted
            for sentence in filter(None, (self.sentence(), texts.NOTHING_NEW_TWICE if quiet else "")):
                text += texts.LOG_END.format(end=sentence) + "\n"
        elif listed := ledger.text(supplied={entry.chunk_id for entry in report.given}):
            text += f"\n{listed}\n"
        self.emit(text + log_text.LOG_CLOSE + "\n")

    def sentence(self) -> str:
        return "" if self.end is None else texts.ENDS[self.end].format(
            n=len(self.state.reads), max=self.most, source=texts.SOURCE_NAMES[self.end_source])

    # --- the loop ---

    async def run(self) -> None:
        """Steps until the model has nothing left to ask or `end` says why no more is read. The texts of
        the last reads get one more step, for their notes alone, when the end leaves the time for it."""
        while True:
            last = self.end is not None
            if last and not any(read.observation.has_content for read in self.newest):
                return
            left = self._left()
            if left <= 0 or self.model_calls >= MODEL_CALLS_MAX - 1:
                self.end = self.end or ("time" if left <= 0 else "steps")
                return
            messages = await self._fitting(partial(self._step_messages, last=last), left)
            if messages is None:
                self.end = self.end or ("time" if self._left() <= 0 else "window")
                return
            reply = await self._ask(messages, self._left())
            shown, self.with_members = self.newest, set()
            step = Taken(False) if reply is None else self.state.take(
                reply, source_line, self._validate, again=lambda read: read.key in self.with_members)
            self.emit(log_text.cause_lines(self.state, step.causes) + "".join(log_text.note_line(self.state, note) for note in step.notes))
            self.faults = step.faults
            if last:
                return
            if not step.usable:
                self.unusable += 1
                if self.unusable >= UNUSABLE_MAX:
                    self.end = "unusable"
                    return
                continue
            self.unusable = 0
            if step.notes or step.done:
                self.quiet = 0
            elif shown:
                self.quiet += 1
            if step.done:
                return
            if self.quiet >= QUIET_STEPS_MAX:
                self.end = "nothing_new"
                return
            await self._make(step.reads)

    def _left(self) -> float:
        """Seconds a step may still take. The operation deadline and the answer reserve bound a round;
        TOOL_RESEARCH_STAGE_BUDGET_S is the size of an ordinary question's stage."""
        left = time_before_reserve(self.settings, self.deadline_left)
        return self.settings.tool_research_stage_budget_s if left is None else left

    async def _fitting(self, written: Callable[[int], list[ChatMessage]], left: float) -> list[ChatMessage] | None:
        """The prompt with as much of each text as the window holds; None when none fits in time."""
        effort = self.settings.tool_research_plan_effort_resolved()
        try:
            async with asyncio.timeout(left):
                for chars in TEXT_CHARS:
                    messages = await asyncio.to_thread(written, chars)
                    if await asyncio.to_thread(_planning_prompt_fits_sync, messages, self.settings,
                                               self.deps.tokenizer, effort, self.settings.tool_research_plan_max_tokens):
                        return messages
        except TimeoutError:
            pass
        return None

    async def _ask(self, messages: list[ChatMessage], left: float) -> str | None:
        """One model call; None when it failed, which counts as a reply that cannot be used."""
        self.model_calls += 1
        self.steps.started("planning")
        try:
            async with asyncio.timeout(max(0.0, left)):
                with model_kind("tool_planning"):
                    reply = await self.deps.llm.chat(
                        messages, reasoning_effort=self.settings.tool_research_plan_effort_resolved(),
                        temperature=0.0, max_tokens=self.settings.tool_research_plan_max_tokens)
        except Exception as exc:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            logger.warning("investigation model call failed (%s)", error_type(exc))
            return None
        finally:
            self.steps.ended()
        self.usage = reply.usage
        return _reply_text(reply)

    # --- what a reply may ask for ---

    def _refused_call(self, tool: str) -> bool:
        """Whether `tool` has no further call in this round."""
        source = SOURCE_TOOLS[tool]
        if self.end is not None or self._is_off(source) or self.calls[source] >= self.limits[source]:
            return True
        return SOURCES[source].lane == "search" and self._room() <= 0

    def _is_off(self, source: str) -> bool:
        """Whether a source gives nothing more in this round: at a site with several z/OS connectors, when
        each one of the turn's systems is off, or when it is not known which system is meant."""
        turn = self.systems
        if source != "zos" or turn is None:
            return source in self.off
        return turn.lanes() <= self.off and bool(turn.systems or turn.wanted)

    def _lane(self, asked: SourceRead) -> str:
        """What a read's faults count under: its connector at a site with several, else its source."""
        source = SOURCE_TOOLS[asked.tool]
        return self.systems.lane(asked.system) if source == "zos" and self.systems is not None else source

    def _room(self) -> int:
        return packed_room(self.settings.research_max_packed_excerpts, self.retrieved, len(self.added))

    def _naming(self) -> list[str]:
        """Every text whose names count as named, besides the question: what was read, the excerpts, the
        site's own names, the names code followed and those the chat's log holds."""
        state = self.state
        return [
            *held_text((*self.searched, self.start.asked, self.start.wishes), [*self.passages.values(), *self.held],
                       [cast(Observation, read.observation) for read in state.reads]),
            self.guide.given(self._observations()) if self.guide is not None else "",
            *self.followed_names, *state.unread,
            *(read.name for read in state.read_before), *(note.name for note in state.noted_before),
        ]

    def _naming_projects(self) -> NamingTexts:
        state, jobs = self.state, self._naming_jobs()
        return replace(
            jobs, sources=[*held_text((), [*self.passages.values(), *self.held], ()), *jobs.sources],
            read_before=[*(one.name for one in state.read_before), *(one.name for one in state.noted_before)])

    def _naming_jobs(self) -> NamingTexts:
        """Without the passages: a manual's job names are its examples. A job that an earlier round read had to be named for it."""
        made = self._observations()
        return NamingTexts(
            (*(self.said or self.searched), self.start.asked, self.start.wishes),
            [*(one.own_text for one in made), *(one.name for one in self.state.read_before if one.tool in JOB_TOOLS)],
            self.guide.map_section(made) if self.guide is not None else "")

    def _observations(self) -> list[Observation]:
        return [cast(Observation, read.observation) for read in self.state.reads]

    def _validate(self, action: Action) -> SourceRead | str:
        """The read a reply names as it may be made, or why not: the checks of tool research, and no
        call past a limit."""
        members = False
        if self.may_follow and action.tool == FOLLOW_TOOL:
            args, members = taken(action.args)
            action = replace(action, args=args)
        system, look_on = "", False
        if self.systems is not None and SOURCE_TOOLS.get(action.tool or "") == "zos" and action.tool in self.catalogue:
            self.systems.wanted = True
            there, look_on = asked_on(self.systems, action.tool, action.args, self._observations())
            if there is None:
                return "invalid_arguments" if self.systems.systems else "system_not_known"
            action, system = replace(action, args=there[0]), there[1]
            if self.systems.lane(system) in self.off:
                return texts.REFUSED_NO_CALL
        naming = self._naming()
        if self.guide is not None:
            made = self._observations()
            action, unplaced = self.guide.placed(
                action, {SourceRead(one.tool, one.target, shown=one.target) for one in made}, made,
                [*self.searched, *(one.plain for one in made)], naming, dataset_named, system)
            if unplaced:
                return "invalid_arguments"
        checked = validated_read(action, self.catalogue, self.splunk_offers, self.gitlab_schemas, self.tools)
        if isinstance(checked, str):
            meant = as_search(action, self.splunk_offers)
            if meant.tool == SPLUNK_TOOL and checked == "invalid_arguments":
                self.site_lines.brings_back(meant.args)
            return checked
        tool = checked.tool
        if self._refused_call(tool):
            return texts.REFUSED_NO_CALL
        if SOURCES[SOURCE_TOOLS[tool]].lane == "search":
            return screen_followup_query(checked.key, self.searched_keys, self.settings) or checked
        if unfit := gitlab_search_refused(checked, self.settings):
            return unfit
        if LIST_PROJECTS in self.catalogue and "project" in checked.sent and not project_named(checked, self._naming_projects()):
            return texts.REFUSED_UNNAMED
        if (tool in JOB_TOOLS and not job_named(checked, naming, self._naming_jobs())) or (
                tool in DATASET_TOOLS and self.settings.zos_names_unlisted("datasets")
                and not datasets_named(checked, naming)) or (tool in FILE_TOOLS and not path_named(checked, naming)):
            return texts.REFUSED_UNNAMED
        checked = checked.on(system)
        if members:
            self.with_members.add(checked.key)
        if look_on:
            self.look_on.add(checked.key)
        return checked

    # --- the reads of a step ---

    async def _make(self, reads: Sequence[Planned]) -> None:
        self.newest = []
        for planned in reads:
            if self.end is None and self._left() <= 0:
                self.end = "time"
            if self.end is not None:
                break
            asked = planned.asked
            if self._refused_call(asked.tool) or self._lane(asked) in self.off:
                continue
            if SOURCES[SOURCE_TOOLS[asked.tool]].lane == "search":
                await self._search(asked.key)
            elif asked.key in self.with_members and len(reads) == 1:
                await self._read_with_members(planned)
            else:
                unread = self.state.unread.get(asked.key)
                await self._look_on(asked, await self._read(
                    planned, None if unread is None or unread.read is None else (unread.read, unread.at)))
        self.emit(log_text.so_far_line(self.state, self.most))

    async def look_on_from(self, step0: ZosObservation) -> None:
        await self._look_on(self.state.reads[-1].planned.asked, step0)

    async def _look_on(self, asked: SourceRead, made: Observation) -> SourceRead | None:
        """Look for what a read did not find once on each other connector, each look a read of this round with a line of its own; the
        first that has it."""
        if self.systems is None or asked.key not in self.look_on or not missed(made):
            return None
        found = None
        for one in looks(self.systems, self.guide, [asked], [read.planned.asked for read in self.state.reads], self._observations()):
            if self.end is None and self._left() <= 0:
                self.end = "time"
            if self.end is not None or self._refused_call(one.tool) or logon_refused(self._observations()):
                break
            if self._lane(one) not in self.off and (there := await self._read(Planned(one))).has_content and not missed(there):
                found = found or one
        if found is None:
            self._count_refused(asked, made)
            if self.end is None and self.refused >= REFUSED_NAMES_MAX:
                self.end, self.end_source = "refused_names", "zos"
        return found

    def _count_refused(self, asked: SourceRead, made: Observation) -> None:
        self.refused += made.code in NAME_REFUSED and asked.shown.partition("(")[0] not in self.libraries

    async def _read(self, planned: Planned, named_in: tuple[int, Place] | None = None) -> Observation:
        asked, source = planned.asked, SOURCE_TOOLS[planned.asked.tool]
        self.calls[source] += 1
        # In two pieces, so that the name is seen while the read runs: the docs Pipe holds the last one.
        self.mid_line = True
        self.emit(log_text.read_start(self.state.next_number, planned, named_in).rstrip(" "))
        self.emit(" ")
        self.steps.started("read")
        observation = await read_once(
            self._read_source, _Admitted(asked, self.calls[source],
                                         self._lane(asked) if self.systems is not None and source == "zos" else ""), self.state.step,
            self.settings, self.deadline_left, self.in_flight, on_end=self.steps.ended)
        self._take_in(planned, observation, named_in)
        return observation

    def _take_in(self, planned: Planned, observation: Observation, named_in: tuple[int, Place] | None = None) -> None:
        """A made read's place in the round, the rest of its line in the log and the end it may bring."""
        self.state.add_read(planned, observation, named_in=named_in)
        self.newest.append(self.state.reads[-1])
        self.emit(log_text.read_end(observation))
        self.mid_line = False
        source, code = observation.source, observation.code
        if observation.has_content:
            self.libraries.add(planned.asked.shown.partition("(")[0])
        if not planned.asked.further and planned.asked.key not in self.look_on:  # else it counts once none has it (`_look_on`)
            self._count_refused(planned.asked, observation)
        self.calls[source] -= code == NOT_IN_CODE_PAGE  # refused before z/OS was asked
        lane = self._lane(planned.asked)
        self.busy[lane] = self.busy[lane] + 1 if code in _BUSY else 0
        # Of several z/OS connectors a fault turns off its own alone, and ends the round with the last.
        several = self.systems is not None and source == "zos"
        if code in _OFF or several and (code == "logon_failed" or self.busy[lane] >= BUSY_MAX):
            self.off.add(lane)
        others = several and not self._is_off(source)
        end: texts.End | None = None
        if code == "logon_failed" and not others:
            end = "logon"
        elif self.refused >= REFUSED_NAMES_MAX:
            end = "refused_names"
        elif self.busy[lane] >= BUSY_MAX and not others:
            end = "busy"
        elif len(self.state.reads) >= self.most:
            end = "reads_used"
        elif not any(not self._is_off(one) and self.calls[one] < self.limits[one] for one in self.live):
            end = "source_off"
        if self.end is None and end is not None:
            self.end, self.end_source = end, source

    async def _read_with_members(self, planned: Planned) -> None:
        """A member with the members it uses (TOOL_RESEARCH_FOLLOW_ENABLED), each a read of this round
        with a line of its own; the names that were not reached stay for a later step."""
        state, root, places = self.state, planned.asked, dict[str, tuple[int, Place]]()

        def about(target: str, reference: Reference) -> None:
            if (place := state.place(reference.found_in, reference.line)) is not None:
                places[target] = place

        async def one_read(asked: SourceRead) -> ZosObservation:
            return cast(ZosObservation, await self._read(planned if asked == root else Planned(asked), places.get(asked.key)))

        self.may_follow = False  # once a round, as the offer says
        guide = self.guide
        followed = await follow_there(
            root, one_read, on_read=about,
            held=[one for one in self._observations() if isinstance(one, ZosObservation)],
            more_time=lambda: self.end is None and self._left() > 0,
            site=lambda: site_of(*(guide.site_on(root.key) if guide is not None else (None, ())), root.sent["dataset"]),
            limits=Limits(min(READS_MAX, self.most - len(state.reads), self.limits["zos"] - self.calls["zos"])),
            list_first=LISTING_TOOL in self.catalogue and self.settings.zos_names_unlisted("datasets"))
        if not followed.root_read and followed.observations and (there := await self._look_on(root, followed.observations[0])):
            await self._read_with_members(Planned(there))  # the look has read the member itself
            return
        self.followed_names.append(followed.names())
        self.emit("".join(map(log_text.unread_line, state.not_reached(followed.entries))))

    async def _search(self, query: str) -> None:
        """One search of the manuals by the turn's own retrieval. It is counted apart from the reads."""
        self.calls["manuals"] += 1
        self.searched_keys.add(normalize_query(query))
        self.mid_line = True
        self.emit(log_text.read_start(self.state.next_number, Planned(SourceRead("manuals_search", ""))).rstrip(" "))
        self.emit(" ")
        self.steps.started("search")
        found: RetrievalResult | None = None
        timed_out = False
        with tool_call("manuals_search", step=self.state.step) as recorded:
            try:
                async with asyncio.timeout(max(0.0, self._left())):
                    found = await self._search_manuals(query, self.state.step)
            except Exception as exc:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
                timed_out = isinstance(exc, TimeoutError)
                recorded.set(outcome="timeout" if timed_out else "error")
            new = [] if found is None else [hit for hit in found.hits if hit.chunk_id not in self.seen][: self._room()]
            if found is not None:
                recorded.found(found, new_items=len(new))
        self.steps.ended()
        self.seen.update(hit.chunk_id for hit in new)
        self.added += new
        self.held += _usable_hits(new)
        self.search_timings.update(found.timings if found is not None else {})
        self.made_searches.append(ManualsSearch(
            len(self.state.reads), "unavailable" if found is None else "complete",
            0 if found is None else len(found.hits), len(new), failed=found is None and not timed_out))
        self.state.add_search(None if found is None else len(found.hits))
        self.emit(log_text.search_end(None if found is None else len(found.hits), utc_now()))
        self.mid_line = False
        self.quiet = 0 if new else self.quiet

    # --- the prompts ---

    def _step_messages(self, chars: int, *, last: bool) -> list[ChatMessage]:
        state, guide = self.state, self.guide
        short = chars <= SHORT_FROM_CHARS
        made = self._observations()
        offered = [] if last else [tool for tool in self.catalogue if not self._refused_call(tool)]
        site_map = guide.map_section(made) if guide is not None else ""
        sections = [texts.ASK_QUESTION.format(text=_neutralize(self.start.asked))]
        if self.start.wishes:
            sections.append(texts.ASK_WISHES.format(text=_neutralize(self.start.wishes)))
        sections.append(site_map)
        sections.append(guide.kinds_section() if guide is not None and any(tool in DATASET_TOOLS for tool in offered) else "")
        if offered:
            sections.append("\n".join([texts.ASK_TOOLS, *(self._tool_line(tool, short) for tool in offered)]))
            sections.append(FOLLOW_OFFER if self.may_follow and FOLLOW_TOOL in offered else "")
            sections.append(systems_section(self.systems) if any(SOURCE_TOOLS[tool] == "zos" for tool in offered) else "")
            sections.append(self.site_lines.section(made, offered))
            sections.append(guide.names_section(made) if guide is not None and not site_map else "")
        sections += [self._causes(), self._before(), self._reads_made(), self._unread(), self._excerpts()]
        worth = looked_for((self.start.asked, *(cause.text for cause in state.causes.values())), (),
                           [text for note in state.notes for text in (note.why, note.text)])
        for read in self.newest:
            sections.append(self._text(read, worth, chars))
        notes = self._notes(short)
        if self.faults:
            sections.append("\n".join([texts.ASK_FAULTS, *(f"- {_neutralize(fault)}" for fault in self.faults)]))
        sections.append(texts.ASK_LAST if last else texts.ASK_LEFT.format(left=self.most - len(state.reads)))
        return _messages(texts.STEP_PROMPT, sections, notes)

    def _verdict_messages(self, chars: int) -> list[ChatMessage]:
        return _messages(texts.VERDICT_PROMPT, [
            texts.ASK_QUESTION.format(text=_neutralize(self.start.asked[:chars])), self._causes(), self._excerpts(),
            texts.ASK_VERDICT], self._notes(chars <= SHORT_FROM_CHARS))

    def _tool_line(self, tool: str, short: bool) -> str:
        if tool == SPLUNK_EXPLORE and (explore := explore_offered(self.splunk_offers)) is not None:
            return explore.short_line() if short else explore.line()
        if tool != SPLUNK_TOOL:
            return self.tools[tool].line
        # The usual form of the templates, or the shortest that still names every one of them.
        forms = self.site_lines.forms(self.searched, self._observations())
        at = max(at for at, form in enumerate(forms) if len(form.offers) == len(forms[0].offers)) if short else 0
        self.site_lines.sent(at)
        return forms[at].line()

    def _causes(self) -> str:
        lines = [texts.ASK_CAUSES]
        for letter, cause in self.state.causes.items():
            speak_for, against = self.state.tally(letter)
            lines.append(texts.ASK_CAUSE.format(
                letter=letter, text=cause.text, speak_for=speak_for, against=against,
                expect=texts.ASK_EXPECT.format(text=cause.expect) if cause.expect else "",
                dropped=texts.ASK_DROPPED.format(text=cause.dropped) if cause.dropped else ""))
        return "\n".join(lines)

    def _notes(self, short: bool) -> str:
        """The notes in their numbers, which the verdict points at, in the frame of the planner's notes."""
        notes = self.state.notes
        if not notes:
            return ""
        lines = []
        for number, note in enumerate(notes, 1):
            read = self.state.read_of(note.read)
            copied = "" if short and number <= len(notes) - NOTES_WHOLE else one_line(note.text, COPIED_CHARS)
            lines.append(texts.ASK_NOTE.format(
                number=number, side=note.side, letter=note.letter, read=note.read, name=read.name if read else "",
                line=note.line, copied=copied) + (texts.ASK_NOTE_WHY.format(text=note.why) if note.why else ""))
        if short and len(notes) > NOTES_WHOLE:
            lines.append(texts.ASK_NOTES_SHORT)
        return "\n".join([texts.ASK_NOTES, NOTES_OPEN, neutralize_notes(_neutralize("\n".join(lines))), NOTES_CLOSE])

    def _before(self) -> str:
        state = self.state
        lines = [
            *(texts.ASK_READ_BEFORE.format(tool=read.tool, name=read.name, outcome=read.outcome)
              for read in state.read_before),
            *(texts.ASK_NOTED_BEFORE.format(side=note.side, letter=note.letter, name=note.name, at=note.at.words,
                                            text=note.why) for note in state.noted_before)]
        return "\n".join([texts.ASK_BEFORE, *map(_neutralize, lines)]) if lines else ""

    def _reads_made(self) -> str:
        def line(one: Read | Search) -> str:
            if isinstance(one, Read):
                # As the ordinary planner is told: no value of a search, why a request was refused, and
                # where a list goes on.
                seen = cast(Observation, one.observation)
                said = seen.ledger_line(shown=False) if isinstance(seen, GitLabRows) else seen.ledger_line()
                return texts.ASK_READ.format(number=one.number, ledger_line=_neutralize(said))
            return (texts.ASK_SEARCH_FAILED if one.passages is None else texts.ASK_SEARCH).format(
                number=one.number, passages=one.passages)

        made: list[Read | Search] = sorted([*self.state.reads, *self.state.searches], key=lambda one: one.number)
        return "\n".join([texts.ASK_READS, *map(line, made)]) if made else ""

    def _unread(self) -> str:
        names = list(self.state.unread.values())[-UNREAD_SHOWN:]
        return "\n".join([texts.ASK_UNREAD, *(_neutralize(texts.ASK_UNREAD_NAME.format(
            name=one.name, place=one.found_in,
            # In a text of this round the number the model is shown there.
            at=one.at.words if one.line is None else texts.LINE.format(number=one.line))) for one in names)]) if names else ""

    def _excerpts(self) -> str:
        """The newest excerpts first, each with its number among all the round holds."""
        numbers = [*range(len(self.held), len(self.held) - len(_usable_hits(self.added)), -1),
                   *range(1, len(self.held) - len(_usable_hits(self.added)) + 1)][:PLAN_MAX_EXCERPTS]
        self.passages = {number: self.held[number - 1] for number in sorted(numbers)}
        blocks = "\n\n".join(
            f"[{number}] {_head(hit.cite, PLAN_LABEL_CHARS)} | {_head(hit.heading, PLAN_LABEL_CHARS)}\n"
            f"{_head(hit.text, PLAN_EXCERPT_CHARS)}" for number, hit in self.passages.items())
        return f"{data_open(EXCERPTS_DATA)}\n{neutralize_frames(blocks)}\n{data_close(EXCERPTS_DATA)}" if blocks else ""

    def _text(self, read: Read, worth: Mapping[str, float], chars: int) -> str:
        """A new text in its source's frame, every line with the number a note gives. One that the
        prompt holds in part tests no cause, as a read that was cut tests none."""
        seen = read.observation
        if not seen.has_content:
            return ""
        heading = texts.ASK_TEXT.format(number=read.number, name=_neutralize(read.name or read.planned.asked.tool))
        if not seen.cuttable or not seen.brought_text():
            return f"{heading}\n{seen.head_block(chars, _neutralize)}"
        part = relevant_part(seen, worth, chars)
        (self.state.shown_in_part.discard if part.complete else self.state.shown_in_part.add)(read.number)
        return f"{heading}\n{seen.framed(_neutralize(seen.lead + part.text))}"

    # --- what the round gives ---

    async def verdict(self) -> tuple[Report | None, str]:
        """The report, or None with the word that says why the turn is answered in the ordinary way: a
        round that noted nothing has nothing to state, and a reply out of form decides nothing."""
        if not self.state.notes:
            return None, "no_notes"
        self.passages = {}
        until = time.monotonic() + self.settings.tool_research_answer_reserve_s * VERDICT_PART
        messages = await self._fitting(self._verdict_messages, until - time.monotonic())
        reply = None if messages is None else await self._ask(messages, until - time.monotonic())
        found = None if reply is None else self.state.finding(reply, self.passages)
        if found is None:
            return None, "no_verdict"
        cites = {number: hit.cite for number, hit in self.passages.items()}
        cited = dict.fromkeys(number for claim in found.claims for number in claim.passages)
        return Report(report_text(self.state, found, self.end, self.sentence(), cites),
                      tuple(self.passages[number] for number in cited), self._given(), self.usage), found.verdict

    def _given(self) -> tuple[EvidenceEntry, ...]:
        """The excerpts of the last prompt as an ordinary answer's prompt states its own."""
        entries = []
        for number, hit in self.passages.items():
            text = hit.text.strip()
            held = _head_reach(text, PLAN_EXCERPT_CHARS)
            entries.append(EvidenceEntry(
                prompt_index=number, chunk_id=hit.chunk_id, doc_id=hit.doc_id, cite=hit.cite,
                truncated=held < len(text), included_chars=held, source_chars=len(text)))
        return tuple(entries)

    def ledger(self, word: str) -> ToolLedger:
        """The round as a tool-research turn's ledger, its noted lines first where the answer prompt has
        to cut a read."""
        state, made = self.state, self._observations()
        noted = {at: frozenset((note.line, 0, len(note.text)) for note in state.notes if note.read == read.number)
                 for at, read in enumerate(state.reads)}
        opening, closing = systems_said(self.systems, made, self.guide, [
            read.planned.asked for read in state.reads if read.planned.asked.key in self.look_on])
        return ToolLedger(
            cast(tuple[Observation, ...], TurnReads(made, noted)),
            _STOPS.get(self.end, "model_done") if self.end is not None else "model_done",
            self.model_calls, tuple(self.made_searches), tuple(self.added), dict(self.search_timings),
            site=self.guide.note(made) if self.guide is not None else None, investigation=(state.round, word),
            opening=opening, closing=closing)


def _head(text: str, limit: int) -> str:
    return _neutralize(" ".join(text.split())[:limit])


def _head_reach(text: str, limit: int) -> int:
    """Where in `text`, which has no blanks around it, the part ends that `_head` shows of it: a run of
    blanks counts there as one."""
    shown = end = 0
    for word in re.finditer(r"\S+", text):
        start = shown + 1 if shown else 0
        if start >= limit:
            break
        shown = min(start + len(word[0]), limit)
        end = word.start() + shown - start
    return end


def _messages(system: str, sections: Sequence[str], notes: str) -> list[ChatMessage]:
    """The prompt: no section can open or close the frame the notes stand in, the last one before the
    sentence that asks for the reply."""
    safe = [neutralize_notes(section) for section in sections if section]
    return [ChatMessage(role="system", content=system),
            ChatMessage(role="user", content="\n\n".join([*safe[:-1], *([notes] if notes else []), safe[-1]]))]
