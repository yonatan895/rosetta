# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The live sources of a process: what their gateways offer it, and one checked read (ADR-0017 D3, D4).

The agent and the worker of the goals (ADR-0029) read through this module, so that a source is asked, bounded and audited in one way."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Final

from rosetta.agent.answer_tools import SOURCE_TOOLS, start_catalogue_with_reason, to_its_end
from rosetta.agent.follow import for_step
from rosetta.agent.gateway_client import GatewayCallError
from rosetta.agent.gitlab_gateway import GitLabGateway
from rosetta.agent.gitlab_gateway import read as gitlab_read
from rosetta.agent.live_state import ZosObservation, ZosProgramMap, audit_call, read_named
from rosetta.agent.source_result import SourceRead
from rosetta.agent.splunk_gateway import SplunkGateway
from rosetta.agent.splunk_gateway import search as splunk_search
from rosetta.agent.splunk_tool import (
    MAX_ROWS,
    SITE_FULL_LINES,
    SiteOffer,
    SplunkOffer,
    audit_name,
    of_several_systems,
    read_listing,
)
from rosetta.agent.tools import TOOLS, Observation
from rosetta.agent.zowe_mcp import ZoweMCPError
from rosetta.config import Settings
from rosetta.logs import error_type, json_log
from rosetta.ports import ZoweMCP
from rosetta.program_reader.complete import ARGUMENT as COMPLETE
from rosetta.tool_names import MAP_TOOL
from rosetta.zos_names import bare
from rosetta.zos_systems import several

log = logging.getLogger("agent")
# Site templates not offered that the start-up line names, with the check each failed.
NOT_OFFERED_NAMED: Final = 20


# The pauses before a source that is late is asked again: the first, then twice as long each time, up to the longest.
FIRST_PAUSE_S, LONGEST_PAUSE_S = 5.0, 60.0


@dataclass(frozen=True, slots=True)
class LiveClients:
    """The clients of this process, and what their sources listed for it."""

    zowe: ZoweMCP | None = None
    splunk: SplunkGateway | None = None
    offers: tuple[SplunkOffer, ...] = ()
    gitlab: GitLabGateway | None = None
    schemas: Mapping[str, Mapping[str, Any]] | None = None
    registered: tuple[str, ...] | None = None  # the z/OS tools


@dataclass(frozen=True, slots=True)
class LiveTools:
    """What this process offers. It is replaced and never changed, so that tools and what they are called with belong together."""

    clients: LiveClients
    catalogue: tuple[str, ...] = ()
    late: tuple[str, ...] = ()  # the sources that are asked again
    reason: str | None = None  # why there is no catalogue (`CATALOGUE_EMPTY_REASONS`)

    def facts(self, settings: Settings) -> dict[str, Any] | None:
        """For the log and `/healthz`: counts, sources and a fixed word, never a tool or a value. None with the mode off."""
        return None if not settings.tool_research_enabled else {"tools": len(self.catalogue), "listed": len(settings.tool_research_tool_names()),
                **({"late": list(self.late)} if self.late else {}), **({"reason": self.reason} if self.reason else {})}


def live_clients(
    settings: Settings, zowe: ZoweMCP | None, splunk: Callable[[str, str], SplunkGateway] = SplunkGateway,
    gitlab: Callable[[str, str], GitLabGateway] = GitLabGateway,
) -> LiveClients:
    """The clients of the sources of which the operator lists a tool, each with the secret of this process."""
    listed = _listed_sources(settings)
    return LiveClients(
        zowe, splunk(settings.tool_research_splunk_url or "", settings.tool_research_splunk_secret or "") if "splunk" in listed else None,
        gitlab=gitlab(settings.tool_research_gitlab_url or "", settings.tool_research_gitlab_secret or "") if "gitlab" in listed else None)


def _listed_sources(settings: Settings) -> set[str | None]:
    return {SOURCE_TOOLS.get(name) for name in settings.tool_research_tool_names()} if settings.tool_research_enabled else set()


