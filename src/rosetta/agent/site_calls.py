# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""One call of a tool that the site made (ADR-0036): run its program, make the reads it asks for, run it again with them, until it ends.

The program gets nothing but what the user's own reads bring. This module decides which of them are made, and how many; each is then
made as every read of the loop is, by `Loop.make`. No answer of the runner is taken as it comes (`runs.checked`)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Final

from rosetta.agent import site_data
from rosetta.agent.gitlab_tool import GitLabObservation
from rosetta.agent.site_runner import RunnerError
from rosetta.agent.site_tool import MANUALS, Rest, SiteTool, SiteToolObservation
from rosetta.agent.source_result import MadeFor, SourceRead, SourceResult, screened, utc_now
from rosetta.agent.splunk_explore import TOOL as SPLUNK_EXPLORE
from rosetta.agent.splunk_tool import SplunkOffer, audit_name, template_named
from rosetta.logs import json_log
from rosetta.retrieve.query import SearchHit
from rosetta.site_tools import contract, runs
from rosetta.tool_names import ALL_SOURCES, SITE_MAP, USS_LIST, for_site_tools
from rosetta.zos_names import names_apart

log = logging.getLogger("agent")

CALLS_MAX: Final = 2  # of one question
GOES_ON: Final = {"from_line": ("last", 1), "start": ("next", 0)}  # the argument that takes a cut read further, from which field, and how much more
LAST_RUN_S: Final = 3.0  # of a call's time, kept for the run that makes a text of what the reads brought
type Seen = SourceResult | Sequence[SearchHit] | None


class NoAnswer(Exception):
    """The source gave none, though there was time for it, or is closed for the rest of the question."""


@dataclass(frozen=True, slots=True)
class SiteTools:
    """What a chat turn is given of the runner."""

    tools: Mapping[str, SiteTool] = field(default_factory=lambda: MappingProxyType({}))
    run: Callable[[SiteTool, Mapping[str, Any], Sequence[Mapping[str, Any]], str, float], Awaitable[Any]] | None = None

    def offered(self, catalogue: Sequence[str], splunk_offers: Sequence[SplunkOffer]) -> SiteTools:
        """Those of which the turn has every read that they declare, which is what its user may use and the operator offers. A
        Splunk template of the same name wins."""
        return replace(self, tools={name: tool for name, tool in self.tools.items()
                                    if set(tool.form["reads"]) <= set(for_site_tools(catalogue)) and template_named(name, splunk_offers) is None})


@dataclass(slots=True)
class Used:
    """What the calls of one question have used, each counted before it is made."""

    calls: int = 0
    reads: int = 0
    zos: int = 0
    live: int = 0


@dataclass(frozen=True, slots=True)
class Loop:
    """What a call needs of the loop that makes it. `check` gives the read that a request comes to, on its system, None where Rosetta has
    none; `screened_out` says of a query that a tool wrote whether the screens for a model's queries refuse it; `make` makes one read, gives
    None where the stage's time ended first and raises `NoAnswer`; `room` is how many more reads of a source the question has. `together` awaits the reads of
    one round, at the same time where the steps of the loop may. `site_map` answers from the operator's file, which asks nobody."""

    check: Callable[[str, Mapping[str, Any]], SourceRead | None]
    screened_out: Callable[[SourceRead], bool]
    make: Callable[[SourceRead], Awaitable[Seen]]
    room: Callable[[str], int]
    left: Callable[[], float]
    schemas: Mapping[str, Mapping[str, Any]]
    together: Callable[[Sequence[Awaitable[tuple[Rest, dict[str, Any]]]]], Awaitable[list[tuple[Rest, dict[str, Any]]]]]
    site_map: Callable[[Mapping[str, Any]], dict[str, Any]]


_EDGE: Final = "A-Za-z0-9#$@"


def names_of(tool: str, given: Mapping[str, Any]) -> list[str]:
    """The names of a read that z/OS may refuse; none of a read of another source, where a wrong name blocks nobody."""
    if ALL_SOURCES.get(tool) != "zos":
        return []
    names = [given[key] for key in ("dataset", "pattern", "library", "job", "job_id", "job_name", "owner", "path") if key in given]
    return [*names, *([given["member"]] if "member" in given else []), *given.get("libraries", ())]


def stands(name: str, texts: Sequence[str]) -> bool:
    """Whether a name stands in one of the texts whole: never as a part of a longer one, nor a library's name for one with a member."""
    if name.startswith("/"):
        shape = re.compile(rf"(?<![\w./$@#~*-]){re.escape(name)}(?!\.?[\w$@#*/-])", re.ASCII)
    else:
        shape = re.compile(rf"(?<![{_EDGE}.&-]){re.escape(name)}(?!\.?[{_EDGE}*%-])", re.IGNORECASE | re.ASCII)
    return any(name == text or shape.search(names_apart(text)) is not None for text in texts)


