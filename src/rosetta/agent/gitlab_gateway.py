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
    gitlab_request,
    kind_of,
    observation_from_result,
)
from rosetta.agent.source_result import SourceRead, utc_now

GitLabToolError = GatewayCallError


class GitLabGateway(GatewayClient):
    CODES: ClassVar[frozenset[str]] = OUTCOME_CODES


async def read(gateway: GitLabGateway | None, asked: SourceRead, tag: str, timeout_s: float,
               schemas: Mapping[str, Mapping[str, Any]], *, max_chars: int) -> GitLabObservation:
    """One checked read through the gateway with the user's audit tag, as an observation; a list keeps the
    rows that fit `max_chars`. No client is `denied` with no call; a failed call is its fixed outcome with
    no text."""
    kind = kind_of(asked.tool)
    if gateway is None:
        return kind.failed(asked, "invalid_arguments")
    try:
        result = await gateway.call(asked.tool, asked.sent, tag, timeout_s)
    except GatewayCallError as exc:
        return kind.failed(asked, exc.code, utc_now())
    if asked.made_for is not None:
        asked.made_for.brought = result
    seen = observation_from_result(asked, result, max_chars=max_chars)
    if isinstance(seen, GitLabRows) and seen.following is not None and gitlab_request(
            asked.tool, {**asked.sent, "start": seen.following}, None, schemas) is None:
        return replace(seen, following=None)  # behind the last start the gateway takes
    return seen