@asynccontextmanager
async def live_tools(settings: Settings, clients: LiveClients, publish: Callable[[LiveTools], None]) -> AsyncIterator[None]:
    """Ask each source of a listed tool for its list, and go on asking those that are late for as long as the process runs (ADR-0017 D3).
    `publish` takes what is offered: before this is entered, and again whenever it changes."""
    if not settings.tool_research_enabled:
        publish(LiveTools(clients))
        yield
        return
    listed = _listed_sources(settings)
    sources = [source for source, client in (("zos", clients.zowe), ("splunk", clients.splunk), ("gitlab", clients.gitlab))
               if source in listed and client is not None]
    tools = await _asked(settings, LiveTools(clients), sources)
    _tell(settings, tools)
    publish(tools)
    again = asyncio.create_task(_ask_again(settings, tools, publish)) if tools.late else None
    try:
        yield
    finally:
        while again is not None and not again.done():  # a cancel that meets an opening connection can be lost
            again.cancel()
            await asyncio.wait({again}, timeout=1)


async def _ask_again(settings: Settings, tools: LiveTools, publish: Callable[[LiveTools], None]) -> None:
    pause = FIRST_PAUSE_S
    while tools.late:
        await asyncio.sleep(pause)
        pause = min(2 * pause, LONGEST_PAUSE_S)
        found = await _asked(settings, tools, tools.late)
        if found.late != tools.late:
            tools = found
            _tell(settings, tools)
            publish(tools)


def _tell(settings: Settings, tools: LiveTools) -> None:
    log.info(json_log("lifespan", "tool_research_catalogue", **(tools.facts(settings) or {})))


async def _asked(settings: Settings, tools: LiveTools, sources: Sequence[str]) -> LiveTools:
    """`tools` with what these sources list now. One that gives no list is late, and only its own tools are missing. One that refuses this
    process, or whose list lacks a tool of the operator's, is a wrong configuration: no tool is offered and nobody is asked again."""
    answers = await asyncio.gather(*(_list_of(settings, tools.clients, source) for source in sources))
    clients, late = tools.clients, []
    for source, (lists, fault, away) in zip(sources, answers, strict=True):
        clients = replace(clients, **lists)
        if away:
            late.append(source)
        if fault and not (away and source in tools.late):  # of a source that is still late it has been said
            log.warning(json_log("lifespan", _FAULT_LINES[source], error=fault))
    catalogue, reason = start_catalogue_with_reason(settings, clients.registered, clients.offers, clients.schemas, late)
    return LiveTools(clients, catalogue, () if reason else tuple(late), reason)


# The log line of a source that gave no list.
_FAULT_LINES: Final = {"zos": "tool_research_catalogue", "splunk": "tool_research_splunk", "gitlab": "tool_research_gitlab"}


async def _list_of(settings: Settings, clients: LiveClients, source: str) -> tuple[dict[str, Any], str, bool]:
    """What a source lists for this process, as fields of `LiveClients`; else why it lists nothing, and whether it may only be late."""
    try:
        if source == "zos":
            bridge: Any = clients.zowe  # the port names the calls of a turn only
            names = tuple(await asyncio.to_thread(bridge.list_tools))
            return ({"registered": names}, "", False) if names else _EMPTY
        if source == "splunk":
            assert clients.splunk is not None
            listing = await clients.splunk.listing()
            return ({"offers": offers_of(settings, listing)}, "", False) if listing else _EMPTY
        assert clients.gitlab is not None
        schemas = dict(await clients.gitlab.list_tools())
        return ({"schemas": schemas}, "", False) if schemas else _EMPTY
    except (ZoweMCPError, GatewayCallError) as exc:
        return {}, exc.code, exc.away
    except Exception as exc:  # noqa: BLE001 — no tool of it is offered, and the process starts
        return {}, error_type(exc), False


