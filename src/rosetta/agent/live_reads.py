# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The live sources of a process: what their gateways offer it, and one checked read (ADR-0017 D3, D4).

The agent and the worker of the goals (ADR-0029) read through this module, so that a source is asked, bounded and audited in one way."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Final

from rosetta.agent.answer_tools import SOURCE_TOOLS, start_catalogue_with_reason, to_its_end
from rosetta.agent.follow import for_step
from rosetta.agent.gitlab_gateway import GitLabGateway, GitLabToolError
from rosetta.agent.gitlab_gateway import read as gitlab_read
from rosetta.agent.live_state import ZosObservation, audit_call, read_named
from rosetta.agent.source_result import SourceRead
from rosetta.agent.splunk_gateway import SplunkGateway, SplunkToolError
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
from rosetta.config import Settings
from rosetta.logs import error_type, json_log
from rosetta.ports import ZoweMCP
from rosetta.tool_names import MAP_TOOL
from rosetta.zos_names import bare
from rosetta.zos_systems import several

log = logging.getLogger("agent")
# Site templates not offered that the start-up line names, with the check each failed.
NOT_OFFERED_NAMED: Final = 20


@dataclass(frozen=True, slots=True)
class LiveClients:
    """The clients of this process, and what their gateways listed for it when it started."""

    zowe: ZoweMCP | None = None
    splunk: SplunkGateway | None = None
    offers: tuple[SplunkOffer, ...] = ()
    gitlab: GitLabGateway | None = None
    schemas: Mapping[str, Mapping[str, Any]] | None = None


def start_tool_catalogue(
    settings: Settings, bridge: ZoweMCP | None, offers: Sequence[SplunkOffer] | None = None,
    schemas: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[str, ...]:
    """The tool-research catalogue for this process (ADR-0017 D3): the operator's list checked
    against the bridge's own tools/list and, for the Splunk tool, the templates the gateway
    lists (`offers`, None when they could not be read) and, for a GitLab tool, the schemas the
    GitLab gateway lists for the agent (`schemas`, None likewise). A list that cannot be read or does
    not register a listed tool leaves the mode refused until restart; the agent still starts."""
    if not settings.tool_research_enabled:
        return ()
    registered: list[str] | None = None
    list_tools = getattr(bridge, "list_tools", None)
    if callable(list_tools):
        try:
            registered = list(list_tools())
        except Exception as exc:  # noqa: BLE001 — fail closed, never block startup
            log.warning(json_log("lifespan", "tool_research_catalogue", error=error_type(exc)))
    catalogue, reason = start_catalogue_with_reason(settings, registered, offers, schemas)
    # The reason only for an empty catalogue with a tool listed, so an offered line is unchanged.
    log.info(json_log("lifespan", "tool_research_catalogue", tools=len(catalogue),
                      listed=len(settings.tool_research_tool_names()), **({"reason": reason} if reason else {})))
    return catalogue


async def start_gitlab_schemas(gateway: GitLabGateway) -> dict[str, Any] | None:
    """The GitLab tools the gateway lists for the agent, name to input schema; None when they
    could not be read (the catalogue then fails closed until restart; the agent still starts)."""
    try:
        return dict(await gateway.list_tools())
    except GitLabToolError as exc:
        log.warning(json_log("lifespan", "tool_research_gitlab", error=exc.code))
        return None


async def start_splunk_offers(settings: Settings, gateway: SplunkGateway) -> tuple[SplunkOffer, ...] | None:
    """The templates the gateway lists for the agent, the SMF ones and the site templates its
    operator marked (ADR-0017 S13), None when they could not be read (the catalogue then fails
    closed until restart; the agent still starts). When the gateway lists a site template, one
    line counts those offered and those not, and names each of the latter with the failed check (the
    first NOT_OFFERED_NAMED). Above SITE_FULL_LINES site templates it also says when the agent asks
    for fewer rows than the gateway allows; below, validate alone does."""
    try:
        listing = await gateway.listing()
    except SplunkToolError as exc:
        log.warning(json_log("lifespan", "tool_research_splunk", error=exc.code))
        return None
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
    timeout_s: float, max_chars: int, investigation: bool = False,
) -> Observation:
    """One checked read of a tool that the caller offered to a user who may use its source, audited with the user's tag. "said" are the
    user's own messages, oldest first."""
    kind, source = TOOLS[asked.tool].kind, SOURCE_TOOLS[asked.tool]
    if asked.tool == MAP_TOOL and "job" in asked.sent:  # the connector has no site map, and the model does not write what it says
        asked = replace(asked, sent={**asked.sent, "site": for_step(settings.site_map(), bare(asked.system), said, asked.sent["job"])})
    if kind is not None and issubclass(kind, ZosObservation):
        # A z/OS read runs in a worker thread that no cancellation reaches: a further read of a
        # step keeps its slot until that thread has ended (`to_its_end`; without a slot it is
        # `asyncio.to_thread`).
        return await to_its_end(
            partial(read_named, step=step, timeout_s=timeout_s, max_rows=settings.tool_research_listing_rows, max_chars=max_chars),
            settings, clients.zowe, request_id, kind, asked, tag)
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
            degraded="timeout" if observation is None else None if observation.has_content else observation.code)
