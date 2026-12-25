# mypy: disallow_untyped_defs=True, disallow_untyped_calls=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""The agent's GitLab gateway client (`gateway_client`) and one GitLab read of tool research."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any, ClassVar

from rosetta.agent.gateway_client import GatewayCallError, GatewayClient
from rosetta.agent.gitlab_tool import (
    OUTCOME_CODES,
    GitLabObservation,
    GitLabRows,
    arguments_of,
    failed,
    observation_from_result,
    validated_target,
)
from rosetta.agent.source_result import utc_now

GitLabToolError = GatewayCallError


class GitLabGateway(GatewayClient):
    CODES: ClassVar[frozenset[str]] = OUTCOME_CODES


async def read(gateway: GitLabGateway | None, schemas: Mapping[str, Mapping[str, Any]], tool: str,
               target: str, tag: str, timeout_s: float, *, max_chars: int) -> GitLabObservation:
    """One read of a canonical target (`gitlab_tool.validated_target`) through the gateway with
    the user's audit tag, as an observation; a list keeps the rows that fit `max_chars`. A target that
    does not check again, or no client, is `denied` with no call; a failed call is its fixed outcome
    with no text."""
    arguments = arguments_of(tool, target)
    if gateway is None or validated_target(tool, arguments, schemas) != target:
        return failed(tool, target, "invalid_arguments")
    try:
        result = await gateway.call(tool, arguments, tag, timeout_s)
    except GatewayCallError as exc:
        return failed(tool, target, exc.code, utc_now())
    seen = observation_from_result(tool, target, result, max_chars=max_chars)
    if isinstance(seen, GitLabRows) and validated_target(tool, {**arguments, "start": seen.following}, schemas) is None:
        return replace(seen, following=None)  # none, or behind the last start the gateway takes
    return seen
