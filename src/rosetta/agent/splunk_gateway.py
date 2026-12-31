# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The agent's Splunk gateway client (`gateway_client`) and one Splunk search of tool research."""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar

from rosetta.agent import splunk_explore
from rosetta.agent.gateway_client import GatewayCallError, GatewayClient
from rosetta.agent.source_result import SourceRead, utc_now
from rosetta.agent.splunk_tool import (
    OUTCOME_CODES,
    SiteOffer,
    SplunkObservation,
    SplunkOffer,
    observation_from_result,
    template_named,
)

SplunkToolError = GatewayCallError


class SplunkGateway(GatewayClient):
    CODES: ClassVar[frozenset[str]] = OUTCOME_CODES


async def search(
    gateway: SplunkGateway | None, offers: Sequence[SplunkOffer], read: SourceRead, tag: str,
    timeout_s: float, *, investigation: bool = False,
) -> SplunkObservation:
    """One checked search through the gateway with the user's audit tag, as an observation. A template
    that is not offered, or no client, is `denied` with no call; a failed call is its fixed
    outcome with no rows. A site template is called by its own name with its parameters, window
    and rows (ADR-0017 S13). `investigation` marks the search, which then leaves one place of the
    gateway free (ADR-0015 D10)."""
    if read.tool == splunk_explore.TOOL:
        return await _explore(gateway, read, tag, timeout_s, investigation=investigation)
    offer, arguments = template_named(read.sent["template"], offers), read.sent["parameters"]
    if offer is None or gateway is None:
        return SplunkObservation.failed(read, "invalid_arguments")
    tool = offer.name if isinstance(offer, SiteOffer) else offer.tool
    try:
        result = await gateway.call(tool, arguments, tag, timeout_s, investigation=investigation, site_tool=read.made_for is not None)
    except GatewayCallError as exc:
        return SplunkObservation.failed(read, exc.code, utc_now())
    if read.made_for is not None:
        read.made_for.brought = result
    lag = offer.lag_s if isinstance(offer, SiteOffer) and offer.lags_into(arguments["latest"]) else None
    counted = isinstance(offer, SiteOffer) and offer.counts_indexed
    return observation_from_result(read, result, lag, counted)


async def _explore(
    gateway: SplunkGateway | None, read: SourceRead, tag: str, timeout_s: float, *, investigation: bool,
) -> SplunkObservation:
    """One general search: its request, as the gateway's one argument."""
    if gateway is None:
        return splunk_explore.ExploreObservation.failed(read, "invalid_arguments")
    try:
        result = await gateway.call(read.tool, read.sent, tag, timeout_s, investigation=investigation, site_tool=read.made_for is not None)
    except GatewayCallError as exc:
        return splunk_explore.ExploreObservation.failed(read, exc.code, utc_now())
    if read.made_for is not None:
        read.made_for.brought = result
    return splunk_explore.observation_from_result(read, result)