_EMPTY: Final[tuple[dict[str, Any], str, bool]] = ({}, "no_tools", True)  # a server that is still starting


def offers_of(settings: Settings, listing: Mapping[str, Mapping[str, Any]]) -> tuple[SplunkOffer, ...]:
    """The templates the gateway lists for this process, the SMF ones and the site templates its
    operator marked (ADR-0017 S13). When it lists a site template, one
    line counts those offered and those not, and names each of the latter with the failed check (the
    first NOT_OFFERED_NAMED). Above SITE_FULL_LINES site templates it also says when the agent asks
    for fewer rows than the gateway allows; below, validate alone does."""
    listed = read_listing(listing, settings.tool_research_max_splunk_templates)
    offers, refused, lowered = listed.offers, listed.not_offered, listed.rows_lowered
    sites = sum(isinstance(offer, SiteOffer) for offer in offers)
    lowered = lowered if sites > SITE_FULL_LINES else ()
    if sites or refused:
        (log.warning if refused or lowered else log.info)(json_log(
            "lifespan", "tool_research_splunk_site_templates", offered=sites, not_offered=len(refused),
            **({"failed_checks": dict(refused[:NOT_OFFERED_NAMED])} if refused else {}),
            **({"rows_lowered_to": MAX_ROWS, "rows_lowered_for": len(lowered)} if lowered else {})))
    return offers


async def read_live(
    settings: Settings, clients: LiveClients, asked: SourceRead, tag: str, *, said: Sequence[str], request_id: str, step: int,
    timeout_s: float, max_chars: int, investigation: bool = False, complete: bool = False,
) -> Observation:
    """One checked read of a tool that the caller offered to a user who may use its source, audited with the user's tag. "said" are the
    user's own messages, oldest first. `complete`: the caller shows the reader the complete text of a program where the request asks for it. For
    every other caller the request is made without it. The chart of a call map goes to that caller and to an investigation, which have a reader."""
    if not complete and COMPLETE in asked.sent:
        asked = replace(asked, sent={name: value for name, value in asked.sent.items() if name != COMPLETE})
    kind, source = TOOLS[asked.tool].kind, SOURCE_TOOLS[asked.tool]
    if asked.tool == MAP_TOOL and "job" in asked.sent:  # the connector has no site map, and the model does not write what it says
        asked = replace(asked, sent={**asked.sent, "site": for_step(settings.site_map(), bare(asked.system), said, asked.sent["job"])})
    if kind is not None and issubclass(kind, ZosObservation):
        # A z/OS read runs in a worker thread that no cancellation reaches: a further read of a
        # step keeps its slot until that thread has ended (`to_its_end`; without a slot it is
        # `asyncio.to_thread`).
        seen = await to_its_end(
            partial(read_named, step=step, timeout_s=timeout_s, max_rows=settings.tool_research_listing_rows, max_chars=max_chars),
            settings, clients.zowe, request_id, kind, asked, tag)
        return replace(seen, chart=None) if isinstance(seen, ZosProgramMap) and not (complete or investigation) else seen
    # Through the source's gateway as the process's own caller (ADR-0017 D4), with the user's audit tag.
    observation: Observation | None = None
    try:
        if source == "splunk":
            observation = await splunk_search(clients.splunk, clients.offers, asked, tag, timeout_s, investigation=investigation)
            if several(settings.several_systems(), settings.site_map()):
                observation = of_several_systems(observation)
        else:
            observation = await gitlab_read(clients.gitlab, asked, tag, timeout_s, clients.schemas or {}, max_chars=max_chars)
        return observation
    finally:
        # A call that nobody waits for any longer is audited as the timeout it is stated as.
        audit_call(
            request_id, tag, source, asked.tool, step=step, names=(audit_name(asked),) if source == "splunk" else (),
            byte_count=0 if observation is None else observation.byte_count,
            degraded="timeout" if observation is None else None if observation.has_content else observation.code, made_for=asked.made_for)