def _texts_of(answer: Mapping[str, Any]) -> list[str]:
    return [*answer.get("lines", ()), *(value for row in answer.get("rows", ()) for value in row.values() if isinstance(value, str))]


async def site_call(site: SiteTools, used: Used, loop: Loop, asked: SourceRead, ordinary: Sequence[str]) -> SiteToolObservation:
    """The observation of one admitted call. `ordinary`: the values of its arguments that the loop's own rule counts as named."""
    return await _Call(site, used, loop, asked, ordinary).made()


class _Call:
    def __init__(self, site: SiteTools, used: Used, loop: Loop, asked: SourceRead, ordinary: Sequence[str]) -> None:
        self._site, self._used, self._loop, self._asked = site, used, loop, asked
        self._tool = site.tools[asked.sent["tool"]]
        self._texts = list(ordinary)
        self._until = time.monotonic() + loop.left() / 2
        self._answers: dict[str, dict[str, Any]] = {}  # by contract.key_of
        self._rests: list[Rest] = []

    async def made(self) -> SiteToolObservation:
        now = datetime.now(UTC).strftime(contract.NOW)
        self._used.calls += 1
        try:
            while True:
                out = await self._run(now)
                if "text" in out:
                    text = screened(out["text"])
                    return SiteToolObservation(**self._facts(), outcome="complete", acquired_at=utc_now(), body=text, byte_count=len(text.encode()))
                if "ended" in out:
                    return self._no_text("ended", self._missing(out["ended"]))
                if "error" in out:
                    return self._no_text("error", f"line {out['error']['line']} of its tool.py")
                await self._read([(name, given) for name, given in out["reads"]])
        except runs.Stopped as stopped:
            return self._no_text("bad_answer") if stopped.code == "form" else self._no_text("stopped", str(stopped))
        except RunnerError as error:
            return self._no_text(error.code)
        except TimeoutError:
            return self._no_text("timeout")
        except Exception as error:  # noqa: BLE001 — a tool of the site never ends the question it was called for
            log.warning(json_log("site_tools", "call_failed", error=type(error).__name__))
            return self._no_text("upstream_error")

    def _facts(self) -> dict[str, Any]:
        return {**SiteToolObservation._asked(self._asked), "version": self._tool.version, "rests": self._gone_on()}

    def _no_text(self, code: str, detail: str = "") -> SiteToolObservation:
        return replace(SiteToolObservation.failed(self._asked, code, utc_now()), version=self._tool.version, rests=self._gone_on(), detail=detail)

    def _gone_on(self) -> tuple[Rest, ...]:
        """What the call rests on. A part after which the program read on, to the end, is no part that is missing: unless something of the
        part itself is, for which no later read makes up."""
        made = [(*json.loads(key), answer) for key, answer in self._answers.items()]
        found = {contract.key_of(name, given): answer for name, given, answer in made}

        def ends(name: str, given: Mapping[str, Any], answer: Mapping[str, Any]) -> bool:
            for _ in made:
                if answer["whole"]:
                    return True
                further = {argument: answer[field] + more for argument, (field, more) in GOES_ON.items()
                           if argument in contract.READS[name].optional and answer["ok"] and answer.get(field) is not None}
                answer = found.get(contract.key_of(name, {**given, **further}), {}) if further else {}
                if not answer:
                    return False
            return False

        return tuple(replace(rest, state="in part, and read on to the end", whole=True) if rest.rest_is_behind and ends(*its) else rest
                     for rest, its in zip(self._rests, made, strict=True))

    async def _run(self, now: str) -> dict[str, Any]:
        """The outcome of one run in a form of the contract. Raises what `made` tells."""
        assert self._site.run is not None
        made = [{"read": name, "arguments": given, "answer": answer} for key, answer in self._answers.items() for name, given in [json.loads(key)]]
        for again in (True, False):
            left = self._until - time.monotonic()
            if left <= 0:
                raise TimeoutError
            try:
                out = await self._site.run(self._tool, self._asked.sent["arguments"], made, now, left)
            except RunnerError:
                if time.monotonic() >= self._until:
                    raise TimeoutError from None
                raise
            if isinstance(out, dict) and out.keys() == {"stopped"} and isinstance(code := out["stopped"], str) and code in runs.STOPPED:
                if again and code == "outside":  # no fault of the tool: once more
                    continue
                raise runs.Stopped(code)
            return await asyncio.to_thread(runs.checked, out, self._tool.form["reads"], self._answers)
        raise AssertionError("unreachable")

    def _missing(self, ended: str) -> str:
        """Which read ended the call and why, in our words: the runner's sentence repeats the arguments that the program wrote."""
        for key, its in self._answers.items():
            name, given = json.loads(key)
            if contract.not_read(name, given, its) == ended:
                return f"{name}, {contract.WHY[its['why']]}" if not its["ok"] else (
                    f"{name} found nothing, which proves nothing" if contract.READS[name].empty_is_cut else f"{name} was cut before anything of it came")
        return ""

    async def _read(self, wanted: Sequence[tuple[str, Mapping[str, Any]]]) -> None:
        """Make these reads and keep their answers. Which are made is settled for all of them before the first is."""
        reads = ["" if name == SITE_MAP else self._admit(name, given) for name, given in wanted]
        looks = await asyncio.to_thread(lambda: [not all(stands(one, self._texts) for one in names_of(name, given)) for name, given in wanted])
        until = self._until - LAST_RUN_S
        made = await self._loop.together([
            self._looked_up(given) if name == SITE_MAP else self._one(name, read, look, until)
            for (name, given), read, look in zip(wanted, reads, looks, strict=True)])
        for (name, given), (rest, answer) in zip(wanted, made, strict=True):
            self._answers[contract.key_of(name, given)] = answer
            self._rests.append(rest)
            self._texts += rest.names

    async def _looked_up(self, given: Mapping[str, Any]) -> tuple[Rest, dict[str, Any]]:
        """What the site map says of a system. It is counted nowhere but in the contract. Its libraries are names for the next reads of this call
        alone: for the planner no source showed them, so its requests still follow the site's order of search."""
        answer = self._loop.site_map(given)
        self._texts += [row["library"] for row in answer.get("rows", ())]
        state = f"not read: {answer['told'] or contract.WHY[answer['why']]}" if not answer["ok"] else "whole" if answer["whole"] else "in part"
        return Rest(SITE_MAP, state, answer["whole"], answer.get("system", "")), answer

    async def _one(self, name: str, read: SourceRead | str, look: bool, until: float) -> tuple[Rest, dict[str, Any]]:
        """One read and its answer; `read` is a text where it is not made."""
        seen: Seen = None
        if isinstance(read, str):
            answer = site_data.no_answer(read)
        else:
            shown, late = self._sayable(read, look), "limit"
            read = replace(read, shown=shown, further=look, made_for=MadeFor(
                f"{self._tool.name} {self._tool.version}", target=read.shown if ALL_SOURCES[name] == "zos" and shown != read.shown else ""))
            if (left := until - time.monotonic()) > 0:
                try:
                    async with asyncio.timeout(left):
                        seen = await self._loop.make(read)
                except TimeoutError:
                    pass
                except NoAnswer:
                    late = "unavailable"
            answer = site_data.no_answer(late) if seen is None else await asyncio.to_thread(site_data.answer, read, seen, self._loop.schemas)
        source = seen if isinstance(seen, SourceResult) else None
        why = source.failure if source is not None and not source.has_content else contract.WHY.get(answer["why"], "")
        state = f"not read: {why}" if not answer["ok"] else "searched" if name == MANUALS else "whole" if answer["whole"] else "in part"
        shown = read.shown if isinstance(read, SourceRead) else ""
        if isinstance(source, GitLabObservation) and source.has_content and isinstance(read, SourceRead) and self._known(project := str(read.sent.get("project"))):
            shown = f"project={project}"
        behind = seen is not None and isinstance(read, SourceRead) and state == "in part" and site_data.rest_is_behind(read, seen)
        listed = tuple(f"{read.key.rstrip('/')}/{row['name']}" for row in answer.get("rows", ()) if "/" not in row["name"]  # a name with one is no entry's
                       ) if name == USS_LIST and isinstance(read, SourceRead) else ()
        return Rest(name, state, answer["ok"] and (answer["whole"] or name == MANUALS), shown, () if name == MANUALS else tuple(_texts_of(answer)), behind, listed), answer

    def _known(self, name: str) -> bool:
        return name in self._asked.sent["arguments"].values() or stands(name, self._texts)

    def _sayable(self, read: SourceRead, look: bool) -> str:
        """What a sentence or a record of ours calls a read: a name only where it was given or read, and of a search what the operator named.
        Anything else is the program's word. The audit names a z/OS read that brought something by `MadeFor.target`."""
        if read.tool == SPLUNK_EXPLORE:
            return " ".join(word for word in read.shown.split(" ") if word.startswith(("form=", "source=", "fields=")))
        if ALL_SOURCES[read.tool] == "splunk":
            return audit_name(read)
        return "" if look or "prefix" in read.sent and not self._known(read.sent["prefix"]) else read.shown

    def _admit(self, name: str, given: Mapping[str, Any]) -> SourceRead | str:
        """The read of a request, counted; or why it is not made."""
        source = ALL_SOURCES[name]
        if self._used.reads >= contract.READS_MAX or self._loop.room(source) <= 0:
            return "limit"
        self._used.reads += 1
        read = self._loop.check(name, given)
        if read is None or self._loop.screened_out(read):
            return "refused"
        self._used.zos += source == "zos"
        self._used.live += source != "manuals"
        return read
