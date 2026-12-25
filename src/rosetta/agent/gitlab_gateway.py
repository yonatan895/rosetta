# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The agent's GitLab gateway client (`gateway_client`) and one GitLab read of tool research."""

from __future__ import annotations

from typing import ClassVar

from rosetta.agent.gateway_client import GatewayCallError, GatewayClient
from rosetta.agent.gitlab_tool import (
    OUTCOME_CODES,
    GitLabObservation,
    observation_from_result,
)
from rosetta.agent.source_result import SourceRead, utc_now

GitLabToolError = GatewayCallError


class GitLabGateway(GatewayClient):
    CODES: ClassVar[frozenset[str]] = OUTCOME_CODES


async def read(gateway: GitLabGateway | None, asked: SourceRead, tag: str, timeout_s: float) -> GitLabObservation:
    """One checked read through the gateway with the user's audit tag, as an observation. No client is
    `denied` with no call; a failed call is its fixed outcome with no text."""
    if gateway is None:
        return GitLabObservation.failed(asked, "invalid_arguments")
    try:
        result = await gateway.call(asked.tool, asked.sent, tag, timeout_s)
    except GatewayCallError as exc:
        return GitLabObservation.failed(asked, exc.code, utc_now())
    return observation_from_result(asked, result)
