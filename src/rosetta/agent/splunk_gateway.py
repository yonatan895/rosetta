# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The agent's Splunk gateway client (`gateway_client`) and one Splunk search of tool research."""

from __future__ import annotations

from collections.abc import Sequence
from typing import ClassVar

from rosetta.agent import splunk_explore
from rosetta.agent.gateway_client import GatewayCallError, GatewayClient
from rosetta.agent.source_result import utc_now
from rosetta.agent.splunk_tool import (
    OUTCOME_CODES,
    SiteOffer,
    SplunkObservation,
    SplunkOffer,
    failed,
    observation_from_result,
    parse_target,
    target_days,
)

SplunkToolError = GatewayCallError


class SplunkGateway(GatewayClient):
    CODES: ClassVar[frozenset[str]] = OUTCOME_CODES


async def search(
    gateway: SplunkGateway | None, offers: Sequence[SplunkOffer], target: str, tag: str,
    timeout_s: float, *, investigation: bool = False,
) -> SplunkObservation:
    """One search of a canonical target (`splunk_tool.validated_target`): its template and
    parameters through the gateway with the user's audit tag, as an observation. A target that
    does not parse back, or no client, is `denied` with no call; a failed call is its fixed
    outcome with no rows. A site template is called by its own name with its parameters, window
    and rows; its observation names the template and the window only (ADR-0017 S13). `investigation`
    marks the search, which then leaves one place of the gateway free (ADR-0015 D10)."""
    if splunk_explore.is_explore_target(target):
        return await _explore(gateway, offers, target, tag, timeout_s, investigation=investigation)
    days = target_days(target)
    parsed = parse_target(target, offers)
    if parsed is None or gateway is None:
        return failed(target, days, "invalid_arguments")
    offer, arguments = parsed
    tool = offer.name if isinstance(offer, SiteOffer) else offer.tool
    try:
        result = await gateway.call(tool, arguments, tag, timeout_s, investigation=investigation)
    except GatewayCallError as exc:
        return failed(target, days, exc.code, utc_now())
    lag = offer.lag_s if isinstance(offer, SiteOffer) and offer.lags_into(arguments["latest"]) else None
    counted = isinstance(offer, SiteOffer) and offer.counts_indexed
    return observation_from_result(target, days, result, lag, counted)


async def _explore(
    gateway: SplunkGateway | None, offers: Sequence[SplunkOffer], target: str, tag: str,
    timeout_s: float, *, investigation: bool,
) -> SplunkObservation:
    """One general search: the request of the canonical target, as the gateway's one argument."""
    request = splunk_explore.request_of(target, offers)
    if request is None or gateway is None:
        return splunk_explore.failed(target, "invalid_arguments")
    try:
        result = await gateway.call(splunk_explore.TOOL, {"request": request}, tag, timeout_s,
                                    investigation=investigation)
    except GatewayCallError as exc:
        return splunk_explore.failed(target, exc.code, utc_now())
    return splunk_explore.observation_from_result(target, result)
